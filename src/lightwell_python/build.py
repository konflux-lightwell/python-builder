"""Fromager execution, auditwheel repair, and artifact collection in Python."""

from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
import zipfile
from collections.abc import Collection, Generator
from contextlib import contextmanager
from pathlib import Path

from packaging.utils import canonicalize_name, parse_sdist_filename, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from lightwell_python.build_summary import write_checkout_build_summary
from lightwell_python.runtime import Package, Runner, TaskError, log_stage, read_json, sha256
from lightwell_python.wheel_metadata import normalize_wheel_record, patch_wheel, system_libraries

LOG = logging.getLogger(__name__)


@contextmanager
def backend_environment(
    base: dict[str, str], secret: Path | None
) -> Generator[dict[str, str], None, None]:
    """Prepare a build environment with optional temporary Pulp credentials.

    Args:
        base: Existing environment to copy; it is never mutated.
        secret: Optional mounted secret directory. SERVICE_ACCOUNT_* files take
            precedence over username/password files and inherited values.

    Yields:
        A copy of the environment with NETRC pointing to a private temporary file
        when both credentials are available. The file is removed on context exit,
        including when the build raises an exception.
    """
    environment = dict(base)
    credentials = {}
    for key, alternate in (
        ("SERVICE_ACCOUNT_USERNAME", "username"),
        ("SERVICE_ACCOUNT_PASSWORD", "password"),
    ):
        value = base.get(key, "")
        if secret:
            for name in (key, alternate):
                path = secret / name
                if path.is_file():
                    value = path.read_text(encoding="utf-8").rstrip("\n")
                    break
        credentials[key] = value
    with tempfile.TemporaryDirectory(prefix="lightwell-netrc-") as directory:
        username = credentials["SERVICE_ACCOUNT_USERNAME"]
        password = credentials["SERVICE_ACCOUNT_PASSWORD"]
        if username and password:
            netrc = Path(directory) / "netrc"
            netrc.touch(mode=0o600)
            netrc.write_text(
                f"machine packages.redhat.com login {json.dumps(username)} "
                f"password {json.dumps(password)}\n",
                encoding="utf-8",
            )
            environment["NETRC"] = str(netrc)
        yield environment


def _fromager_common_args(
    settings: Path,
    overrides: Path,
    jobs: int | None,
    constraints_file: Path | None = None,
) -> list[str | Path]:
    """Assemble the Fromager CLI prefix shared by bootstrap/build-sequence/step calls.

    Args:
        settings: Directory containing resolved per-package Fromager YAML.
        overrides: Builder-provided directory containing settings.yaml and patches.
        jobs: Optional Fromager parallelism limit.
        constraints_file: Optional rendered build-config constraints file. Unlike
            --settings-dir, Fromager applies this to every build environment's
            pip install, not just the primary package's.

    Returns:
        The ``fromager`` executable followed by its settings/constraints/patches/jobs flags.
    """
    common: list[str | Path] = [
        "fromager",
        "--settings-file",
        overrides / "settings.yaml",
        "--settings-dir",
        settings,
    ]
    if constraints_file is not None:
        common += ["--constraints-file", constraints_file]
    if (overrides / "patches").is_dir():
        common += ["--patches-dir", overrides / "patches"]
    if jobs:
        common += ["--jobs", str(jobs)]
    return common


def _repair_output_wheels(
    runner: Runner,
    wheels: Path,
    environment: dict[str, str],
    cached: Collection[Path] = (),
) -> None:
    """Repair native wheels and update embedded SBOMs under a shared log stage.

    Args:
        runner: Adapter for auditwheel repair/show commands.
        wheels: Fromager wheel download directory, modified in place.
        environment: Backend environment inherited by auditwheel.
        cached: Wheels reused unchanged from the wheel cache; never rewritten.

    Raises:
        TaskError: Shared-library basenames conflict, auditwheel fails, or wheel
            metadata cannot be rewritten safely.
    """
    with log_stage("Repair native wheels and update embedded SBOMs"):
        repair_wheels(runner, wheels, environment, cached=cached)


