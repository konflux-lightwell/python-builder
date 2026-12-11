"""Validate the full build-config schema inherited from calunga-python.

Checks field types, canonical package identity, PEP 440 version coverage,
backend environment tokens, and explicit source-relative rewrite rules.
Changelogs are validated here; other Fromager settings are validated by Fromager.
See NOTICE for source provenance. Runtime file containment is enforced by
lightwell_python.versioning in addition to these static syntax checks.
"""

import json
import re
from pathlib import Path, PurePosixPath

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from lightwell_python.runtime import read_json

REQUIRED_TOP_LEVEL_FIELDS = (
    "package",
    "canonical_name",
    "upstream_registry",
    "lightwell_builds_repo",
    "versions",
    "version_configs",
)
REQUIRED_STRING_FIELDS = (
    "package",
    "canonical_name",
    "upstream_registry",
    "lightwell_builds_repo",
)
OPTIONAL_TOP_LEVEL_FIELDS = (
    "allowed_artifacts",
    "canonical_source",
    "aliases",
    "build_extra",
)
TOP_LEVEL_FIELDS = REQUIRED_TOP_LEVEL_FIELDS + OPTIONAL_TOP_LEVEL_FIELDS
VERSION_CONFIG_FIELDS = (
    "changelog",
    "fromager_settings",
    "tests",
    "allowed_artifacts",
    "env",
    "version_rewrite",
    "canonical_source",
    "build_constraints",
)
CANONICAL_SOURCE_TYPES = ("pypi-sdist", "git")
CANONICAL_SOURCE_FIELDS = ("type", "upstream_url", "internal_url", "ref")
CANONICAL_SOURCE_URL_FIELDS = ("upstream_url", "internal_url")

# Same safe-ref charset balor-fianna's fetch_target_tree._validate_source_ref
# already enforces at pipeline runtime: tags, branches, and commit SHAs.
_GIT_REF_RE = re.compile(r"^[a-zA-Z0-9._/-]+$")
TESTS_FIELDS = ("dependencies", "commands")
VERSION_REWRITE_FIELDS = ("files",)
REWRITE_FILE_FIELDS = ("path", "pattern", "replacement")

# Runtime tokens resolved at pipeline execution time (ADR-0020). This validator only checks
# that referenced token names are among these — it cannot resolve them, since COMPUTED_VERSION
# does not exist until the pipeline actually computes it.
SUPPORTED_TOKENS = {"COMPUTED_VERSION", "PACKAGE", "VERSION"}
TOKEN_PATTERN = re.compile(r"\{([A-Za-z0-9_]+)\}")

# Retain the existing POSIX environment identifier contract for JSON handoffs.
ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _require_nonempty_str(value, label: str, errors: list[str]) -> None:
    """Append a type or empty-string error without interrupting validation."""
    if not isinstance(value, str):
        errors.append(f"{label} must be a string, got {type(value).__name__}")
    elif not value.strip():
        errors.append(f"{label} must be a non-empty string")


def _validate_https_url(value, loc: str, field: str, errors: list[str]) -> None:
    """Require a non-empty string that also starts with 'https://'.

    Reuses _require_nonempty_str for the type/emptiness check; the 'https://'
    check only runs when that check didn't already append an error, so a
    non-string or empty value gets exactly one error, not two.
    """
    label = f"{loc}.{field}"
    before = len(errors)
    _require_nonempty_str(value, label, errors)
    if len(errors) == before and not value.startswith("https://"):
        errors.append(f"{label} must start with 'https://': {value!r}")


def _load_config(path: Path) -> tuple[dict | None, list[str]]:
    """Read and parse the JSON file.

    Returns (config, errors). On a fatal error (invalid JSON or a non-object
    top level), config is None and errors is non-empty.
    """
    try:
        config = read_json(path)
    except json.JSONDecodeError as e:
        return None, [f"Invalid JSON: {e}"]

    if not isinstance(config, dict):
        return None, [f"Top-level value must be an object, got {type(config).__name__}"]

    return config, []


