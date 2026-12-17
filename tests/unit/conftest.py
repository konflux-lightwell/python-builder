import json
import subprocess
import zipfile
from pathlib import Path

import pytest

from lightwell_python.runtime import Runner, write_json


@pytest.fixture
def package_config():
    return {
        "package": "demo",
        "canonical_name": "demo",
        "upstream_registry": "pypi.org",
        "lightwell_builds_repo": "pypi.org-demo",
        "versions": ["1.0"],
        "version_configs": {">=0": {"changelog": ["Initial Lightwell validated build"]}},
    }


@pytest.fixture
def sdist_input(tmp_path):
    path = tmp_path / "input"
    (path / "downloads").mkdir(parents=True)
    (path / "downloads/demo-1.0.tar.gz").write_bytes(b"acquired")
    (path / "source-origin.json").write_text('{"opaque":true}')
    (path / "evidence.bin").write_bytes(b"opaque evidence\x00")
    return path


@pytest.fixture
def wheel_input(sdist_input, package_config):
    write_json(sdist_input / "build-configs/packages/demo.json", package_config)
    write_json(sdist_input / "backend-env.json", {})
    (sdist_input / ".commit").write_text("abcdef1")
    return sdist_input


def wheel_builder(make_wheel, *, unauthorized=False):
    """Return a fake runner that produces one primary wheel and its build summary.

    Args:
        make_wheel: Fixture that writes a wheel into a directory and returns its path.
        unauthorized: When True, the build summary names a package outside the allowlist.

    Returns:
        A FakeRunner whose Fromager build-sequence call writes the wheel and summary.
    """

    def build(args, kwargs):
        if args[0] == "fromager" and "build-sequence" in args:
            output = kwargs["cwd"]
            make_wheel(output / "wheels-repo/downloads")
            write_json(
                output / "work-dir/build-sequence-summary.json",
                [
                    {
                        "name": "rogue" if unauthorized else "demo",
                        "version": "1.0",
                        "prebuilt": False,
                    }
                ],
            )
            builds = Path(kwargs["env"]["FROMAGER_SDISTS_REPO"]) / "builds"
            builds.mkdir()
            (builds / "demo-1.0.tar.gz").write_bytes(b"built")

    return FakeRunner(build)


@pytest.fixture
def git_repo(request, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for key, value in (
        ("user.email", "test@example.test"),
        ("user.name", "Test"),
        ("commit.gpgsign", "false"),
        ("tag.gpgsign", "false"),
    ):
        subprocess.run(["git", "-C", str(root), "config", key, value], check=True)
    upstream_version = getattr(request, "param", "1.0")
    source = root / "source"
    source.mkdir()
    (source / "PKG-INFO").write_text(f"Name: demo\nVersion: {upstream_version}\n")

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    git("add", ".")
    git("commit", "-qm", "ingest")
    git("tag", f"demo/{upstream_version}")
    return root, git


@pytest.fixture
def make_wheel():
    def make(
        directory: Path,
        version="1.0+rhlw.1",
        *,
        sbom_version=None,
        sbom=None,
        metadata_version=None,
        name="demo",
        redhat=False,
        native=False,
    ):
        directory.mkdir(parents=True, exist_ok=True)
        wheel = (
            directory
            / f"{name}-{version}-py3-none-{'manylinux_2_28_x86_64' if native else 'any'}.whl"
        )
        dist = f"{name}-{version}.dist-info"
        if sbom is None:
            sbom = {
                "packages": [
                    {
                        "SPDXID": "SPDXRef-wheel",
                        "name": name,
                        "versionInfo": sbom_version or version,
                        "externalRefs": [
                            {
                                "referenceType": "purl",
                                "referenceLocator": f"pkg:pypi/{name}@{version}",
                            }
                        ],
                    }
                ],
                "documentDescribes": ["SPDXRef-wheel"],
            }
        with zipfile.ZipFile(wheel, "w") as archive:
            metadata_header = metadata_version or version
            archive.writestr(f"{dist}/METADATA", f"Name: {name}\nVersion: {metadata_header}\n")
            archive.writestr(
                f"{dist}/sboms/{'redhat' if redhat else 'fromager'}.spdx.json", json.dumps(sbom)
            )
            archive.writestr(f"{dist}/sboms/auditwheel.cdx.json", "{}")
            archive.writestr("demo,a.py", "__version__ = '" + version + "'\n")
            archive.writestr(f"{dist}/RECORD", "")
        return wheel

    return make


class FakeRunner(Runner):
    def __init__(self, callback=None):
        super().__init__(environment={})
        self.calls = []
        self.callback = callback

    def run(self, args, **kwargs):
        args = [str(a) for a in args]
        self.calls.append((args, kwargs))
        if self.callback:
            return self.callback(args, kwargs) or ""
        return ""


class FakeRegistry:
    def __init__(self):
        self.calls = []
        self.reference = "localhost:5000/org/repo@sha256:" + "a" * 64

    def push(self, image, directory, annotations, tags=None):
        self.calls.append(("push", image, directory, annotations, tags))
        return self.reference

    def attach_sbom(self, reference, sbom):
        self.calls.append(("sbom", reference, sbom))
        return reference