def run_fromager(
    runner: Runner,
    output: Path,
    sdists: Path,
    settings: Path,
    package: Package,
    environment: dict[str, str],
    wheel_server: str = "",
    *,
    overrides: Path = Path("/usr/local/share/fromager/overrides"),
    jobs: int | None = None,
    constraints_file: Path | None = None,
    hermetic: bool = True,
) -> None:
    """Bootstrap dependencies, build the resolved order, and repair wheels.

    Args:
        runner: Adapter used to execute Fromager and auditwheel.
        output: New build output directory; it must not already exist.
        sdists: Writable sdist cache with the pre-placed primary source archive.
        settings: Directory containing resolved per-package Fromager YAML.
        package: Primary distribution and exact upstream version to build.
        environment: Backend environment, including any temporary credentials.
        wheel_server: Optional cache URL; empty disables prebuilt-wheel lookup.
        overrides: Builder-provided directory containing settings.yaml and patches.
        jobs: Optional Fromager parallelism limit.
        constraints_file: Optional rendered build-config constraints file, applied
            to both bootstrap resolution and every build environment's pip install.
        hermetic: Require Fromager network isolation for every build command.
            Fromager's default silently falls back to non-isolated builds when
            its startup probe fails; the explicit flag makes that a hard error.

    Raises:
        TaskError: A tool fails, the build summary is absent, or wheel repair fails.
        FileExistsError: The output directory already exists.
    """
    output.mkdir(parents=True, exist_ok=False)
    common = _fromager_common_args(settings, overrides, jobs, constraints_file)
    if hermetic:
        # Explicit flag: fromager hard-fails when isolation is unavailable
        # instead of silently building with network access.
        common += ["--network-isolation"]
    cache = ["--cache-wheel-server-url", wheel_server] if wheel_server else []
    # Wheel ZIP timestamps must be at least 1980-01-01, even for reproducible builds.
    env = environment | {"FROMAGER_SDISTS_REPO": str(sdists), "SOURCE_DATE_EPOCH": "315532800"}
    with log_stage("Fromager bootstrap and dependency resolution"):
        runner.run([*common, "bootstrap", package.requirement, *cache], cwd=output, env=env)
    with log_stage("Fromager build sequence"):
        runner.run(
            [*common, "build-sequence", "work-dir/build-order.json", *cache], cwd=output, env=env
        )
    summary = output / "work-dir/build-sequence-summary.json"
    if not summary.is_file():
        raise TaskError("Fromager did not produce a build sequence summary")
    shutil.copyfile(summary, output / f"build-sequence-summary-{package.name}.json")
    wheels = output / "wheels-repo/downloads"
    _repair_output_wheels(runner, wheels, env, cached=cached_wheels(summary, wheels))