def _validate_top_level(config: dict, path: Path, errors: list[str]) -> None:
    """Validate field shapes and package/canonical-name/filename consistency."""
    # Required top-level fields
    for field in REQUIRED_TOP_LEVEL_FIELDS:
        if field not in config:
            errors.append(f"Missing required field: '{field}'")

    # Unknown top-level fields (strict schema)
    for field in config:
        if field not in TOP_LEVEL_FIELDS:
            errors.append(f"Unknown top-level field: '{field}'")

    # String fields
    package = config.get("package")
    canonical_name = config.get("canonical_name")
    for field in REQUIRED_STRING_FIELDS:
        if field in config:
            _require_nonempty_str(config[field], f"'{field}'", errors)

    # canonical_name must be the PEP 503 canonicalized package name
    if isinstance(package, str) and isinstance(canonical_name, str):
        expected = canonicalize_name(package)
        if canonical_name != expected:
            errors.append(
                f"'canonical_name' ('{canonical_name}') is not the canonical "
                f"form of 'package' ('{package}') — expected '{expected}'"
            )

    # Filename must match canonical_name
    if isinstance(canonical_name, str) and canonical_name and path.stem != canonical_name:
        errors.append(
            f"Filename stem '{path.stem}' does not match 'canonical_name' ('{canonical_name}')"
        )

    if "allowed_artifacts" in config:
        _validate_allowed_artifacts(config["allowed_artifacts"], "allowed_artifacts", errors)
    if "canonical_source" in config:
        _validate_canonical_source(config["canonical_source"], "canonical_source", errors)
    if "aliases" in config:
        _validate_aliases(config["aliases"], "aliases", errors)


def _validate_versions(config: dict, errors: list[str]) -> None:
    """Validate a nonempty list of unique PEP 440 version strings."""
    if "versions" not in config:
        return
    versions = config["versions"]
    if not isinstance(versions, list):
        errors.append(f"'versions' must be a list, got {type(versions).__name__}")
        return
    if not versions:
        errors.append("'versions' must be a non-empty list")
        return

    seen: set[Version] = set()
    for i, v in enumerate(versions):
        loc = f"versions[{i}]"
        if not isinstance(v, str):
            errors.append(f"{loc} must be a string, got {type(v).__name__}")
            continue
        if not v.strip():
            errors.append(f"{loc} must be a non-empty string")
            continue
        try:
            parsed = Version(v)
        except InvalidVersion:
            errors.append(f"{loc}: '{v}' is not a valid PEP 440 version")
            continue
        if parsed in seen:
            errors.append(f"{loc}: duplicate version '{v}'")
        else:
            seen.add(parsed)


def _parse_specifier(key: str, loc: str, errors: list[str]) -> SpecifierSet | None:
    """Parse a PEP 440 specifier, treating bare versions as exact matches."""
    try:
        return SpecifierSet(key, prereleases=True)
    except InvalidSpecifier:
        pass
    try:
        Version(key)
    except InvalidVersion:
        errors.append(f"{loc}: key '{key}' is not a valid PEP 440 specifier or version")
        return None
    return SpecifierSet(f"=={key}", prereleases=True)


def _validate_tests(tests, loc: str, errors: list[str]) -> None:
    """Validate optional test commands and PEP 508 dependency declarations."""
    if not isinstance(tests, dict):
        errors.append(f"{loc} must be an object, got {type(tests).__name__}")
        return
    for field in tests:
        if field not in TESTS_FIELDS:
            errors.append(f"{loc}: unknown field '{field}'")

    deps = tests.get("dependencies")
    if deps is not None:
        if not isinstance(deps, list):
            errors.append(f"{loc}.dependencies must be a list, got {type(deps).__name__}")
        else:
            for i, dep in enumerate(deps):
                dloc = f"{loc}.dependencies[{i}]"
                if not isinstance(dep, str) or not dep.strip():
                    errors.append(f"{dloc} must be a non-empty string")
                    continue
                try:
                    Requirement(dep)
                except InvalidRequirement as e:
                    errors.append(f"{dloc}: invalid PEP 508 requirement '{dep}': {e}")

    cmds = tests.get("commands")
    if cmds is not None:
        if not isinstance(cmds, list):
            errors.append(f"{loc}.commands must be a list, got {type(cmds).__name__}")
        else:
            for i, cmd in enumerate(cmds):
                if not isinstance(cmd, str) or not cmd.strip():
                    errors.append(f"{loc}.commands[{i}] must be a non-empty string")


