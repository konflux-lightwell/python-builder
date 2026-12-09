"""Share explicit Fromager package/version histories through the source handoff."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from lightwell_python.config_validation import validate_file
from lightwell_python.runtime import TaskError, read_json

Changelog = dict[str, list[str]]
Catalog = dict[str, Changelog]


def merge_changelogs(*histories: object) -> Changelog:
    """Validate and merge histories without double-counting equivalent versions.

    Args:
        *histories: Fromager changelog mappings keyed by upstream version.

    Returns:
        Independent lists, preserving the first spelling of equivalent versions.
        An explicit empty list remains an explicit zero-entry history.

    Raises:
        TaskError: Histories are malformed or equivalent versions disagree.
    """
    result: Changelog = {}
    keys: dict[Version, str] = {}
    for history in histories:
        if not isinstance(history, dict):
            raise TaskError("Fromager changelog must be an object")
        for key, entries in history.items():
            if not isinstance(key, str):
                raise TaskError("Changelog version keys must be strings")
            try:
                version = Version(key)
            except InvalidVersion as exc:
                raise TaskError(f"Invalid changelog version: {key!r}") from exc
            if version.local is not None:
                raise TaskError("Changelog keys must use public upstream versions")
            if not isinstance(entries, list) or any(
                not isinstance(entry, str) or not entry.strip() for entry in entries
            ):
                raise TaskError("Changelog entries must be lists of nonempty strings")
            if version in keys:
                if result[keys[version]] != entries:
                    raise TaskError(f"Conflicting changelog for version {key}")
            else:
                keys[version] = key
                result[key] = list(entries)
    return result


def version_history(changelog: Changelog, version: str) -> list[str] | None:
    """Find the public version's history, distinguishing absent from empty.

    Args:
        changelog: Validated Fromager changelog mapping.
        version: Upstream or computed package version; local suffixes are ignored.

    Returns:
        Its entries, including an explicit empty list, or None when absent.
    """
    public = Version(Version(version).public)
    return next((entries for key, entries in changelog.items() if Version(key) == public), None)


def collect_changelogs(packages_dir: Path) -> Catalog:
    """Compile range histories and version-specific additions for onboarded versions.

    Args:
        packages_dir: Package JSON files from one pinned build-config checkout.

    Returns:
        Per-package histories selected through the existing version rules. Other
        Fromager settings, such as primary-only environment/source options, are
        not included in this shared catalog.

    Raises:
        TaskError: A config or changelog is malformed or ambiguously matched.
    """
    catalog: Catalog = {}
    for path in sorted(packages_dir.glob("*.json")):
        config = read_json(path)
        errors = validate_file(path)
        if errors:
            raise TaskError(f"Invalid build config {path.name}: " + "; ".join(errors))
        catalog[config["canonical_name"]] = expand_changelogs(config)
    return catalog


def expand_changelogs(config: dict[str, Any]) -> Changelog:
    """Expand validated range histories for onboarded versions only.

    Args:
        config: Validated package configuration with exactly one range per version.

    Returns:
        Fromager histories containing range entries followed by version-specific
        additions. Each version receives its own independent list.

    Raises:
        TaskError: Native histories conflict or contain malformed data.
    """
    result: Changelog = {}
    keys: dict[Version, str] = {}
    for key, body in config["version_configs"].items():
        try:
            specifier = SpecifierSet(key, prereleases=True)
        except InvalidSpecifier:
            specifier = SpecifierSet(f"=={key}", prereleases=True)
        specific = merge_changelogs(body.get("fromager_settings", {}).get("changelog", {}))
        additions = {Version(version): entries for version, entries in specific.items()}
        for value in config["versions"]:
            if Version(value) in specifier:
                public = Version(value).public
                identity = Version(public)
                entries = [*body["changelog"], *additions.get(identity, [])]
                if identity in keys:
                    if result[keys[identity]] != entries:
                        raise TaskError(f"Conflicting changelog for version {public}")
                else:
                    keys[identity] = public
                    result[public] = entries
    return result


def load_changelogs(path: Path) -> Catalog:
    """Validate the optional compiled catalog restored with a source handoff.

    Args:
        path: Catalog JSON path. Missing files identify legacy handoffs.

    Returns:
        A validated catalog, or an empty catalog for a legacy handoff.

    Raises:
        TaskError: The catalog shape, names, or histories are invalid.
    """
    if not path.exists() and not path.is_symlink():
        return {}
    value = read_json(path)
    if not isinstance(value, dict):
        raise TaskError("Changelog catalog must be an object")
    result: Catalog = {}
    for name, history in value.items():
        try:
            valid = isinstance(name, str) and canonicalize_name(name, validate=True) == name
        except ValueError:
            valid = False
        if not valid:
            raise TaskError("Invalid changelog catalog package name")
        result[name] = merge_changelogs(history)
    return result


def render_changelogs(catalog: Catalog, directory: Path) -> None:
    """Render shared histories as one Fromager settings YAML per package.

    Args:
        catalog: Validated package/version history catalog.
        directory: Scratch settings directory passed to every Fromager command.
    """
    directory.mkdir(parents=True, exist_ok=True)
    for name, history in catalog.items():
        (directory / f"{name}.yaml").write_text(
            yaml.safe_dump({"changelog": history}, sort_keys=False), encoding="utf-8"
        )
