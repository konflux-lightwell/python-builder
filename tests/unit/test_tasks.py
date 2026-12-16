import json
import subprocess

import pytest

from lightwell_python.runtime import (
    BuildType,
    Package,
    Runner,
    TaskError,
    read_json,
    sha256,
    write_json,
)
from lightwell_python.tasks import sdist, source, wheels

from .conftest import FakeRegistry, FakeRunner, wheel_builder

BUILDER_IMAGE = "localhost:5000/org/python-builder@sha256:" + "e" * 64


@pytest.fixture
def config_repo(tmp_path, package_config):
    import subprocess

    path = tmp_path / "configs"
    write_json(path / "packages/demo.json", package_config)
    for args in (
        ["init", "-q"],
        ["config", "user.email", "test@example.test"],
        ["config", "user.name", "Test"],
        ["config", "commit.gpgsign", "false"],
        ["add", "."],
        ["commit", "-qm", "config"],
    ):
        subprocess.run(["git", "-C", str(path), *args], check=True)
    return path


@pytest.mark.parametrize(
    "build_type,computed,b",
    [(BuildType.BACKPORT, "1.0+rhlw.1", 1), (BuildType.VALIDATED, "1.0", 0)],
)
def test_source_end_to_end(tmp_path, git_repo, config_repo, caplog, build_type, computed, b):
    caplog.set_level("INFO")
    repo, git = git_repo
    git("commit", "--allow-empty", "-qm", "fix")
    work = tmp_path / "task"
    work.mkdir()
    results = tmp_path / "results"
    source.run(
        workdir=work,
        results=results,
        package=Package("demo", "1.0"),
        build_type=build_type,
        source_dir=repo,
        sdists_output=tmp_path / "sdists-output",
        config_url=str(config_repo),
        config_revision="HEAD",
        runner=Runner(),
    )
    assert (results / "COMPUTED_VERSION").read_text() == computed
    assert (results / "B_VALUE").read_text() == str(b)
    assert (repo / "source/PKG-INFO").read_text().endswith("Version: 1.0\n")
    assert read_json(tmp_path / "sdists-output/backend-env.json") == {}
    assert (tmp_path / "sdists-output/build-configs/.commit").read_text().strip()
    assert (tmp_path / f"sdists-output/downloads/demo-{computed}.tar.gz").is_file()
    assert not (results / "SDISTS_ARTIFACT").exists()
    assert f"Preparing source for demo==1.0; build type: {build_type.value}" in caplog.text
    assert f"Computed version: {computed} (B={b}, N=0)" in caplog.text
    assert "resolved commit:" in caplog.text
    assert "Created sdist: demo-1.0.tar.gz" in caplog.text
    assert "Completed: Finalize sdist handoff and task results" in caplog.text
    assert f"Sdist handoff ready: {tmp_path / 'sdists-output'}" in caplog.text