def _validate_build_constraints(items, loc: str, errors: list[str]) -> None:
    """Validate a nonempty list of pip-constraints-style PEP 508 requirements.

    These are merged into a single file passed to Fromager's --constraints-file,
    which applies to dependency resolution and every build environment's pip
    install -- unlike fromager_settings.project_override.update_build_requires,
    which only reaches the primary package's own build environment.
    """
    if not isinstance(items, list):
        errors.append(f"{loc} must be a list, got {type(items).__name__}")
        return
    if not items:
        errors.append(f"{loc} must be a non-empty list")
        return
    for i, item in enumerate(items):
        iloc = f"{loc}[{i}]"
        if not isinstance(item, str) or not item.strip():
            errors.append(f"{iloc} must be a non-empty string")
            continue
        try:
            Requirement(item)
        except InvalidRequirement as e:
            errors.append(f"{iloc}: invalid PEP 508 requirement '{item}': {e}")


def _validate_build_extra(config: dict, errors: list[str]) -> None:
    """Validate an optional list of ``name==version`` companion requirements.

    The pin is the companion version built and installed with this package.
    Cross-file checks (the companion config exists, and the pin is one of its
    versions) belong to the calunga-python corpus validator.
    """
    if "build_extra" not in config:
        return
    items = config["build_extra"]
    if not isinstance(items, list):
        errors.append(f"'build_extra' must be a list, got {type(items).__name__}")
        return
    if not items:
        errors.append("'build_extra' must be a non-empty list")
        return
    seen: set[str] = set()
    for i, item in enumerate(items):
        iloc = f"build_extra[{i}]"
        req = _pinned_requirement(item, iloc, errors)
        if req is None:
            continue
        if req.name in seen:
            errors.append(f"{iloc}: duplicate package '{req.name}'")
        else:
            seen.add(req.name)


def _pinned_requirement(item, iloc: str, errors: list[str]) -> Requirement | None:
    """Return a canonical ``name==version`` requirement, or None after recording errors."""
    if not isinstance(item, str) or not item.strip():
        errors.append(f"{iloc} must be a non-empty string")
        return None
    raw_name = item.split("==", 1)[0].strip()
    if "[" in raw_name or raw_name != canonicalize_name(raw_name):
        errors.append(f"{iloc} ('{item}') must use a canonical package name")
        return None
    try:
        req = Requirement(item)
    except InvalidRequirement as e:
        errors.append(f"{iloc}: invalid PEP 508 requirement '{item}': {e}")
        return None
    specs = list(req.specifier)
    if req.marker or req.url or req.extras or len(specs) != 1 or specs[0].operator != "==":
        errors.append(f"{iloc} ('{item}') must be a '==' pin with no extras, marker, or URL")
        return None
    try:
        Version(specs[0].version)
    except InvalidVersion:
        errors.append(f"{iloc} ('{item}') must pin an exact version")
        return None
    return req


def _validate_allowed_artifacts(allowed, loc: str, errors: list[str]) -> None:
    """Require unique canonical package names in the source-build allowlist."""
    if not isinstance(allowed, list):
        errors.append(f"{loc} must be a list, got {type(allowed).__name__}")
        return
    if not allowed:
        errors.append(f"{loc} must be a non-empty list")
        return
    seen: set[str] = set()
    for i, item in enumerate(allowed):
        iloc = f"{loc}[{i}]"
        if not isinstance(item, str) or not item.strip():
            errors.append(f"{iloc} must be a non-empty string")
            continue
        expected = canonicalize_name(item)
        if item != expected:
            errors.append(f"{iloc} ('{item}') is not PEP 503 canonicalized — expected '{expected}'")
            continue
        if item in seen:
            errors.append(f"{loc}: duplicate entry '{item}'")
        else:
            seen.add(item)


