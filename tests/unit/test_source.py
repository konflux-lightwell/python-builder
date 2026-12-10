import os
import tarfile

import pytest
from packaging.version import InvalidVersion, Version

from lightwell_python.archives import create_sdist, find_sdist
from lightwell_python.config import BuildConfig, expand
from lightwell_python.runtime import BuildType, Package, Runner, TaskError, read_json, write_json
from lightwell_python.versioning import compute_version, rewrite_metadata, version_counts


@pytest.mark.parametrize(
    "kind,b,n", [(BuildType.BACKPORT, 2, 0), (BuildType.NOVEL, 1, 1), (BuildType.VALIDATED, 0, 0)]
)
def test_version_lineage(git_repo, kind, b, n):
    repo, git = git_repo
    git("commit", "--allow-empty", "-qm", "fix")
    git("tag", "-a", "baseline/1.0", "-m", "baseline")
    git("commit", "--allow-empty", "-qm", "novel")
    version = compute_version(repo, Package("demo", "1.0"), kind, Runner())
    assert (version.b, version.n) == (b, n)
    assert version_counts(Package("demo", "1.0"), version.full, kind) == (b, n)


@pytest.mark.parametrize(
    "kind,b,n,expected",
    [
        (BuildType.BACKPORT, 2, 0, "1.0+upstream.1.rhlw.2"),
        (BuildType.NOVEL, 1, 1, "1.0+upstream.1.rhlw.1.n.1"),
    ],
)
@pytest.mark.parametrize("git_repo", ["1.0+upstream.1"], indirect=True)
def test_version_marker_joins_existing_local_segment(git_repo, kind, b, n, expected):
    repo, git = git_repo
    git("commit", "--allow-empty", "-qm", "fix")
    git("tag", "-a", "baseline/1.0+upstream.1", "-m", "baseline")
    git("commit", "--allow-empty", "-qm", "novel")
    version = compute_version(repo, Package("demo", "1.0+upstream.1"), kind, Runner())
    assert version.full == expected
    assert version_counts(Package("demo", "1.0+upstream.1"), version.full, kind) == (b, n)


@pytest.mark.parametrize(
    "computed",
    [
        "1.0+upstream.1+rhlw.1",
        "1.0+upstream.1.rhlw.garbage",
        "1.0+upstream.1",
    ],
)
def test_local_segment_computed_versions_rejected(computed):
    package = Package("demo", "1.0+upstream.1")
    with pytest.raises(TaskError):
        version_counts(package, computed, BuildType.BACKPORT)


def test_folded_versions_are_valid_pep_440_and_sort_correctly():
    package = Package("demo", "1.0+upstream.1")
    for kind, computed in [
        (BuildType.BACKPORT, "1.0+upstream.1.rhlw.1"),
        (BuildType.NOVEL, "1.0+upstream.1.rhlw.1.n.2"),
    ]:
        assert version_counts(package, computed, kind) == (
            (1, 0) if kind == BuildType.BACKPORT else (1, 2)
        )
        # The joined form is valid PEP 440; the double-plus form is not.
        Version(computed)
        with pytest.raises(InvalidVersion):
            Version("1.0+upstream.1+rhlw.1")
    # Base upstream < remediated build < next upstream patch.
    assert Version("1.0") < Version("1.0+upstream.1.rhlw.1")
    assert Version("1.0+upstream.1.rhlw.1") < Version("1.1")
    # Novel layers still sort on top of the backport build.
    assert Version("1.0+upstream.1.rhlw.1") < Version("1.0+upstream.1.rhlw.1.n.2")


def test_missing_baseline_fails(git_repo):
    repo, _ = git_repo
    with pytest.raises(TaskError):
        compute_version(repo, Package("demo", "1.0"), BuildType.NOVEL, Runner())


def test_unrelated_lineage_rejected(git_repo):
    repo, git = git_repo
    git("checkout", "--orphan", "unrelated")
    git("commit", "-qm", "other root")
    with pytest.raises(TaskError):
        compute_version(repo, Package("demo", "1.0"), BuildType.BACKPORT, Runner())


