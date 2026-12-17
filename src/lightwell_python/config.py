"""Resolve one immutable build-config snapshot for all stages of a build."""

from __future__ import annotations

import copy
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version

from lightwell_python.changelogs import (
    Changelog,
    expand_changelogs,
    merge_changelogs,
    version_history,
)
from lightwell_python.config_validation import validate_file
from lightwell_python.runtime import Package, TaskError, read_json

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class BuildConfig:
    """Package settings selected from a single build-config snapshot.

    Attributes:
        settings: Fromager settings with expanded histories, before runtime PURL metadata.
        env: Backend environment templates containing supported runtime tokens.
        rewrites: Explicit path/pattern/replacement rules; empty means use defaults.
        allowed: Canonical names permitted to be built from source in remediation.
        canonical_source: Source type and configuration for this package version.
        constraints: Pip-constraints-style PEP 508 requirements applied to every
            Fromager build environment, not just the primary package's own --
            see render_constraints.
    """

    settings: dict[str, Any]
    env: dict[str, str]
    rewrites: list[dict[str, str]]
    allowed: frozenset[str]
    canonical_source: dict[str, Any]
    constraints: list[str]

    @classmethod
    def load(cls, path: Path, package: Package) -> BuildConfig:
        """Validate the package config and select its matching version rule.

        Args:
            path: Package JSON file whose stem matches its canonical name.
            package: Distribution and concrete upstream version being built.

        Returns:
            Resolved settings, environment templates, rewrite rules, and allowlist.

        Raises:
            TaskError: Schema validation fails, the package identity differs, or version
                rules are present but do not match exactly once.
        """
        errors = validate_file(path)
        if errors:
            raise TaskError("Invalid build config: " + "; ".join(errors))
        config = read_json(path)
        if config["canonical_name"] != package.name:
            raise TaskError("Build config belongs to a different package")
        matches = []
        rules = config.get("version_configs", {})
        for key, body in rules.items():
            try:
                spec = SpecifierSet(key, prereleases=True)
            except InvalidSpecifier:
                spec = SpecifierSet(f"=={key}", prereleases=True)
            if Version(package.version) in spec:
                matches.append(body)
        if rules and len(matches) != 1:
            raise TaskError(
                f"Expected one version rule for {package.requirement}; got {len(matches)}"
            )
        selected = matches[0] if matches else {}
        canonical_source = (
            selected.get("canonical_source")
            or config.get("canonical_source")
            or {"type": "pypi-sdist"}
        )
        settings = copy.deepcopy(selected.get("fromager_settings", {}))
        settings["changelog"] = expand_changelogs(config)
        return cls(
            settings=settings,
            env=selected.get("env", {}),
            rewrites=selected.get("version_rewrite", {}).get("files", []),
            allowed=frozenset(
                selected.get("allowed_artifacts", config.get("allowed_artifacts", [package.name]))
            ),
            canonical_source=canonical_source,
            constraints=selected.get("build_constraints", []),
        )

    def environment(self, package: Package, computed: str) -> dict[str, str]:
        """Expand backend environment templates into literal process values.

        Args:
            package: Distribution identity supplying PACKAGE and VERSION tokens.
            computed: Full build version supplying COMPUTED_VERSION.

        Returns:
            A new environment mapping. Values are never evaluated as shell code.

        Raises:
            TaskError: A template contains unsupported or malformed tokens.
        """
        return {key: expand(value, package, computed) for key, value in self.env.items()}

    def render_settings(
        self,
        path: Path,
        package: Package,
        computed: str,
        *,
        changelog: Changelog | None = None,
        source_index_url: str = "",
    ) -> None:
        """Write per-package Fromager YAML for this build.

        PURL metadata records both upstream and computed versions. Expanded histories
        are preserved and must include the primary version.
        The download_source destination filename is pinned to the
        name create_sdist() already writes into the pre-placed sdist cache, so Fromager
        finds our version-rewritten archive instead of deriving a cache filename from
        the upstream index URL's extension (which may not be .tar.gz, e.g. zip-sdist
        packages such as h11 <= 0.7.0 -- see LWLP-5506). The stored config settings are
        copied before modification.

        Args:
            path: YAML destination; missing parent directories are created.
            package: Primary distribution and its upstream version.
            computed: Expected version of the built wheel.
            changelog: Shared history for all configured versions of this primary.
            source_index_url: Simple index serving the staged sdist under the computed
                version. When set, Fromager resolves and downloads the primary through
                a ``pypi-sdist`` source on that index, replacing ``download_source``.

        Raises:
            TaskError: PURL/changelog/download_source settings have incompatible types,
                or ``source``/``resolver_dist`` conflicts with the staged index.
        """
        settings = copy.deepcopy(self.settings)
        purl = settings.setdefault("purl", {})
        history = merge_changelogs(settings.get("changelog", {}), changelog or {})
        settings["changelog"] = history
        download_source = settings.setdefault("download_source", {})
        if not isinstance(purl, dict) or not isinstance(download_source, dict):
            raise TaskError(
                "Fromager purl, changelog, and download_source settings must be mappings"
            )
        purl.update(
            version=computed, upstream=f"pkg:pypi/{package.name}@{quote(package.version, safe='')}"
        )
        if version_history(history, package.version) is None:
            raise TaskError(f"No configured changelog for {package.requirement}")
        LOG.info("Using the primary package's configured changelog")
        if source_index_url:
            if "source" in settings or "resolver_dist" in settings:
                raise TaskError(
                    "Fromager source/resolver_dist settings conflict with the staged sdist index"
                )
            # Mutually exclusive with the legacy download_source setting.
            settings.pop("download_source")
            settings["source"] = {"provider": "pypi-sdist", "index_url": source_index_url}
        else:
            download_source.setdefault(
                "destination_filename", "${canonicalized_name}-${version}.tar.gz"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(settings, sort_keys=False), encoding="utf-8")

    def render_constraints(self, path: Path) -> Path | None:
        """Write a pip-constraints-style file for Fromager's --constraints-file.

        Unlike fromager_settings.project_override.update_build_requires, which only
        edits the primary package's own build-requires list, a constraints file is
        applied by Fromager to both dependency resolution and every build
        environment's pip install -- including transitive build dependencies the
        primary package's settings can never reach.

        Args:
            path: Destination; missing parent directories are created. Left
                untouched when this build declares no constraints.

        Returns:
            path when constraints were written, otherwise None -- the caller
            omits --constraints-file entirely in that case.
        """
        if not self.constraints:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"{c}\n" for c in self.constraints), encoding="utf-8")
        return path


def expand(value: str, package: Package, computed: str) -> str:
    """Expand the PACKAGE, VERSION, and COMPUTED_VERSION template tokens.

    Args:
        value: Template string from a backend environment or rewrite rule.
        package: Distribution identity supplying the upstream tokens.
        computed: Full version to substitute for COMPUTED_VERSION.

    Returns:
        The substituted string, with unrelated characters preserved literally.

    Raises:
        TaskError: A token is unknown, braces are malformed, or a NUL is present.
    """
    tokens = {"PACKAGE": package.name, "VERSION": package.version, "COMPUTED_VERSION": computed}

    def replace(match: re.Match[str]) -> str:
        """Resolve a recognized token or report its unsupported name."""
        try:
            return tokens[match[1]]
        except KeyError as exc:
            raise TaskError(f"Unsupported template token: {match[1]}") from exc

    resolved = re.sub(r"\{([^{}]*)\}", replace, value)
    if "{" in resolved or "}" in resolved or "\x00" in resolved:
        raise TaskError("Malformed template value")
    return resolved