def _validate_aliases(aliases, loc: str, errors: list[str]) -> None:
    """Require unique, nonempty strings for optional package rename aliases."""
    if not isinstance(aliases, list):
        errors.append(f"{loc} must be a list, got {type(aliases).__name__}")
        return
    seen: set[str] = set()
    for i, item in enumerate(aliases):
        iloc = f"{loc}[{i}]"
        if not isinstance(item, str) or not item.strip():
            errors.append(f"{iloc} must be a non-empty string")
            continue
        if item in seen:
            errors.append(f"{loc}: duplicate entry '{item}'")
        else:
            seen.add(item)


def _check_tokens_only(value: str, loc: str, errors: list[str]) -> None:
    """Check supported tokens and reject malformed brace syntax.

    This is a static, name-only check: it cannot verify a token will actually
    resolve at runtime (there is no COMPUTED_VERSION at validation time).
    """
    for match in TOKEN_PATTERN.finditer(value):
        name = match.group(1)
        if name not in SUPPORTED_TOKENS:
            errors.append(f"{loc}: unknown token '{{{name}}}' in {value!r}")

    # Anything left over after stripping recognized {TOKEN} forms indicates a
    # stray/malformed brace (e.g. '{' with no closing '}', or an empty '{}').
    stripped = TOKEN_PATTERN.sub("", value)
    if "{" in stripped or "}" in stripped:
        errors.append(f"{loc}: malformed token syntax in {value!r}")


def _validate_env(env, loc: str, errors: list[str]) -> None:
    """Validate environment names and nonempty strings with supported tokens."""
    if not isinstance(env, dict):
        errors.append(f"{loc} must be an object, got {type(env).__name__}")
        return
    for key, value in env.items():
        if not isinstance(key, str) or not ENV_KEY_PATTERN.match(key):
            errors.append(f"{loc}: key {key!r} is not a valid environment variable identifier")
            continue
        vloc = f"{loc}.{key}"
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{vloc} must be a non-empty string")
            continue
        _check_tokens_only(value, vloc, errors)


def _validate_rewrite_file(entry, loc: str, errors: list[str]) -> None:
    """Validate one version_rewrite.files[] entry: {path, pattern, replacement}."""
    if not isinstance(entry, dict):
        errors.append(f"{loc} must be an object, got {type(entry).__name__}")
        return

    for field in entry:
        if field not in REWRITE_FILE_FIELDS:
            errors.append(f"{loc}: unknown field '{field}'")
    for field in REWRITE_FILE_FIELDS:
        if field not in entry:
            errors.append(f"{loc}: missing required field '{field}'")

    path = entry.get("path")
    if "path" in entry:
        if not isinstance(path, str) or not path.strip():
            errors.append(f"{loc}.path must be a non-empty string")
        elif "\\" in path:
            # PurePosixPath treats '\' as a literal filename character, not a
            # separator, so a payload like '..\\etc\\passwd' would otherwise
            # silently bypass the '..'-segment check below.
            errors.append(f"{loc}.path must use forward slashes, not backslashes: {path!r}")
        else:
            # Static syntax check only: no absolute paths, no '..' segments,
            # and no directory-shaped paths (a trailing '/' or bare '.') --
            # this must be a file path. Whether the path actually lands
            # inside the checked-out source/ tree can only be confirmed at
            # pipeline runtime.
            p = PurePosixPath(path)
            if p.is_absolute() or ".." in p.parts or path.endswith("/") or str(p) == ".":
                errors.append(
                    f"{loc}.path must be a file path relative to the package source root: {path!r}"
                )

    pattern = entry.get("pattern")
    if "pattern" in entry:
        if not isinstance(pattern, str) or not pattern.strip():
            errors.append(f"{loc}.pattern must be a non-empty string")
        else:
            try:
                re.compile(pattern)
            except re.error as e:
                errors.append(f"{loc}.pattern: invalid regex {pattern!r}: {e}")

    replacement = entry.get("replacement")
    if "replacement" in entry:
        if not isinstance(replacement, str) or not replacement.strip():
            errors.append(f"{loc}.replacement must be a non-empty string")
        else:
            _check_tokens_only(replacement, f"{loc}.replacement", errors)