@pytest.mark.parametrize(
    "kind,computed",
    [
        (BuildType.BACKPORT, "1.0+rhlw.1.n.2"),
        (BuildType.NOVEL, "1.0+rhlw.1garbage"),
        (BuildType.VALIDATED, "1.0+rhlw.0"),
        (BuildType.SCRATCH, "1.0+rhlw.1.n.2"),
    ],
)
def test_invalid_computed_versions(kind, computed):
    with pytest.raises(TaskError):
        version_counts(Package("demo", "1.0"), computed, kind)


def test_scratch_version_skips_lineage(tmp_path):
    # Scratch never queries Git, so a fixed +rhlw.0 version is produced even without
    # the ingestion/baseline lineage tags that Backport and Novel require.
    version = compute_version(tmp_path, Package("demo", "1.0"), BuildType.SCRATCH, Runner())
    assert (version.full, version.b, version.n, version.commit) == ("1.0+rhlw.0", 0, 0, "")
    assert version_counts(Package("demo", "1.0"), version.full, BuildType.SCRATCH) == (0, 0)


def test_rewrite_authoritative_sections(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion = "1.0"\n[tool.unrelated]\nversion = "1.0"\n'
    )
    (tmp_path / "setup.cfg").write_text("[metadata]\nversion = 1.0\n[other]\nversion = 1.0\n")
    (tmp_path / "a.py").write_text('__version__ = "1.0"\ndependency_version = "1.0"\n')
    (tmp_path / "PKG-INFO").write_text("Name: demo\nVersion: 1.0\n\nVersion: 1.0\n")
    changes = rewrite_metadata(tmp_path, Package("demo", "1.0"), "1.0+rhlw.1", [])
    assert len(changes) == 4
    assert '[tool.unrelated]\nversion = "1.0"' in (tmp_path / "pyproject.toml").read_text()
    assert "[other]\nversion = 1.0" in (tmp_path / "setup.cfg").read_text()
    assert 'dependency_version = "1.0"' in (tmp_path / "a.py").read_text()
    assert (tmp_path / "PKG-INFO").read_text().endswith("\n\nVersion: 1.0\n")


def test_default_rewrite_matches_canonical_version_spelling(tmp_path):
    # Stored upstream spelling is non-canonical while the sources normalize it.
    source = tmp_path / "source"
    source.mkdir()
    (source / "PKG-INFO").write_text("Name: demo\nVersion: 1.0+upstream.1\n")
    (source / "VERSION").write_text("1.0+upstream.1\n")
    (source / "a.py").write_text('__version__ = "1.0+upstream.1"\n')
    (source / "pyproject.toml").write_text('[project]\nversion = "1.0+upstream.1"\n')

    changes = rewrite_metadata(
        source, Package("demo", "1.0+Upstream_1"), "1.0+upstream.1.rhlw.2", []
    )

    assert set(changes) == {
        source / "PKG-INFO",
        source / "VERSION",
        source / "a.py",
        source / "pyproject.toml",
    }
    assert "Version: 1.0+upstream.1.rhlw.2" in (source / "PKG-INFO").read_text()
    assert (source / "VERSION").read_text() == "1.0+upstream.1.rhlw.2\n"
    assert '__version__ = "1.0+upstream.1.rhlw.2"' in (source / "a.py").read_text()
    assert 'version = "1.0+upstream.1.rhlw.2"' in (source / "pyproject.toml").read_text()


def test_default_rewrite_skips_rewrite_for_canonically_equal_computed(tmp_path):
    # A computed version equal to upstream under normalization needs no changes.
    source = tmp_path / "source"
    source.mkdir()
    (source / "PKG-INFO").write_text("Name: demo\nVersion: 1.0+Upstream_1\n")

    changes = rewrite_metadata(source, Package("demo", "1.0+upstream.1"), "1.0+Upstream_1", [])

    assert changes == []
    assert "Version: 1.0+Upstream_1" in (source / "PKG-INFO").read_text()