def test_source_git_checkout_path(tmp_path, git_repo, config_repo, caplog):
    caplog.set_level("INFO")
    repo, git = git_repo
    git("commit", "--allow-empty", "-qm", "fix")
    # Reuse config_repo's demo.json but add canonical_source: git.
    config_path = config_repo / "packages/demo.json"
    cfg = json.loads(config_path.read_text())
    cfg["canonical_source"] = {
        "type": "git",
        "upstream_url": "https://example.test/demo",
        "ref": "1.0",
    }
    config_path.write_text(json.dumps(cfg))
    subprocess.run(
        ["git", "-C", str(config_repo), "commit", "-aqm", "add canonical_source"], check=True
    )

    work = tmp_path / "task"
    work.mkdir()
    results = tmp_path / "results"
    source.run(
        workdir=work,
        results=results,
        package=Package("demo", "1.0"),
        build_type=BuildType.BACKPORT,
        source_dir=repo,
        sdists_output=tmp_path / "sdists-output",
        config_url=str(config_repo),
        config_revision="HEAD",
        runner=Runner(),
    )
    output = tmp_path / "sdists-output"
    assert not (output / "downloads").exists()
    checkout = output / "checkout/demo-1.0+rhlw.1/demo-1.0+rhlw.1"
    assert checkout.is_dir()
    assert (checkout / "PKG-INFO").read_text().endswith("Version: 1.0+rhlw.1\n")
    assert (results / "COMPUTED_VERSION").read_text() == "1.0+rhlw.1"

    # The exported .git must be a real directory (not a symlink) containing the
    # new v<computed> tag, and the scratch workdir/source/.git must be gone --
    # proving the export is a move, not a second copy, of the retagged repo.
    git_dir = output / "checkout/demo-1.0+rhlw.1/.git"
    assert git_dir.is_dir()
    assert not git_dir.is_symlink()
    tags = subprocess.run(
        ["git", "--git-dir", str(git_dir), "tag"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert "v1.0+rhlw.1" in tags
    assert not (work / "source" / ".git").exists()


@pytest.mark.parametrize("empty_dependency", [False, True])
def test_source_snapshots_dependency_changelogs_from_pinned_revision(
    tmp_path, git_repo, config_repo, package_config, caplog, empty_dependency
):
    """The handoff keeps dependency history from the requested config commit."""
    caplog.set_level("INFO")
    dependency = dict(
        package_config,
        package="certifi",
        canonical_name="certifi",
        lightwell_builds_repo="pypi.org-certifi",
        versions=["2026.11.20"],
        version_configs={
            ">=0": {"changelog": [] if empty_dependency else ["Initial Lightwell validated build"]}
        },
    )
    path = config_repo / "packages/certifi.json"
    write_json(path, dependency)
    subprocess.run(["git", "-C", str(config_repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(config_repo), "commit", "-s", "-qm", "test: add dependency history"],
        check=True,
    )
    pinned = subprocess.run(
        ["git", "-C", str(config_repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    dependency["version_configs"][">=0"]["changelog"].append("Later rebuild")
    write_json(path, dependency)
    subprocess.run(
        ["git", "-C", str(config_repo), "commit", "-s", "-aqm", "test: advance dependency history"],
        check=True,
    )
    work = tmp_path / "task"
    work.mkdir()
    source.run(
        workdir=work,
        results=tmp_path / "results",
        package=Package("demo", "1.0"),
        build_type=BuildType.VALIDATED,
        source_dir=git_repo[0],
        sdists_output=tmp_path / "handoff",
        config_url=str(config_repo),
        config_revision=pinned,
        runner=Runner(),
    )
    assert read_json(tmp_path / "handoff/build-configs/changelogs.json") == {
        "certifi": {
            "2026.11.20": [] if empty_dependency else ["Initial Lightwell validated build"]
        },
        "demo": {"1.0": ["Initial Lightwell validated build"]},
    }
    assert (tmp_path / "handoff/build-configs/.commit").read_text().strip() == pinned
    assert not (tmp_path / "handoff/build-configs/packages/certifi.json").exists()
    assert "Collecting configured wheel build histories" in caplog.messages
    assert "Collected build histories: 2 packages, 2 versions" in caplog.messages
    assert "Initial Lightwell validated build" not in caplog.text


def test_source_stages_build_extra_companions(tmp_path, git_repo, config_repo, package_config):
    """A build_extra companion's config is staged; a plain dependency's is not."""
    import subprocess

    companion = dict(
        package_config,
        package="certifi",
        canonical_name="certifi",
        lightwell_builds_repo="pypi.org-certifi",
        versions=["2026.11.20"],
        version_configs={">=0": {"changelog": ["Initial Lightwell validated build"]}},
    )
    write_json(config_repo / "packages/certifi.json", companion)
    write_json(config_repo / "packages/demo.json", dict(package_config, build_extra=["certifi"]))
    subprocess.run(["git", "-C", str(config_repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(config_repo), "commit", "-sqm", "test: build_extra companion"],
        check=True,
    )
    pinned = subprocess.run(
        ["git", "-C", str(config_repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    work = tmp_path / "task"
    work.mkdir()
    source.run(
        workdir=work,
        results=tmp_path / "results",
        package=Package("demo", "1.0"),
        build_type=BuildType.VALIDATED,
        source_dir=git_repo[0],
        sdists_output=tmp_path / "handoff",
        config_url=str(config_repo),
        config_revision=pinned,
        runner=Runner(),
    )
    packages = tmp_path / "handoff/build-configs/packages"
    assert (packages / "demo.json").exists()
    assert (packages / "certifi.json").exists()


def test_config_clone_credentials_not_in_arguments(tmp_path):
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "username").write_text("user")
    (secret / "password").write_text("top-secret")
    runner = FakeRunner()
    source.clone_config(
        runner, "https://example.test/configs", "main", tmp_path / "checkout", secret
    )
    assert "top-secret" not in str([args for args, _ in runner.calls])
    assert (
        runner.calls[0][1]["env"]["GIT_CONFIG_KEY_0"]
        == "http.https://example.test/configs.extraHeader"
    )
    with pytest.raises(TaskError, match="HTTPS"):
        source.clone_config(
            runner, "http://example.test/configs", "main", tmp_path / "checkout", secret
        )


def test_normalize_preserves_evidence_and_binds_digests(tmp_path, sdist_input, caplog):
    caplog.set_level("INFO")
    work = tmp_path / "task"
    work.mkdir()

    def normalize(args, kwargs):
        if args[3] == "build-sdist":
            built = kwargs["cwd"] / "sdists-repo/builds/demo-1.0.tar.gz"
            built.parent.mkdir()
            built.write_bytes(b"normalized")

    registry = FakeRegistry()
    runner = FakeRunner(normalize)
    sdist.run(
        workdir=work,
        results=tmp_path / "results",
        package=Package("Demo", "1.0"),
        sdists_dir=sdist_input,
        image="registry.test/demo:tag",
        git_url="https://git.test/demo",
        revision="abc",
        registry=registry,
        runner=runner,
    )
    artifact = work / "artifact"
    assert (artifact / "evidence.bin").read_bytes() == b"opaque evidence\x00"
    assert (artifact / "downloads/demo-1.0.tar.gz").read_bytes() == b"acquired"
    # Normalization steps must run under fromager network isolation.
    step_calls = [args for args, _ in runner.calls if args[0] == "fromager"]
    assert len(step_calls) == 2
    for args in step_calls:
        assert args[1] == "--network-isolation"
    transformation = read_json(artifact / "sdist-transformation.json")
    assert transformation["input"]["sha256"] == sha256(sdist_input / "downloads/demo-1.0.tar.gz")
    assert transformation["output"]["sha256"] == sha256(artifact / "demo-1.0.tar.gz")
    assert transformation["source_origin"]["sha256"] == sha256(sdist_input / "source-origin.json")
    assert (tmp_path / "results/CHAINS-GIT_COMMIT").read_text() == "abc"
    assert "Completed: Fromager prepare-source" in caplog.text
    assert "Completed: Fromager build-sdist" in caplog.text
    assert "Normalized sdist: demo-1.0.tar.gz; SHA-256:" in caplog.text
    assert "Normalized sdist task results ready:" in caplog.text


def test_normalize_rejects_stale_output(tmp_path, sdist_input):
    (sdist_input / "builds").mkdir()
    (sdist_input / "builds/demo-1.0.tar.gz").write_bytes(b"stale")
    work = tmp_path / "task"
    work.mkdir()
    registry = FakeRegistry()
    with pytest.raises(TaskError, match="exactly one"):
        sdist.run(
            workdir=work,
            results=tmp_path / "results",
            package=Package("demo", "1.0"),
            sdists_dir=sdist_input,
            image="registry.test/demo:tag",
            git_url="url",
            revision="abc",
            registry=registry,
            runner=FakeRunner(),
        )
    assert not any(call[0] == "push" for call in registry.calls)
    assert not (tmp_path / "results").exists()
    assert not (tmp_path / "manifest-output.json").exists()


def test_wheels_complete_task(tmp_path, wheel_input, make_wheel, caplog):
    caplog.set_level("INFO")
    work = tmp_path / "task"
    work.mkdir()
    registry = FakeRegistry()
    runner = wheel_builder(make_wheel)
    wheels.run(
        workdir=work,
        results=tmp_path / "results",
        package=Package("demo", "1.0"),
        computed="1.0+rhlw.1",
        build_type=BuildType.BACKPORT,
        sdists_dir=wheel_input,
        image="localhost:5000/org/repo:latest",
        python_builder_image=BUILDER_IMAGE,
        manifest_output=tmp_path / "manifest-output.json",
        registry=registry,
        runner=runner,
        image_expires="1d",
        wheel_server="https://user:cache-secret@packages.redhat.com/simple",
    )
    assert [call[0] for call in registry.calls] == ["push", "sbom"]
    assert registry.calls[0][5] == ["demo-1.0-rhlw.1", "demo-1.0-rhlw.1-abcdef1"]
    assert (tmp_path / "results/IMAGE_REF").read_text() == registry.reference
    assert (tmp_path / "results/PYTHON_BUILDER_IMAGE_REFERENCE").read_text() == BUILDER_IMAGE
    assert (work / "artifact/demo-1.0+rhlw.1.tar.gz").is_file()
    assert not (tmp_path / "results/MANIFEST_ARTIFACT").exists()
    assert read_json(tmp_path / "manifest-output.json") == read_json(work / "build-manifest.json")
    assert not (wheel_input / "builds").exists()
    assert read_json(work / "build-manifest.json")["produced"] == [
        {"name": "demo", "version": "1.0"}
    ]
    assert all(
        args[0] not in {"bash", "build-wheels", "collect-build-files"} for args, _ in runner.calls
    )
    assert "wheel cache: enabled" in caplog.text
    assert "cache-secret" not in caplog.text
    assert "Processing wheel 1/1: demo-1.0+rhlw.1-py3-none-any.whl" in caplog.text
    assert "Verified 1 primary wheels; manifest: 1 produced, 0 cached packages" in caplog.text
    assert "Completed: Attach primary SPDX SBOM" in caplog.text
    assert "Build manifest ready:" in caplog.text


@pytest.mark.parametrize("wheel_server", ["", "https://packages.redhat.com/simple/"])
def test_validated_wheels_accept_optional_cache(tmp_path, wheel_input, make_wheel, wheel_server):
    work = tmp_path / "task"
    work.mkdir()
    registry = FakeRegistry()

    def build(args, kwargs):
        if args[0] == "fromager" and "build-sequence" in args:
            output = kwargs["cwd"]
            make_wheel(output / "wheels-repo/downloads", version="1.0")
            write_json(
                output / "work-dir/build-sequence-summary.json",
                [
                    {"name": "demo", "version": "1.0", "prebuilt": False},
                    {"name": "dep", "version": "2.0", "prebuilt": True},
                ],
            )

    runner = FakeRunner(build)
    wheels.run(
        workdir=work,
        results=tmp_path / "results",
        package=Package("demo", "1.0"),
        computed="1.0",
        build_type=BuildType.VALIDATED,
        sdists_dir=wheel_input,
        image="registry.test/repo:latest",
        python_builder_image=BUILDER_IMAGE,
        manifest_output=tmp_path / "manifest-output.json",
        registry=registry,
        runner=runner,
        wheel_server=wheel_server,
    )
    for args, _ in runner.calls:
        if args[0] == "fromager" and any(step in args for step in ("bootstrap", "build-sequence")):
            if wheel_server:
                assert args[args.index("--cache-wheel-server-url") + 1] == wheel_server
            else:
                assert "--cache-wheel-server-url" not in args
    assert [call[0] for call in registry.calls] == ["push", "sbom"]
    assert read_json(tmp_path / "manifest-output.json") == {
        "produced": [{"name": "demo", "version": "1.0"}],
        "cached": [{"name": "dep", "version": "2.0"}],
    }


@pytest.mark.parametrize(
    "build_type,expected",
    [
        (BuildType.BACKPORT, "remediated"),
        (BuildType.NOVEL, "novel"),
        (BuildType.SCRATCH, "scratch"),
    ],
)
def test_wheels_distribution_target_annotation(
    tmp_path, wheel_input, make_wheel, build_type, expected
):
    """Backport publishes under remediated; Novel and Scratch get their own targets.

    registry-lightwell-python-remediated-stage's lightwell_allowed_distribution_targets
    policy only allows "remediated" (or "validated") today. Novel and Scratch
    intentionally emit their own targets instead of collapsing into "remediated", so
    they fail closed at Enterprise Contract release validation. Scratch never releases,
    so the policy never gates it, but the dedicated target keeps a scratch-only wheel
    from being mistaken for a shippable artifact.
    """
    work = tmp_path / "task"
    work.mkdir()
    registry = FakeRegistry()
    wheels.run(
        workdir=work,
        results=tmp_path / "results",
        package=Package("demo", "1.0"),
        computed="1.0+rhlw.1",
        build_type=build_type,
        sdists_dir=wheel_input,
        image="localhost:5000/org/repo:latest",
        python_builder_image=BUILDER_IMAGE,
        manifest_output=tmp_path / "manifest-output.json",
        registry=registry,
        runner=wheel_builder(make_wheel),
    )
    (_, _, _, _, annotations, _) = next(call for call in registry.calls if call[0] == "push")
    assert annotations["dev.lightwell.distribution-target"] == expected


@pytest.mark.parametrize(
    "build_type,expected",
    [
        (BuildType.BACKPORT, "remediated"),
        (BuildType.NOVEL, "novel"),
        (BuildType.VALIDATED, "validated"),
        (BuildType.SCRATCH, "scratch"),
    ],
)
def test_build_type_distribution_target(build_type, expected):
    """distribution_target: Backport->remediated, Novel->novel, Scratch->scratch (separate)."""
    assert build_type.distribution_target == expected


def test_wheels_do_not_publish_unauthorized_build(tmp_path, wheel_input, make_wheel):
    work = tmp_path / "task"
    work.mkdir()
    registry = FakeRegistry()
    with pytest.raises(TaskError, match="Unauthorized"):
        wheels.run(
            workdir=work,
            results=tmp_path / "results",
            package=Package("demo", "1.0"),
            computed="1.0+rhlw.1",
            build_type=BuildType.BACKPORT,
            sdists_dir=wheel_input,
            image="registry.test/repo:latest",
            python_builder_image=BUILDER_IMAGE,
            manifest_output=tmp_path / "manifest-output.json",
            registry=registry,
            runner=wheel_builder(make_wheel, unauthorized=True),
        )
    assert not any(call[0] == "push" for call in registry.calls)
    assert not (tmp_path / "results").exists()
    assert not (tmp_path / "manifest-output.json").exists()


def test_source_failure_does_not_expose_handoff(tmp_path, git_repo, caplog):
    caplog.set_level("INFO")
    repo, _ = git_repo
    work = tmp_path / "scratch"
    work.mkdir()

    def fail(args, kwargs):
        raise TaskError("Config clone failed")

    with pytest.raises(TaskError, match="Config clone"):
        source.run(
            workdir=work,
            results=tmp_path / "results",
            package=Package("demo", "1.0"),
            build_type=BuildType.VALIDATED,
            source_dir=repo,
            sdists_output=tmp_path / "handoff",
            config_url="https://git.test/config",
            config_revision="main",
            runner=FakeRunner(fail),
        )
    assert not (tmp_path / "handoff").exists()
    assert not (tmp_path / "results").exists()
    assert "Failed: Clone and validate build configuration" in caplog.text
    assert "Completed: Clone and validate build configuration" not in caplog.text
    assert "Sdist handoff ready:" not in caplog.text


def test_failed_sbom_attachment_does_not_stage_manifest(tmp_path, wheel_input, make_wheel, caplog):
    caplog.set_level("INFO")

    class FailingRegistry(FakeRegistry):
        def attach_sbom(self, reference, sbom):
            raise TaskError("SBOM upload failed")

    work = tmp_path / "scratch"
    work.mkdir()
    with pytest.raises(TaskError, match="SBOM upload"):
        wheels.run(
            workdir=work,
            results=tmp_path / "results",
            package=Package("demo", "1.0"),
            computed="1.0+rhlw.1",
            build_type=BuildType.BACKPORT,
            sdists_dir=wheel_input,
            manifest_output=tmp_path / "manifest.json",
            image="registry.test/demo:latest",
            python_builder_image=BUILDER_IMAGE,
            registry=FailingRegistry(),
            runner=wheel_builder(make_wheel),
        )
    assert not (tmp_path / "manifest.json").exists()
    assert not (tmp_path / "results").exists()
    assert "Completed: Publish wheels OCI artifact" in caplog.text
    assert "Failed: Attach primary SPDX SBOM" in caplog.text
    assert "Completed: Attach primary SPDX SBOM" not in caplog.text
    assert "Build manifest ready:" not in caplog.text


def test_canonical_source_defaults_to_pypi_sdist(tmp_path, package_config):
    from lightwell_python.config import BuildConfig

    path = tmp_path / "demo.json"
    write_json(path, package_config)
    config = BuildConfig.load(path, Package("demo", "1.0"))
    assert config.canonical_source == {"type": "pypi-sdist"}


def test_canonical_source_package_level_default(tmp_path, package_config):
    from lightwell_python.config import BuildConfig

    package_config["canonical_source"] = {
        "type": "git",
        "upstream_url": "https://example.test/demo",
        "ref": "1.0",
    }
    path = tmp_path / "demo.json"
    write_json(path, package_config)
    config = BuildConfig.load(path, Package("demo", "1.0"))
    assert config.canonical_source == {
        "type": "git",
        "upstream_url": "https://example.test/demo",
        "ref": "1.0",
    }


def test_canonical_source_version_override_wins(tmp_path, package_config):
    from lightwell_python.config import BuildConfig

    package_config["canonical_source"] = {"type": "pypi-sdist"}
    package_config["version_configs"] = {
        "1.0": {
            "changelog": ["Initial Lightwell validated build"],
            "canonical_source": {
                "type": "git",
                "upstream_url": "https://example.test/demo",
                "ref": "v1.0",
            },
        }
    }
    path = tmp_path / "demo.json"
    write_json(path, package_config)
    config = BuildConfig.load(path, Package("demo", "1.0"))
    assert config.canonical_source["type"] == "git"
    assert config.canonical_source["ref"] == "v1.0"


def test_canonical_source_version_match_without_override_falls_back_to_package_default(
    tmp_path, package_config
):
    from lightwell_python.config import BuildConfig

    package_config["canonical_source"] = {"type": "pypi-sdist"}
    package_config["version_configs"] = {
        "1.0": {"changelog": ["Initial Lightwell validated build"], "fromager_settings": {}}
    }
    path = tmp_path / "demo.json"
    write_json(path, package_config)
    config = BuildConfig.load(path, Package("demo", "1.0"))
    assert config.canonical_source == {"type": "pypi-sdist"}


def test_render_settings_pins_download_source_destination_filename(tmp_path, package_config):
    """LWLP-5506: force Fromager onto the pre-placed sdist regardless of the

    upstream index's advertised extension (e.g. zip-sdist packages like h11 <= 0.7.0),
    instead of deriving a cache filename from the resolved download URL.
    """
    import yaml

    from lightwell_python.config import BuildConfig

    path = tmp_path / "demo.json"
    write_json(path, package_config)
    config = BuildConfig.load(path, Package("demo", "1.0"))

    settings_path = tmp_path / "demo.yaml"
    config.render_settings(settings_path, Package("demo", "1.0"), "1.0+rhlw.1")

    rendered = yaml.safe_load(settings_path.read_text())
    assert rendered["download_source"] == {
        "destination_filename": "${canonicalized_name}-${version}.tar.gz"
    }


def test_render_settings_respects_existing_download_source_override(tmp_path, package_config):
    """A build config that already overrides download_source (e.g. for a package

    fetched from an alternate source such as a GitHub release) keeps its own
    settings rather than being clobbered by the LWLP-5506 default.
    """
    import yaml

    from lightwell_python.config import BuildConfig

    package_config["version_configs"] = {
        "1.0": {
            "changelog": ["Initial Lightwell validated build"],
            "fromager_settings": {
                "download_source": {
                    "url": "https://example.test/demo-1.0.tar.gz",
                    "destination_filename": "demo-custom.tar.gz",
                }
            },
        }
    }
    path = tmp_path / "demo.json"
    write_json(path, package_config)
    config = BuildConfig.load(path, Package("demo", "1.0"))

    settings_path = tmp_path / "demo.yaml"
    config.render_settings(settings_path, Package("demo", "1.0"), "1.0+rhlw.1")

    rendered = yaml.safe_load(settings_path.read_text())
    assert rendered["download_source"] == {
        "url": "https://example.test/demo-1.0.tar.gz",
        "destination_filename": "demo-custom.tar.gz",
    }


def test_render_settings_rejects_non_mapping_download_source(tmp_path, package_config):
    from lightwell_python.config import BuildConfig

    package_config["version_configs"] = {
        "1.0": {
            "changelog": ["Initial Lightwell validated build"],
            "fromager_settings": {"download_source": "not-a-mapping"},
        }
    }
    path = tmp_path / "demo.json"
    write_json(path, package_config)
    config = BuildConfig.load(path, Package("demo", "1.0"))

    with pytest.raises(TaskError, match="download_source"):
        config.render_settings(tmp_path / "demo.yaml", Package("demo", "1.0"), "1.0+rhlw.1")


def test_build_config_defaults_constraints_to_empty(tmp_path, package_config):
    from lightwell_python.config import BuildConfig

    path = tmp_path / "demo.json"
    write_json(path, package_config)
    config = BuildConfig.load(path, Package("demo", "1.0"))
    assert config.constraints == []


def test_build_config_parses_constraints_from_version_rule(tmp_path, package_config):
    from lightwell_python.config import BuildConfig

    package_config["version_configs"] = {
        "1.0": {
            "changelog": ["Initial Lightwell validated build"],
            "build_constraints": ["setuptools<82"],
        }
    }
    path = tmp_path / "demo.json"
    write_json(path, package_config)
    config = BuildConfig.load(path, Package("demo", "1.0"))
    assert config.constraints == ["setuptools<82"]


def test_render_constraints_returns_none_when_no_constraints(tmp_path, package_config):
    from lightwell_python.config import BuildConfig

    path = tmp_path / "demo.json"
    write_json(path, package_config)
    config = BuildConfig.load(path, Package("demo", "1.0"))

    result = config.render_constraints(tmp_path / "constraints.txt")
    assert result is None
    assert not (tmp_path / "constraints.txt").exists()


def test_render_constraints_writes_pip_style_file_when_present(tmp_path, package_config):
    from lightwell_python.config import BuildConfig

    package_config["version_configs"] = {
        "1.0": {
            "changelog": ["Initial Lightwell validated build"],
            "build_constraints": ["setuptools<82", "wheel<1"],
        }
    }
    path = tmp_path / "demo.json"
    write_json(path, package_config)
    config = BuildConfig.load(path, Package("demo", "1.0"))

    result = config.render_constraints(tmp_path / "constraints.txt")
    assert result == tmp_path / "constraints.txt"
    assert result.read_text(encoding="utf-8") == "setuptools<82\nwheel<1\n"


def test_render_constraints_merges_companion_pins(tmp_path, package_config):
    from lightwell_python.config import BuildConfig

    path = tmp_path / "demo.json"
    write_json(path, package_config)
    config = BuildConfig.load(path, Package("demo", "1.0"))
    result = config.render_constraints(
        tmp_path / "constraints.txt", ["pydantic<3", "setuptools<82"]
    )
    assert result.read_text(encoding="utf-8") == "pydantic<3\nsetuptools<82\n"


def test_render_constraints_drops_duplicate_lines(tmp_path, package_config):
    from lightwell_python.config import BuildConfig

    path = tmp_path / "demo.json"
    write_json(path, package_config)
    config = BuildConfig.load(path, Package("demo", "1.0"))
    result = config.render_constraints(
        tmp_path / "constraints.txt", ["setuptools<82", "setuptools<82", "wheel<1"]
    )
    assert result.read_text(encoding="utf-8") == "setuptools<82\nwheel<1\n"


def test_companion_constraints_pin_newest_configured_version(tmp_path, package_config):
    from lightwell_python.config import BuildConfig

    package_config["build_extra"] = ["anthropic"]
    write_json(tmp_path / "demo.json", package_config)
    write_json(
        tmp_path / "anthropic.json",
        {
            "package": "anthropic",
            "canonical_name": "anthropic",
            "upstream_registry": "pypi.org",
            "lightwell_builds_repo": "pypi.org-anthropic",
            "versions": ["2.8.0", "2.9.0"],
            "version_configs": {
                "<2.9": {
                    "changelog": ["Initial Lightwell validated build"],
                    "build_constraints": ["pydantic<3"],
                },
                ">=2.9": {
                    "changelog": ["Initial Lightwell validated build"],
                    "build_constraints": ["pydantic>=3"],
                },
            },
        },
    )
    config = BuildConfig.load(tmp_path / "demo.json", Package("demo", "1.0"))
    # The bare name resolves to the newest configured version (2.9.0), which
    # selects the ">=2.9" rule's own build_constraints.
    assert config.companion_constraints(tmp_path) == ["anthropic==2.9.0", "pydantic>=3"]


def test_companion_constraints_missing_config_fails(tmp_path, package_config):
    from lightwell_python.config import BuildConfig

    package_config["build_extra"] = ["anthropic"]
    write_json(tmp_path / "demo.json", package_config)
    config = BuildConfig.load(tmp_path / "demo.json", Package("demo", "1.0"))
    with pytest.raises(TaskError, match="no build-config"):
        config.companion_constraints(tmp_path)


def test_build_extra_bootstrap_bundles_the_companion(
    tmp_path, wheel_input, make_wheel, package_config
):
    package_config["build_extra"] = ["anthropic"]
    write_json(wheel_input / "build-configs/packages/demo.json", package_config)
    write_json(
        wheel_input / "build-configs/packages/anthropic.json",
        {
            "package": "anthropic",
            "canonical_name": "anthropic",
            "upstream_registry": "pypi.org",
            "lightwell_builds_repo": "pypi.org-anthropic",
            "versions": ["2.8.0"],
            "version_configs": {
                ">=0": {
                    "changelog": ["Initial Lightwell validated build"],
                    "build_constraints": ["pydantic<3"],
                }
            },
        },
    )
    work = tmp_path / "task"
    work.mkdir()

    def build(args, kwargs):
        if args[0] == "fromager" and "build-sequence" in args:
            output = kwargs["cwd"]
            make_wheel(output / "wheels-repo/downloads", version="1.0")
            write_json(
                output / "work-dir/build-sequence-summary.json",
                [{"name": "demo", "version": "1.0", "prebuilt": False}],
            )

    runner = FakeRunner(build)
    wheels.run(
        workdir=work,
        results=tmp_path / "results",
        package=Package("demo", "1.0"),
        computed="1.0",
        build_type=BuildType.VALIDATED,
        sdists_dir=wheel_input,
        image="registry.test/repo:latest",
        python_builder_image=BUILDER_IMAGE,
        manifest_output=tmp_path / "manifest-output.json",
        registry=FakeRegistry(),
        runner=runner,
    )
    bootstrap = next(
        args for args, _ in runner.calls if args[0] == "fromager" and "bootstrap" in args
    )
    assert "demo==1.0" in bootstrap
    assert "anthropic" in bootstrap
    constraints = (work / "fromager-constraints.txt").read_text(encoding="utf-8")
    assert "anthropic==2.8.0" in constraints
    assert "pydantic<3" in constraints
    assert read_json(work / "artifact/build-extra.json") == {
        "package": "demo",
        "requirements": ["anthropic"],
    }


def test_build_extra_rejects_git_checkout_builds(tmp_path, wheel_input, package_config):
    package_config["build_extra"] = ["anthropic"]
    package_config["canonical_source"] = {
        "type": "git",
        "upstream_url": "https://github.com/example/demo",
        "ref": "v1.0",
    }
    write_json(wheel_input / "build-configs/packages/demo.json", package_config)
    work = tmp_path / "task"
    work.mkdir()
    with pytest.raises(TaskError, match="git checkout"):
        wheels.run(
            workdir=work,
            results=tmp_path / "results",
            package=Package("demo", "1.0"),
            computed="1.0",
            build_type=BuildType.VALIDATED,
            sdists_dir=wheel_input,
            image="registry.test/repo:latest",
            python_builder_image=BUILDER_IMAGE,
            manifest_output=tmp_path / "manifest-output.json",
            registry=FakeRegistry(),
            runner=FakeRunner(),
        )