def _validate_canonical_source(cs, loc: str, errors: list[str]) -> None:
    """Validate a 'canonical_source' object (LWLP-2111).

    See CANONICAL_SOURCE_TYPES above for the type contract.
    """
    if not isinstance(cs, dict):
        errors.append(f"{loc} must be an object, got {type(cs).__name__}")
        return

    for field in cs:
        if field not in CANONICAL_SOURCE_FIELDS:
            errors.append(f"{loc}: unknown field '{field}'")

    if "type" not in cs:
        errors.append(f"{loc}: missing required field 'type'")
        return

    source_type = cs["type"]
    if source_type not in CANONICAL_SOURCE_TYPES:
        errors.append(
            f"{loc}.type: must be one of {list(CANONICAL_SOURCE_TYPES)}, got {source_type!r}"
        )
        return

    if source_type == "pypi-sdist":
        for field in (*CANONICAL_SOURCE_URL_FIELDS, "ref"):
            if field in cs:
                errors.append(f"{loc}.{field} is not allowed for type 'pypi-sdist'")
        return

    # type == "git"
    if "upstream_url" not in cs:
        errors.append(f"{loc}: missing required field 'upstream_url' for type 'git'")
    else:
        _validate_https_url(cs["upstream_url"], loc, "upstream_url", errors)

    if "internal_url" in cs:
        _validate_https_url(cs["internal_url"], loc, "internal_url", errors)

    if "ref" not in cs:
        errors.append(f"{loc}: missing required field 'ref' for type 'git'")
    else:
        ref = cs["ref"]
        if not isinstance(ref, str) or not ref.strip():
            errors.append(f"{loc}.ref must be a non-empty string")
        elif ref.startswith("-"):
            errors.append(f"{loc}.ref must not start with '-': {ref!r}")
        elif ".." in ref:
            errors.append(f"{loc}.ref must not contain '..': {ref!r}")
        elif not _GIT_REF_RE.match(ref):
            errors.append(
                f"{loc}.ref contains invalid characters "
                f"(allowed: alphanumeric, '.', '_', '-', '/'): {ref!r}"
            )


def _validate_version_rewrite(vr, loc: str, errors: list[str]) -> None:
    """Require a nonempty list of valid path/pattern/replacement rewrite rules."""
    if not isinstance(vr, dict):
        errors.append(f"{loc} must be an object, got {type(vr).__name__}")
        return
    for field in vr:
        if field not in VERSION_REWRITE_FIELDS:
            errors.append(f"{loc}: unknown field '{field}'")

    if "files" not in vr:
        errors.append(f"{loc}: missing required field 'files'")
        return

    files = vr["files"]
    if not isinstance(files, list):
        errors.append(f"{loc}.files must be a list, got {type(files).__name__}")
    elif not files:
        errors.append(f"{loc}.files must be a non-empty list")
    else:
        for i, entry in enumerate(files):
            _validate_rewrite_file(entry, f"{loc}.files[{i}]", errors)


def _validate_history(value, loc: str, errors: list[str], *, allow_empty: bool = False) -> None:
    """Validate a range history or version-specific additions."""
    if not isinstance(value, list) or (not value and not allow_empty):
        qualifier = "a list" if allow_empty else "a non-empty list"
        errors.append(f"{loc} must be {qualifier} of non-empty strings")
        return
    for index, entry in enumerate(value):
        _require_nonempty_str(entry, f"{loc}[{index}]", errors)


def _validate_specific_changelog(value, loc: str, errors: list[str]) -> None:
    """Validate native Fromager version-keyed additions to a range history."""
    if not isinstance(value, dict):
        errors.append(f"{loc} must be an object")
        return
    seen: dict[Version, object] = {}
    for key, entries in value.items():
        label = f"{loc}['{key}']"
        try:
            version = Version(key)
        except InvalidVersion:
            errors.append(f"{label}: invalid changelog version")
            continue
        if version.local is not None:
            errors.append(f"{label}: changelog keys must use public upstream versions")
        if version in seen and seen[version] != entries:
            errors.append(f"{label}: conflicting changelog for equivalent versions")
        seen[version] = entries
        _validate_history(entries, label, errors, allow_empty=True)