def test_default_rewrite_handles_non_utf8_python_source(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text('[project]\nversion = "1.0"\n')
    fixture = source / "latin1.py"
    fixture.write_bytes(b'# coding: latin_1\n__version__ = "1.0"\nTOTO = ("Caf\xe9", "Caf\xe9")\n')

    changes = rewrite_metadata(source, Package("demo", "1.0"), "1.0+rhlw.1", [])

    assert set(changes) == {source / "pyproject.toml", fixture}
    assert b'__version__ = "1.0+rhlw.1"' in fixture.read_bytes()
    assert b"Caf\xe9" in fixture.read_bytes()
    assert '[project]\nversion = "1.0+rhlw.1"' in (source / "pyproject.toml").read_text()


def test_default_rewrite_uses_scan_suffix_for_python_encoding(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    target = source / "data.txt"
    target.write_bytes(b'__version__ = "1.0"\nTOTO = "Caf\xe9"\n')
    (source / "version.py").symlink_to(target)

    changes = rewrite_metadata(source, Package("demo", "1.0"), "1.0+rhlw.1", [])

    assert changes == [target]
    assert b'__version__ = "1.0+rhlw.1"' in target.read_bytes()
    assert b"Caf\xe9" in target.read_bytes()


@pytest.mark.parametrize("newline", [b"\r", b"\r\n"])
def test_default_rewrite_normalizes_python_newlines(tmp_path, newline):
    source = tmp_path / "source"
    source.mkdir()
    python_source = source / "version.py"
    python_source.write_bytes(b'__version__ = "1.0"' + newline)

    changes = rewrite_metadata(source, Package("demo", "1.0"), "1.0+rhlw.1", [])

    assert changes == [python_source]
    assert python_source.read_bytes() == b'__version__ = "1.0+rhlw.1"\n'


def test_explicit_rewrite_requires_utf8_python_source(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    target = source / "version.py"
    original = b'__version__ = "1.0"\nTOTO = "Caf\xe9"\n'
    target.write_bytes(original)
    rules = [{"path": "version.py", "pattern": "1.0", "replacement": "{COMPUTED_VERSION}"}]

    with pytest.raises(UnicodeDecodeError):
        rewrite_metadata(source, Package("demo", "1.0"), "1.0+rhlw.1", rules)

    assert target.read_bytes() == original


def test_default_rewrite_leaves_non_matching_non_utf8_python_source_unchanged(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text('[project]\nversion = "1.0"\n')
    fixture = source / "latin1.py"
    original = b'# coding: latin_1\nTOTO = "Caf\xe9"\n'
    fixture.write_bytes(original)

    changes = rewrite_metadata(source, Package("demo", "1.0"), "1.0+rhlw.1", [])

    assert changes == [source / "pyproject.toml"]
    assert fixture.read_bytes() == original


def test_explicit_rewrite_is_validated_before_writes(tmp_path):
    target = tmp_path / "version.txt"
    target.write_text("1.0")
    rules = [
        {"path": "version.txt", "pattern": "1.0", "replacement": "{COMPUTED_VERSION}"},
        {"path": "missing.txt", "pattern": "1.0", "replacement": "{COMPUTED_VERSION}"},
    ]
    with pytest.raises(TaskError):
        rewrite_metadata(tmp_path, Package("demo", "1.0"), "1.0+rhlw.1", rules)
    assert target.read_text() == "1.0"
    assert rewrite_metadata(tmp_path, Package("demo", "1.0"), "1.0+rhlw.1", rules[:1]) == [target]


def test_rewrite_symlink_escape(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (tmp_path / "outside.py").write_text('__version__ = "1.0"')
    (source / "link.py").symlink_to(tmp_path / "outside.py")
    with pytest.raises(TaskError, match="escapes"):
        rewrite_metadata(source, Package("demo", "1.0"), "1.0+rhlw.1", [])


def test_archive_reproducible_and_preserves_executable_and_links(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    script = source / "build"
    script.write_text("executable content")
    script.chmod(0o755)
    (source / "PKG-INFO").write_text("Name: Demo\nVersion: 1.0\n")
    (source / "link").symlink_to("build")
    package = Package("demo", "1.0")
    first = create_sdist(source, tmp_path / "one", package, "1.0+rhlw.1")
    os.utime(script, (500, 500))
    second = create_sdist(source, tmp_path / "two", package, "1.0+rhlw.1")
    assert first.read_bytes() == second.read_bytes()
    assert (first.parent / "Demo-1.0+rhlw.1.tar.gz").read_bytes() == first.read_bytes()
    with tarfile.open(first) as archive:
        assert archive.getmember("demo-1.0/build").mode == 0o755
        assert archive.getmember("demo-1.0/link").issym()
        assert all(member.mtime == member.uid == member.gid == 0 for member in archive)


def test_archive_rejects_external_symlink(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "outside").symlink_to("/etc/passwd")
    with pytest.raises(TaskError, match="escapes"):
        create_sdist(source, tmp_path / "out", Package("demo", "1.0"), "1.0")


def test_sdist_lookup_requires_exact_version(tmp_path):
    (tmp_path / "demo-1.00.tar.gz").write_bytes(b"equivalent")
    assert find_sdist(tmp_path, Package("demo", "1.0")).read_bytes() == b"equivalent"
    with pytest.raises(TaskError):
        find_sdist(tmp_path, Package("demo", "1.1"))


def test_sdist_lookup_accepts_zip(tmp_path):
    (tmp_path / "demo-1.0.zip").write_bytes(b"zip bytes")
    found = find_sdist(tmp_path, Package("demo", "1.0"))
    assert found.name == "demo-1.0.zip"
    assert found.read_bytes() == b"zip bytes"


def test_sdist_lookup_prefers_tar_gz_over_zip(tmp_path):
    (tmp_path / "demo-1.0.zip").write_bytes(b"zip bytes")
    (tmp_path / "demo-1.0.tar.gz").write_bytes(b"tar bytes")
    found = find_sdist(tmp_path, Package("demo", "1.0"))
    assert found.name == "demo-1.0.tar.gz"
    assert found.read_bytes() == b"tar bytes"


def test_sdist_lookup_missing_archive_fails(tmp_path):
    with pytest.raises(TaskError):
        find_sdist(tmp_path, Package("demo", "1.0"))


def test_config_resolution_and_literal_environment(tmp_path, package_config):
    package_config["version_configs"] = {
        ">=1.0": {
            "changelog": ["Initial Lightwell validated build"],
            "env": {"VERSION_OVERRIDE": "{COMPUTED_VERSION}", "LITERAL": "$(touch /tmp/nope)"},
            "allowed_artifacts": ["demo", "companion"],
        }
    }
    path = tmp_path / "demo.json"
    write_json(path, package_config)
    config = BuildConfig.load(path, Package("Demo", "1.0"))
    env = config.environment(Package("demo", "1.0"), "1.0+rhlw.1")
    assert env == {"VERSION_OVERRIDE": "1.0+rhlw.1", "LITERAL": "$(touch /tmp/nope)"}
    assert config.allowed == {"demo", "companion"}
    config.render_settings(tmp_path / "settings/demo.yaml", Package("demo", "1.0"), "1.0+rhlw.1")
    assert config.settings == {"changelog": {"1.0": ["Initial Lightwell validated build"]}}
    assert "pkg:pypi/demo@1.0" in (tmp_path / "settings/demo.yaml").read_text()
    with pytest.raises(TaskError, match="one version rule"):
        BuildConfig.load(path, Package("demo", "0.9"))


@pytest.mark.parametrize("value", ["{OTHER}", "{VERSION", "{}", "{VERSION.__class__}"])
def test_invalid_tokens(value):
    with pytest.raises(TaskError):
        expand(value, Package("demo", "1.0"), "1.0+rhlw.1")


def test_duplicate_json_keys(tmp_path):
    path = tmp_path / "config.json"
    path.write_text('{"env": {}, "env": {}}')
    with pytest.raises(TaskError, match="Duplicate"):
        read_json(path)