def run_fromager_checkout(
    runner: Runner,
    output: Path,
    checkout: Path,
    settings: Path,
    package: Package,
    computed: str,
    environment: dict[str, str],
    wheel_server: str = "",
    *,
    overrides: Path = Path("/usr/local/share/fromager/overrides"),
    jobs: int | None = None,
    constraints_file: Path | None = None,
    hermetic: bool = True,
) -> None:
    """Build a package from a pre-staged git checkout using Fromager's step commands.

    Unlike ``run_fromager``, this does not bootstrap or run ``build-sequence``: a
    git checkout is a single already-known source, so this stages it directly into
    Fromager's work directory and drives ``step prepare-build`` / ``build-sdist`` /
    ``build-wheel`` in sequence. ``step`` subcommands do not write a build summary,
    so one is synthesized here instead of copied from Fromager's own output.

    This CONSUMES the passed checkout: ``checkout.parent`` (``<base>``, including
    its sibling ``.git``) is moved, not copied, into Fromager's work directory, so
    it no longer exists at its original location once this returns. Callers must
    pass a scratch copy they don't need afterward, never the restored input
    directly.

    Args:
        runner: Adapter used to execute Fromager and auditwheel.
        output: New build output directory; it must not already exist.
        checkout: Inner content directory of the staged checkout, i.e.
            ``<base>/<base>`` where ``checkout.parent`` (``<base>``) also holds the
            checkout's ``.git`` directory. Moved (not copied) into ``output``.
        settings: Directory containing resolved per-package Fromager YAML.
        package: Primary distribution being built.
        computed: Full version Fromager should build and tag the wheel with.
        environment: Backend environment, including any temporary credentials.
        wheel_server: Optional prebuilt-wheel cache URL. Unlike ``run_fromager``'s
            bootstrap/build-sequence path, an empty value here does *not* mean
            "resolve from source instead" -- ``step`` commands never fall back to
            resolving build-system/backend dependencies from PyPI the way
            ``bootstrap`` does, so an empty cache leaves them with nothing to
            install from at all. Empty falls back to the public PyPI index so a
            Validated (no-cache) checkout build can still install its build-time
            dependencies.
        overrides: Builder-provided directory containing settings.yaml and patches.
        jobs: Optional Fromager parallelism limit.
        constraints_file: Optional rendered build-config constraints file, applied
            to every step's build environment pip install.
        hermetic: Require Fromager network isolation for every build command.
            Fromager's default silently falls back to non-isolated builds when
            its startup probe fails; the explicit flag makes that a hard error.

    Raises:
        TaskError: A tool fails or no wheel is produced.
        FileExistsError: The output directory already exists.
    """
    if not checkout.is_dir():
        raise TaskError(f"Checkout directory is missing: {checkout}")
    output.mkdir(parents=True, exist_ok=False)
    base = f"{package.name}-{computed}"
    work_dir = output / "work-dir"
    work_dir.mkdir(parents=True, exist_ok=True)
    shutil.move(str(checkout.parent), work_dir / base)
    common = _fromager_common_args(settings, overrides, jobs, constraints_file)
    if hermetic:
        # Explicit flag: fromager hard-fails when isolation is unavailable
        # instead of silently building with network access.
        common += ["--network-isolation"]
    env = environment | {"SOURCE_DATE_EPOCH": "315532800"}
    # See the wheel_server docstring above: "step" has no bootstrap-style PyPI
    # fallback for build-system/backend dependencies, so it always needs a real
    # index, not just an optional cache.
    effective_wheel_server = wheel_server or "https://pypi.org/simple/"
    with log_stage("Fromager checkout build sequence"):
        for step in ("prepare-build", "build-sdist", "build-wheel"):
            wheel_option = (
                ["--wheel-server-url", effective_wheel_server]
                if step in ("prepare-build", "build-wheel")
                else []
            )
            runner.run(
                [*common, "step", step, *wheel_option, package.name, computed],
                cwd=output,
                env=env,
            )
    # Fromager's "step build-wheel" only moves prior build output into
    # wheels-repo/downloads as a side effect of starting its wheel server
    # *before* building, not after: the wheel it just built is left behind in
    # wheels-repo/build. Fromager's own e2e test for "step" usage
    # (e2e/test_build_steps.sh) does this same move manually; do it here too.
    wheels_build_dir = output / "wheels-repo/build"
    wheels = output / "wheels-repo/downloads"
    wheels.mkdir(parents=True, exist_ok=True)
    built = {wheel.name for wheel in wheels_build_dir.glob("*.whl")}
    for wheel in sorted(wheels_build_dir.glob("*.whl")):
        shutil.move(str(wheel), wheels / wheel.name)
    if not any(wheels.glob("*.whl")):
        raise TaskError("Fromager produced no wheel")
    summary = output / f"build-sequence-summary-{package.name}.json"
    write_checkout_build_summary(summary, package.name, computed)
    # ``step`` builds exactly the one distribution it is given and installs build dependencies
    # from the wheel server, so the synthesized summary names the only wheel built from source.
    # Anything Fromager left in the build directory counts as built as well, so a wheel built
    # here is never skipped by mistake; every remaining wheel was resolved from the cache and
    # must keep its published bytes.
    cached = cached_wheels(summary, wheels, only_listed_are_built=True, built=built)
    _repair_output_wheels(runner, wheels, env, cached=cached)


def cached_wheels(
    summary: Path,
    wheels: Path,
    *,
    only_listed_are_built: bool = False,
    built: Collection[str] = (),
) -> list[Path]:
    """List wheels in ``wheels`` that the build reused from the wheel cache.

    Fromager's summary entries (0.105, ``BuildSequenceEntry``) always carry ``name``,
    ``version``, ``prebuilt`` and ``skipped``. ``prebuilt`` marks a prebuilt wheel and
    ``skipped`` an already existing one; both mean the wheel was not built here. A
    name/version pair built from source takes precedence over a cached entry, matching
    ``build_manifest``.

    Args:
        summary: Fromager ``build-sequence-summary.json`` (a list of entries).
        wheels: Fromager wheel download directory.
        only_listed_are_built: The summary lists exactly what this run built (the
            synthesized checkout summary), so any wheel it does not name was
            resolved from the cache. Otherwise only entries marked skipped or
            prebuilt count as cached.
        built: Filenames this run is known to have built (for example those found in
            Fromager's build directory). They are never classified as cached, so a
            wheel built from source is repaired even if the summary does not name it.

    Returns:
        Wheels reused from the cache. Each is logged with the reason it was classified.

    Raises:
        TaskError: The summary is not a list of objects, or an entry does not have the
            schema above. An unrecognized entry would otherwise be skipped silently and
            leave a cached wheel to be rewritten.
    """
    entries = read_json(summary)
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise TaskError(f"Build summary must be a list of objects: {summary.name}")
    produced: set[tuple[str, Version]] = set()
    reused: dict[tuple[str, Version], str] = {}
    for index, entry in enumerate(entries):
        name, version = entry.get("name"), entry.get("version")
        prebuilt, skipped = entry.get("prebuilt"), entry.get("skipped", False)
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(version, str)
            or not version
            or not isinstance(prebuilt, bool)
            or not isinstance(skipped, bool)
        ):
            raise TaskError(
                f"Unrecognized build summary entry {index} in {summary.name}: expected "
                f"name, version, prebuilt and optional skipped, got keys {sorted(entry)}"
            )
        try:
            key = (canonicalize_name(name), Version(version))
        except InvalidVersion as err:
            raise TaskError(
                f"Invalid version {version!r} in build summary entry {index}: {summary.name}"
            ) from err
        if prebuilt or skipped:
            reused[key] = "prebuilt" if prebuilt else "skipped: wheel already present"
        else:
            produced.add(key)
    found = []
    for wheel in sorted(wheels.glob("*.whl")):
        wheel_name, wheel_version, _, _ = parse_wheel_filename(wheel.name)
        key = (wheel_name, wheel_version)
        if wheel.name in built or key in produced:
            continue
        reason = reused.get(key)
        if reason is None and only_listed_are_built:
            reason = "not built in this run"
        if reason is not None:
            LOG.info("Reusing cached wheel unchanged: %s (%s)", wheel.name, reason)
            found.append(wheel)
    return found