def _validate_config_body(config, loc: str, errors: list[str]) -> None:
    """Validate the supported fields of a per-version configuration object."""
    if not isinstance(config, dict):
        errors.append(f"{loc} must be an object, got {type(config).__name__}")
        return

    for field in config:
        if field not in VERSION_CONFIG_FIELDS:
            errors.append(f"{loc}: unknown field '{field}'")

    if "changelog" not in config:
        errors.append(f"{loc}: missing required field 'changelog'")
    else:
        _validate_history(config["changelog"], f"{loc}.changelog", errors)

    # Apart from changelog additions, Fromager settings are passed through.
    if "fromager_settings" in config and not isinstance(config["fromager_settings"], dict):
        errors.append(
            f"{loc}.fromager_settings must be an object, "
            f"got {type(config['fromager_settings']).__name__}"
        )
    elif "changelog" in config.get("fromager_settings", {}):
        _validate_specific_changelog(
            config["fromager_settings"]["changelog"], f"{loc}.fromager_settings.changelog", errors
        )
    if "tests" in config:
        _validate_tests(config["tests"], f"{loc}.tests", errors)
    if "allowed_artifacts" in config:
        _validate_allowed_artifacts(config["allowed_artifacts"], f"{loc}.allowed_artifacts", errors)
    if "env" in config:
        _validate_env(config["env"], f"{loc}.env", errors)
    if "version_rewrite" in config:
        _validate_version_rewrite(config["version_rewrite"], f"{loc}.version_rewrite", errors)
    if "canonical_source" in config:
        _validate_canonical_source(config["canonical_source"], f"{loc}.canonical_source", errors)
    if "build_constraints" in config:
        _validate_build_constraints(config["build_constraints"], f"{loc}.build_constraints", errors)


def _validate_version_configs(config: dict, errors: list[str]) -> None:
    """Validate unique PEP 440 specifiers and their configuration bodies."""
    if "version_configs" not in config:
        return
    vcs = config["version_configs"]
    if not isinstance(vcs, dict):
        errors.append(f"'version_configs' must be an object, got {type(vcs).__name__}")
        return

    # Detect distinct keys that resolve to the same specifier, e.g. '0.4.0'
    # and '==0.4.0'. Normalized via str(SpecifierSet).
    seen: dict[str, str] = {}
    for key, cfg in vcs.items():
        loc = f"version_configs['{key}']"
        spec = _parse_specifier(key, loc, errors)
        if spec is not None:
            norm = str(spec)
            if norm in seen:
                errors.append(
                    f"{loc}: duplicate specifier (same as version_configs['{seen[norm]}'])"
                )
            else:
                seen[norm] = key
        _validate_config_body(cfg, loc, errors)


def _validate_cross_references(config: dict, errors: list[str]) -> None:
    """Require each declared version to match exactly one configured range."""
    vcs = config.get("version_configs")
    if not isinstance(vcs, dict):
        return

    versions = config.get("versions")
    if not isinstance(versions, list):
        return

    rules: list[tuple[str, SpecifierSet]] = []
    for key in vcs:
        spec = _parse_specifier(key, "", [])
        if spec is not None:
            rules.append((key, spec))

    # Every version in versions must match exactly one rule
    for v_str in versions:
        if not isinstance(v_str, str):
            continue
        try:
            v_obj = Version(v_str)
        except InvalidVersion:
            continue
        matched = [k for k, spec in rules if v_obj in spec]
        if len(matched) == 0:
            errors.append(
                f"Version '{v_str}' in 'versions' does not match any entry in 'version_configs'"
            )
        elif len(matched) > 1:
            errors.append(
                f"Version '{v_str}' in 'versions' matches multiple overlapping "
                f"'version_configs' entries: {matched}"
            )


def validate_file(path: Path) -> list[str]:
    """Validate a complete package build-config document.

    Args:
        path: JSON package config whose filename stem must match canonical_name.

    Returns:
        Human-readable schema errors, or an empty list for a valid document. Checks
        include required fields, version-range coverage, backend tokens, rewrite
        rules, test settings, and canonical artifact names.

    Raises:
        TaskError: JSON contains duplicate keys.
        OSError: The file cannot be read.
    """
    config, errors = _load_config(path)
    if config is None:
        return errors

    _validate_top_level(config, path, errors)
    _validate_build_extra(config, errors)
    _validate_versions(config, errors)
    _validate_version_configs(config, errors)
    _validate_cross_references(config, errors)
    return errors