def repair_wheels(
    runner: Runner,
    wheels: Path,
    environment: dict[str, str],
    cached: Collection[Path] = (),
) -> None:
    """Repair native Linux wheels and update publishable wheel SBOMs.

    Normalize legacy RECORDs only before auditwheel repair or inspection. Wheels
    selected for neither native repair nor publication are left untouched, as are
    wheels in ``cached``: they were published by an earlier build, so rewriting them
    (even without changing any file) alters their bytes under the same filename.

    Args:
        runner: Adapter for auditwheel repair/show commands.
        wheels: Fromager wheel download directory, modified in place.
        environment: Backend environment inherited by auditwheel.
        cached: Wheels reused from the wheel cache; skipped entirely.

    Raises:
        TaskError: auditwheel fails (including when a wheel needs a shared
            library whose basename differs between wheels) or wheel metadata
            cannot be rewritten safely.
    """
    reused = {path.resolve() for path in cached}
    if reused:
        LOG.info("Leaving %d wheel(s) reused from the wheel cache unchanged", len(reused))
    native = [w for w in sorted(wheels.glob("*linux_x86_64.whl")) if w.resolve() not in reused]
    LOG.info("Native wheels requiring repair: %d", len(native))
    if native:
        with tempfile.TemporaryDirectory(prefix="lightwell-libs-") as directory:
            libraries = Path(directory)
            owners: dict[str, str] = {}
            ambiguous: set[str] = set()
            for wheel in native:
                normalize_wheel_record(wheel)
                _extract_shared_libraries(wheel, libraries, owners, ambiguous)
            if ambiguous:
                LOG.warning(
                    "Omitted ambiguous shared libraries from the repair search path: %s",
                    ", ".join(sorted(ambiguous)),
                )
            inherited = environment.get(
                "LD_LIBRARY_PATH", runner.environment.get("LD_LIBRARY_PATH", "")
            )
            env = environment | {
                "LD_LIBRARY_PATH": directory + (":" + inherited if inherited else "")
            }
            runner.run(["auditwheel", "repair", *native, "-w", wheels], env=env)
    publishable_wheels = [
        wheel
        for wheel in sorted(wheels.glob("*.whl"))
        if publishable(wheel) and wheel.resolve() not in reused
    ]
    LOG.info("Wheels to process for publication: %d", len(publishable_wheels))
    for index, wheel in enumerate(publishable_wheels, start=1):
        LOG.info("Processing wheel %d/%d: %s", index, len(publishable_wheels), wheel.name)
        libraries_by_name = {}
        if "manylinux" in wheel.name:
            normalize_wheel_record(wheel)
            report = runner.run(["auditwheel", "show", wheel], env=environment, capture=True)
            libraries_by_name = system_libraries(report)
        patch_wheel(wheel, libraries_by_name)


def _extract_shared_libraries(
    wheel: Path, destination: Path, owners: dict[str, str], ambiguous: set[str]
) -> None:
    """Flatten a wheel's shared libraries into one directory for auditwheel.

    A basename shipped with different content by two wheels (e.g. the extension
    module of two versions of one package) cannot be represented in a flat
    namespace. It is removed and recorded in ``ambiguous`` rather than aborting:
    a wheel that actually links against it then fails in auditwheel unless the
    same soname also resolves from the builder image's system library paths
    (auditwheel searches the wheel, RPATH, ``LD_LIBRARY_PATH``, then ld.so
    dirs). In that narrow case auditwheel vendors the system copy instead of
    failing; repair never picks either of the conflicting wheel copies.

    Args:
        wheel: Wheel to read shared libraries from.
        destination: Flat directory placed on LD_LIBRARY_PATH.
        owners: Basename to the wheel that first supplied it; updated in place.
        ambiguous: Basenames with conflicting content; updated in place.
    """
    with zipfile.ZipFile(wheel) as archive:
        for name in archive.namelist():
            if name.endswith("/") or not re.search(r"\.so(?:\.|$)", name):
                continue

            basename = Path(name).name
            if basename in ambiguous:
                continue
            target = destination / basename
            with archive.open(name) as source:
                if target.exists():
                    if source.read() != target.read_bytes():
                        LOG.warning(
                            "Shared library %s differs between %s and %s",
                            basename,
                            owners[basename],
                            wheel.name,
                        )
                        target.unlink()
                        ambiguous.add(basename)
                    continue
                owners[basename] = wheel.name
                with target.open("wb") as output:
                    shutil.copyfileobj(source, output)


def publishable(wheel: Path) -> bool:
    """Check whether a wheel has an accepted publication platform tag.

    Args:
        wheel: Wheel path; only its filename is inspected.

    Returns:
        True for pure Python or manylinux wheels. Unrepaired Linux wheels are false.
    """
    _, _, _, tags = parse_wheel_filename(wheel.name)
    return any(
        (tag.abi == "none" and tag.platform == "any") or tag.platform.startswith("manylinux")
        for tag in tags
    )


def sync_sdists(source: Path, destination: Path, package: Package, computed: str) -> None:
    """Copy built source archives into the collection directory.

    Args:
        source: Directory searched recursively for built tar.gz archives.
        destination: Directory receiving the flattened archive filenames.
        package: Primary distribution whose upstream filename may need renaming.
        computed: Full version to use in the primary archive's destination filename.

    Raises:
        TaskError: Two different archives would occupy the same destination path.
    """
    destination.mkdir(parents=True, exist_ok=True)
    for path in sorted(source.rglob("*.tar.gz")):
        name, version = parse_sdist_filename(path.name)
        target_name = (
            f"{package.name}-{computed}.tar.gz"
            if name == package.name and version == Version(package.version)
            else path.name
        )
        target = destination / target_name
        if target.exists() and sha256(path) != sha256(target):
            raise TaskError(f"Conflicting built sdists: {target_name}")
        if path.resolve() != target.resolve():
            shutil.copyfile(path, target)


def _warn_duplicate_distributions(wheels: list[Path]) -> None:
    """Log a warning for each distribution that has more than one wheel version.

    Fromager resolves requirement rules independently, so a tree can contain two
    versions of one package. This is not an error, but no single consistent
    resolution would select both, so make it visible in the build log.

    Args:
        wheels: Publishable wheels about to be staged.
    """
    versions: dict[str, set[Version]] = {}
    for wheel in wheels:
        name, version, _, _ = parse_wheel_filename(wheel.name)
        versions.setdefault(name, set()).add(version)
    for distribution, found in sorted(versions.items()):
        if len(found) > 1:
            LOG.warning(
                "Multiple versions of %s in the wheel set: %s",
                distribution,
                ", ".join(str(v) for v in sorted(found)),
            )


def collect_artifacts(output: Path, destination: Path) -> None:
    """Collect publishable wheels, built sdists, and build summaries.

    Args:
        output: Fromager output tree containing wheels-repo and sdists-repo.
        destination: New directory to stage the final OCI image contents.

    Raises:
        FileExistsError: The staging directory already exists.
        TaskError: No artifacts exist or differing files share a destination basename.
    """
    destination.mkdir(parents=True, exist_ok=False)
    files = [p for p in sorted((output / "wheels-repo/downloads").glob("*.whl")) if publishable(p)]
    _warn_duplicate_distributions(files)
    files += sorted((output / "sdists-repo/builds").rglob("*.tar.gz"))
    files += sorted(output.glob("build-sequence-summary-*.json"))
    for path in files:
        target = destination / path.name
        if target.exists() and sha256(path) != sha256(target):
            raise TaskError(f"Artifact basename collision: {path.name}")
        shutil.copyfile(path, target)
    if not files:
        raise TaskError("No build artifacts were produced")
