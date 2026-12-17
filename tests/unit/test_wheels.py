import base64
import csv
import hashlib
import io
import json
import netrc
import zipfile
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from lightwell_python.build import (
    _extract_shared_libraries,
    backend_environment,
    collect_artifacts,
    repair_wheels,
    run_fromager,
    run_fromager_checkout,
)
from lightwell_python.manifest import build_manifest
from lightwell_python.runtime import BuildType, Package, TaskError, read_json, write_json
from lightwell_python.tasks import wheels
from lightwell_python.wheel_metadata import (
    already_patched,
    annotate_ai_attribution,
    extract_sbom,
    normalize_wheel_record,
    patch_sbom,
    patch_wheel,
    system_libraries,
    verify_primary_wheels,
)

from .conftest import FakeRegistry, FakeRunner, wheel_builder

FIXED_NOW = datetime(2026, 10, 27, 8, 5, 9, tzinfo=UTC)


def test_wheel_record_matches_every_member(tmp_path, make_wheel):
    wheel = make_wheel(tmp_path)
    patch_wheel(wheel, {"libc.so.6": ["GLIBC_2.17"]})
    verify_primary_wheels(tmp_path, Package("demo", "1.0"), "1.0+rhlw.1")
    with zipfile.ZipFile(wheel) as archive:
        assert not any(n.endswith(".cdx.json") for n in archive.namelist())
        assert not any(n.endswith("fromager.spdx.json") for n in archive.namelist())
        record = next(n for n in archive.namelist() if n.endswith("/RECORD"))
        rows = list(csv.reader(io.StringIO(archive.read(record).decode())))
        assert {row[0] for row in rows} == set(archive.namelist())
        for name, digest, size in rows:
            if name == record:
                assert digest == size == ""
            else:
                data = archive.read(name)
                assert (
                    digest
                    == "sha256="
                    + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
                )
                assert int(size) == len(data)
        sbom = json.loads(
            archive.read(next(n for n in archive.namelist() if n.endswith("redhat.spdx.json")))
        )
        assert any(p["name"] == "libc.so.6" for p in sbom["packages"])
        assert "file_name=" in sbom["packages"][0]["externalRefs"][0]["referenceLocator"]


@pytest.mark.parametrize("passes", [1, 2])
def test_patch_wheel_excludes_directories_from_record(tmp_path, make_wheel, passes):
    wheel = make_wheel(tmp_path)
    with zipfile.ZipFile(wheel, "a") as archive:
        archive.writestr("demo/", "")
        archive.writestr("demo/module.py", "answer = 42")
    for _ in range(passes):
        patch_wheel(wheel)
    with zipfile.ZipFile(wheel) as archive:
        record = next(n for n in archive.namelist() if n.endswith("/RECORD"))
        rows = list(csv.reader(io.StringIO(archive.read(record).decode())))
        assert "demo/" not in {row[0] for row in rows}
        assert archive.read("demo/module.py") == b"answer = 42"


def test_normalize_clean_wheel_preserves_archive_bytes(tmp_path, make_wheel):
    wheel = make_wheel(tmp_path)
    patch_wheel(wheel)
    before = wheel.read_bytes()
    normalize_wheel_record(wheel)
    assert wheel.read_bytes() == before


@pytest.mark.parametrize(
    "record,error_type",
    [(b"\xff", UnicodeDecodeError), (b'"unterminated', csv.Error)],
)
def test_normalize_malformed_record_identifies_wheel(tmp_path, record, error_type):
    wheel = tmp_path / "broken-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("broken-1.0.dist-info/RECORD", record)
    before = wheel.read_bytes()

    with pytest.raises(TaskError) as error:
        normalize_wheel_record(wheel)

    assert wheel.name in str(error.value)
    assert "RECORD" in str(error.value)
    assert isinstance(error.value.__cause__, error_type)
    assert wheel.read_bytes() == before


def test_normalize_duplicate_members_with_directory_rows_preserves_wheel(tmp_path):
    wheel = tmp_path / "demo-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("demo/", "")
        archive.writestr("demo/module.py", "original")
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr("demo/module.py", "duplicate")
        archive.writestr("demo-1.0.dist-info/RECORD", "demo/,,\n")
    before = wheel.read_bytes()

    with pytest.raises(TaskError, match="duplicate members"):
        normalize_wheel_record(wheel)

    assert wheel.read_bytes() == before


@pytest.mark.parametrize("platform", ["linux_x86_64", "manylinux_2_28_x86_64"])
def test_repair_rejects_selected_wheel_without_record(tmp_path, platform):
    wheel = tmp_path / f"demo-1.0-cp312-cp312-{platform}.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("demo-1.0.dist-info/METADATA", "Name: demo\nVersion: 1.0\n")
    before = wheel.read_bytes()

    with pytest.raises(TaskError, match="missing its top-level RECORD") as error:
        repair_wheels(FakeRunner(), tmp_path, {})

    assert wheel.name in str(error.value)
    assert wheel.read_bytes() == before


@pytest.mark.parametrize("signature", [".jws", ".p7s"])
def test_normalize_signed_legacy_record_leaves_wheel_unchanged(tmp_path, signature):
    wheel = tmp_path / "demo-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("demo/", "")
        archive.writestr("demo-1.0.dist-info/RECORD", "demo/,,\n")
        archive.writestr(f"demo-1.0.dist-info/RECORD{signature}", "signature")
    before = wheel.read_bytes()
    with pytest.raises(TaskError, match="signed wheel"):
        normalize_wheel_record(wheel)
    assert wheel.read_bytes() == before


@pytest.mark.parametrize("platform", ["win_amd64", "macosx_11_0_arm64"])
@pytest.mark.parametrize("broken_record", ["missing", "signed_directories"])
def test_repair_leaves_non_publishable_wheels_untouched(tmp_path, platform, broken_record):
    wheel = tmp_path / f"unused-1.0-cp312-cp312-{platform}.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("unused-1.0.dist-info/METADATA", "Name: unused\nVersion: 1.0\n")
        if broken_record == "signed_directories":
            archive.writestr("unused/", "")
            archive.writestr("unused-1.0.dist-info/RECORD", "unused/,,\n")
            archive.writestr("unused-1.0.dist-info/RECORD.jws", "signature")
    before = wheel.read_bytes()

    repair_wheels(FakeRunner(), tmp_path, {})

    assert wheel.read_bytes() == before


@pytest.mark.parametrize("native", [False, True])
def test_repair_normalizes_cached_directory_records_before_auditwheel(tmp_path, make_wheel, native):
    wheel = make_wheel(tmp_path, native=True)
    if native:
        target = wheel.with_name(wheel.name.replace("manylinux_2_28_x86_64", "linux_x86_64"))
        wheel.rename(target)
        wheel = target
    # Reproduce a cached wheel whose RECORD was generated by the old builder.
    with zipfile.ZipFile(wheel, "a") as archive:
        archive.writestr("demo/", "")
        record = next(n for n in archive.namelist() if n.endswith("/RECORD"))
    with zipfile.ZipFile(wheel) as source:
        contents = {n: source.read(n) for n in source.namelist()}
    contents[record] = b"demo/,,\n" + record.encode() + b",,\n"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, data in contents.items():
            archive.writestr(name, data)

    def inspect(args, kwargs):
        with zipfile.ZipFile(args[2]) as archive:
            rows = list(csv.reader(io.StringIO(archive.read(record).decode())))
            # Model auditwheel's RECORD iteration: every entry must be a file.
            assert all(not row[0].endswith("/") for row in rows)
            assert archive.read("demo,a.py") == contents["demo,a.py"]
            assert archive.read(record.replace("RECORD", "sboms/fromager.spdx.json"))
        if args[1] == "repair":
            make_wheel(tmp_path, native=True)
        return "system-provided shared libraries: libc.so.6 with versions {'GLIBC_2.17'}"

    repair_wheels(FakeRunner(inspect), tmp_path, {})
    repaired = next(p for p in tmp_path.glob("*.whl") if "manylinux" in p.name)
    with zipfile.ZipFile(repaired) as archive:
        sbom = json.loads(archive.read(record.replace("RECORD", "sboms/redhat.spdx.json")))
        assert any(p["name"] == "libc.so.6" for p in sbom["packages"])


@pytest.mark.parametrize("version", ["1.0", "1.0+rhlw.1"])
def test_vendored_metadata_is_preserved_and_hashed(tmp_path, make_wheel, version):
    wheel = make_wheel(tmp_path, version=version)
    nested = "demo/_vendor/dependency-2.0.dist-info"
    vendored = {
        f"{nested}/RECORD": b"original vendored record\n",
        f"{nested}/RECORD.jws": b"vendored signature",
        f"{nested}/METADATA": b"Name: dependency\nVersion: 2.0\n",
        f"{nested}/sboms/fromager.spdx.json": b'{"packages": []}',
        f"{nested}/sboms/redhat.spdx.json": b'{"packages": []}',
        f"{nested}/sboms/auditwheel.cdx.json": b"{}",
    }
    with zipfile.ZipFile(wheel, "a") as archive:
        for name, data in vendored.items():
            archive.writestr(name, data)

    patch_wheel(wheel)
    assert verify_primary_wheels(tmp_path, Package("demo", "1.0"), version) == [wheel]
    sbom_path = tmp_path / "primary.spdx.json"
    extract_sbom(wheel, sbom_path)
    assert json.loads(sbom_path.read_bytes())["packages"][0]["versionInfo"] == version

    with zipfile.ZipFile(wheel) as archive:
        record_name = f"demo-{version}.dist-info/RECORD"
        rows = list(csv.reader(io.StringIO(archive.read(record_name).decode())))
        assert {row[0] for row in rows} == set(archive.namelist())
        for name, data in vendored.items():
            assert archive.read(name) == data
        for name, digest, size in rows:
            if name == record_name:
                assert digest == size == ""
            else:
                data = archive.read(name)
                expected = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
                assert digest == f"sha256={expected.decode()}"
                assert int(size) == len(data)


def test_verify_primary_wheels_accepts_canonicalized_local_segment_spelling(tmp_path, make_wheel):
    # A non-canonically spelled local segment stays valid but is not the string
    # a build backend emits: setuptools canonicalizes METADATA versions, so the
    # header and SBOM carry the canonical spelling while the computed version
    # keeps the operator-supplied spelling. Verification must compare under PEP
    # 440 normalization, like the filename check.
    computed = "1.0+Upstream_1.rhlw.2"
    canonical = "1.0+upstream.1.rhlw.2"
    wheel = make_wheel(
        tmp_path, version=computed, sbom_version=canonical, metadata_version=canonical, redhat=True
    )
    assert verify_primary_wheels(tmp_path, Package("demo", "1.0+Upstream_1"), computed) == [wheel]


@pytest.mark.parametrize(
    "metadata_version,sbom_version",
    [("1.0+upstream.1.rhlw.9", "1.0+upstream.1.rhlw.2"), ("not-a-version", "1.0+rhlw.2")],
)
def test_verify_primary_wheels_rejects_wrong_or_invalid_versions(
    tmp_path, make_wheel, metadata_version, sbom_version
):
    make_wheel(
        tmp_path, version="1.0+rhlw.2", sbom_version=sbom_version, metadata_version=metadata_version
    )
    with pytest.raises(TaskError):
        verify_primary_wheels(tmp_path, Package("demo", "1.0"), "1.0+rhlw.2")


@pytest.mark.parametrize("extra", [False, True])
def test_missing_or_ambiguous_root_metadata_fails_without_modifying_wheel(tmp_path, extra):
    wheel = tmp_path / "demo-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("demo-1.0.dist-info/METADATA", "Name: demo\nVersion: 1.0\n")
        archive.writestr("demo/_vendor/dep-2.0.dist-info/RECORD", "")
        if extra:
            archive.writestr("demo-1.0.dist-info/RECORD", "")
            archive.writestr("other-2.0.dist-info/METADATA", "Name: other\n")
    before = wheel.read_bytes()
    message = "one top-level .dist-info" if extra else "missing its top-level RECORD"
    with pytest.raises(TaskError, match=message) as error:
        patch_wheel(wheel)
    assert wheel.name in str(error.value)
    assert wheel.read_bytes() == before


@pytest.mark.parametrize(
    "version,sbom_version,match", [("1.0", None, "filename"), ("1.0+rhlw.1", "1.0", "SBOM")]
)
def test_primary_identity_checks(tmp_path, make_wheel, version, sbom_version, match):
    wheel = make_wheel(tmp_path, version=version, sbom_version=sbom_version, redhat=True)
    with pytest.raises(TaskError, match=match) as error:
        verify_primary_wheels(tmp_path, Package("demo", "1.0"), "1.0+rhlw.1")
    message = str(error.value)
    assert "expected '1.0+rhlw.1'" in message
    assert "found '1.0'" in message
    assert wheel.name in message


@pytest.mark.parametrize(
    "metadata,comparison",
    [
        ("Name: other\nVersion: 1.0+rhlw.1\n", "expected name 'demo', found 'other'"),
        ("Name: demo\nVersion: 1.0\n", "expected version '1.0+rhlw.1', found '1.0'"),
        ("Name: demo\n", "expected version '1.0+rhlw.1', found None"),
    ],
)
def test_primary_metadata_mismatch_reports_comparison(tmp_path, make_wheel, metadata, comparison):
    wheel = make_wheel(tmp_path, redhat=True)
    with zipfile.ZipFile(wheel) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    members["demo-1.0+rhlw.1.dist-info/METADATA"] = metadata.encode()
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    with pytest.raises(TaskError, match="METADATA") as error:
        verify_primary_wheels(tmp_path, Package("demo", "1.0"), "1.0+rhlw.1")
    assert comparison in str(error.value)
    assert wheel.name in str(error.value)


@pytest.fixture
def generated_sbom():
    return {
        "SPDXID": "SPDXRef-DOCUMENT",
        "packages": [
            {
                "SPDXID": "SPDXRef-upstream-demo-1.0-1234abcd",
                "name": "demo",
                "versionInfo": "1.0",
                "externalRefs": [
                    {"referenceType": "purl", "referenceLocator": "pkg:pypi/demo@1.0"}
                ],
            },
            {
                "SPDXID": "SPDXRef-wheel-demo-1.0-rhlw.1-1234abcd",
                "name": "demo",
                "versionInfo": "1.0+rhlw.1",
                "externalRefs": [
                    {"referenceType": "purl", "referenceLocator": "pkg:pypi/demo@1.0%2Brhlw.1"}
                ],
            },
        ],
        "relationships": [
            {
                "spdxElementId": "SPDXRef-DOCUMENT",
                "relationshipType": "DESCRIBES",
                "relatedSpdxElement": "SPDXRef-wheel-demo-1.0-rhlw.1-1234abcd",
            },
            {
                "spdxElementId": "SPDXRef-wheel-demo-1.0-rhlw.1-1234abcd",
                "relationshipType": "GENERATED_FROM",
                "relatedSpdxElement": "SPDXRef-upstream-demo-1.0-1234abcd",
            },
        ],
    }


@pytest.mark.parametrize("document_id", ["SPDXRef-DOCUMENT", "SPDXRef-custom-document"])
@pytest.mark.parametrize("description", ["relationship", "documentDescribes", "both"])
def test_primary_wheel_accepts_generated_spdx_ids(
    tmp_path, make_wheel, generated_sbom, description, document_id
):
    generated_sbom["SPDXID"] = document_id
    generated_sbom["relationships"][0]["spdxElementId"] = document_id
    if description != "relationship":
        generated_sbom["documentDescribes"] = [generated_sbom["packages"][1]["SPDXID"]]
    if description == "documentDescribes":
        generated_sbom["relationships"] = generated_sbom["relationships"][1:]
    wheel = make_wheel(tmp_path, sbom=generated_sbom)
    patch_wheel(wheel, {"libc.so.6": ["GLIBC_2.17"]})
    assert verify_primary_wheels(tmp_path, Package("demo", "1.0"), "1.0+rhlw.1") == [wheel]
    target = tmp_path / "primary.spdx.json"
    extract_sbom(wheel, target)
    sbom = json.loads(target.read_bytes())
    assert sbom["packages"][0]["externalRefs"][0]["referenceLocator"] == "pkg:pypi/demo@1.0"
    assert "file_name=" in sbom["packages"][1]["externalRefs"][0]["referenceLocator"]
    assert {
        "spdxElementId": "SPDXRef-wheel-demo-1.0-rhlw.1-1234abcd",
        "relationshipType": "DEPENDS_ON",
        "relatedSpdxElement": "SPDXRef-SystemLib-libc.so.6",
    } in sbom["relationships"]


@pytest.mark.parametrize(
    "invalid",
    ["missing", "ambiguous", "dangling", "duplicate", "version", "name", "invalid-id", "empty-id"],
)
def test_primary_wheel_rejects_invalid_described_package(
    tmp_path, make_wheel, generated_sbom, invalid
):
    primary = generated_sbom["packages"][1]
    if invalid == "missing":
        generated_sbom["relationships"] = []
        generated_sbom["packages"].reverse()
    elif invalid == "ambiguous":
        generated_sbom["documentDescribes"] = [generated_sbom["packages"][0]["SPDXID"]]
    elif invalid == "dangling":
        generated_sbom["relationships"][0]["relatedSpdxElement"] = "SPDXRef-missing"
    elif invalid in {"invalid-id", "empty-id"}:
        generated_sbom["relationships"][0]["relatedSpdxElement"] = (
            None if invalid == "invalid-id" else ""
        )
    elif invalid == "duplicate":
        generated_sbom["packages"].append(dict(primary))
    elif invalid == "version":
        primary["versionInfo"] = "1.0"
    else:
        primary["name"] = "another-package"
    make_wheel(tmp_path, sbom=generated_sbom, redhat=True)
    with pytest.raises(TaskError, match="SBOM") as error:
        verify_primary_wheels(tmp_path, Package("demo", "1.0"), "1.0+rhlw.1")
    if invalid == "name":
        assert "expected 'demo'" in str(error.value)
        assert "found 'another-package'" in str(error.value)


def test_no_primary_wheel(tmp_path):
    with pytest.raises(TaskError, match="No primary"):
        verify_primary_wheels(tmp_path, Package("demo", "1.0"), "1.0")


def test_duplicate_and_signed_wheels_rejected(tmp_path, make_wheel):
    wheel = make_wheel(tmp_path)
    with zipfile.ZipFile(wheel, "a") as archive:
        archive.writestr("demo-1.0+rhlw.1.dist-info/RECORD.jws", "signed")
    before = wheel.read_bytes()
    with pytest.raises(TaskError, match="signed"):
        patch_wheel(wheel)
    assert wheel.read_bytes() == before


def test_sbom_is_idempotent_and_leaves_upstream_purl():
    sbom = {
        "packages": [
            {"SPDXID": "SPDXRef-wheel", "name": "demo"},
            {
                "SPDXID": "SPDXRef-upstream",
                "externalRefs": [{"referenceType": "purl", "referenceLocator": "pkg:pypi/demo@1"}],
            },
        ]
    }
    libs = {"lib++.so.6": ["ABI_1"], "lib__.so.6": ["ABI_2"]}
    first = patch_sbom(sbom, "demo.whl", libs)
    second = patch_sbom(json.loads(json.dumps(first)), "demo.whl", libs)
    assert first == second
    ids = [p["SPDXID"] for p in first["packages"]]
    assert len(ids) == len(set(ids))
    assert first["packages"][1]["externalRefs"][0]["referenceLocator"] == "pkg:pypi/demo@1"


def test_system_library_parsing():
    assert system_libraries("nothing") == {}
    assert system_libraries(
        "system-provided shared libraries: libc.so.6 "
        "with versions {'GLIBC_2.2',\n'GLIBC_2.17'} This constrains"
    ) == {"libc.so.6": ["GLIBC_2.17", "GLIBC_2.2"]}


def test_native_repair_runs_with_temporary_libraries(tmp_path, make_wheel):
    wheel = make_wheel(tmp_path)
    native = wheel.with_name(wheel.name.replace("none-any", "none-linux_x86_64"))
    wheel.rename(native)
    with zipfile.ZipFile(native, "a") as archive:
        archive.writestr("package/libdemo.so", b"native lib")

    def repair(args, kwargs):
        if args[1] == "repair":
            from pathlib import Path

            libraries = Path(kwargs["env"]["LD_LIBRARY_PATH"].split(":")[0])
            assert (libraries / "libdemo.so").read_bytes() == b"native lib"
            make_wheel(tmp_path, native=True)
        elif args[1] == "show":
            return "system-provided shared libraries: libc.so.6 with versions {'GLIBC_2.17'}"

    runner = FakeRunner(repair)
    repair_wheels(runner, tmp_path, {})
    assert [a[1] for a, _ in runner.calls] == ["repair", "show"]
    assert native.exists()


def _native_wheel(directory, name, members):
    wheel = directory / f"{name}-1.0-py3-none-linux_x86_64.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for member, data in members.items():
            archive.writestr(member, data)
        archive.writestr(f"{name}-1.0.dist-info/RECORD", "")
    return wheel


def test_conflicting_extension_modules_do_not_abort_repair(tmp_path, make_wheel, caplog):
    _native_wheel(
        tmp_path, "multidicta", {"multidict/_ext.so": b"v6", "multidict/libshared.so": b"same"}
    )
    _native_wheel(
        tmp_path, "multidictb", {"multidict/_ext.so": b"v7", "multidict/libshared.so": b"same"}
    )

    def repair(args, kwargs):
        if args[1] == "repair":
            from pathlib import Path

            libraries = Path(kwargs["env"]["LD_LIBRARY_PATH"].split(":")[0])
            assert not (libraries / "_ext.so").exists()
            assert (libraries / "libshared.so").read_bytes() == b"same"
            make_wheel(tmp_path, native=True)
        elif args[1] == "show":
            return "system-provided shared libraries: libc.so.6 with versions {'GLIBC_2.17'}"

    runner = FakeRunner(repair)
    with caplog.at_level("WARNING"):
        repair_wheels(runner, tmp_path, {})
    assert [a[1] for a, _ in runner.calls] == ["repair", "show"]
    assert "_ext.so" in caplog.text
    assert "multidicta-1.0" in caplog.text and "multidictb-1.0" in caplog.text


def test_ambiguous_library_stays_omitted_for_later_identical_copies(tmp_path):
    first = _native_wheel(tmp_path, "a", {"p/libx.so": b"one"})
    second = _native_wheel(tmp_path, "b", {"p/libx.so": b"two"})
    third = _native_wheel(tmp_path, "c", {"p/libx.so": b"one", "p/liby.so": b"y"})
    destination = tmp_path / "libs"
    destination.mkdir()
    owners: dict[str, str] = {}
    ambiguous: set[str] = set()
    for wheel in (first, second, third):
        _extract_shared_libraries(wheel, destination, owners, ambiguous)
    assert ambiguous == {"libx.so"}
    assert sorted(path.name for path in destination.iterdir()) == ["liby.so"]


def test_manifest_produced_wins_independent_of_order(tmp_path):
    write_json(
        tmp_path / "build-sequence-summary-a.json",
        [
            {"name": "Demo", "version": "1.0", "prebuilt": True},
            {"name": "dep", "version": "2", "skipped": True},
        ],
    )
    write_json(tmp_path / "build-sequence-summary-b.json", [{"name": "demo", "version": "1.0"}])
    manifest = build_manifest(tmp_path, BuildType.BACKPORT, frozenset({"demo"}))
    assert manifest == {
        "produced": [{"name": "demo", "version": "1.0"}],
        "cached": [{"name": "dep", "version": "2"}],
    }


@pytest.mark.parametrize(
    "entries",
    [
        [],
        {},
        ["bad"],
        [{"version": "1.0"}],
        [{"name": "demo", "version": "1.0", "prebuilt": "false"}],
    ],
)
def test_manifest_malformed_fails_closed(tmp_path, entries):
    write_json(tmp_path / "build-sequence-summary-demo.json", entries)
    with pytest.raises(TaskError):
        build_manifest(tmp_path, BuildType.BACKPORT, frozenset({"demo"}))


def test_validated_accepts_dependency_closure(tmp_path):
    write_json(
        tmp_path / "build-sequence-summary-demo.json",
        [{"name": "dep", "version": "2.0"}, {"name": "demo", "version": "1.0", "skipped": True}],
    )
    assert build_manifest(tmp_path, BuildType.VALIDATED, frozenset())["produced"] == [
        {"name": "dep", "version": "2.0"}
    ]


def test_netrc_is_private_handles_quotes_and_is_removed(tmp_path):
    (tmp_path / "username").write_text("user name")
    (tmp_path / "password").write_text('quoted "password"')
    from pathlib import Path

    with backend_environment({}, tmp_path) as env:
        path = Path(env["NETRC"])
        assert path.stat().st_mode & 0o777 == 0o600
        assert netrc.netrc(path).authenticators("packages.redhat.com") == (
            "user name",
            "",
            'quoted "password"',
        )
    assert not path.exists()
    with backend_environment({}, None) as env:
        assert "NETRC" not in env


def test_collect_rejects_stale_destination(tmp_path):
    with pytest.raises(FileExistsError):
        collect_artifacts(tmp_path, tmp_path)


def _plain_wheel(directory, name, version):
    wheel = directory / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(f"{name}-{version}.dist-info/RECORD", "")
    return wheel


def test_collect_warns_on_multiple_versions_of_one_distribution(tmp_path, caplog):
    downloads = tmp_path / "output/wheels-repo/downloads"
    downloads.mkdir(parents=True)
    _plain_wheel(downloads, "multidict", "6.9.1")
    _plain_wheel(downloads, "multidict", "7.2.1")
    _plain_wheel(downloads, "other", "1.0")
    with caplog.at_level("WARNING"):
        collect_artifacts(tmp_path / "output", tmp_path / "staged")
    assert "Multiple versions of multidict" in caplog.text
    assert "6.9.1, 7.2.1" in caplog.text
    assert "other" not in caplog.text
    assert len(list((tmp_path / "staged").glob("*.whl"))) == 3


def test_collect_does_not_warn_for_single_versions(tmp_path, caplog):
    downloads = tmp_path / "output/wheels-repo/downloads"
    downloads.mkdir(parents=True)
    _plain_wheel(downloads, "multidict", "6.9.1")
    _plain_wheel(downloads, "other", "1.0")
    with caplog.at_level("WARNING"):
        collect_artifacts(tmp_path / "output", tmp_path / "staged")
    assert "Multiple versions" not in caplog.text


def test_missing_build_summary_fails(tmp_path):
    with pytest.raises(TaskError, match="summary"):
        run_fromager(
            FakeRunner(),
            tmp_path / "output",
            tmp_path / "sdists",
            tmp_path / "settings",
            Package("demo", "1.0"),
            {},
        )


def test_run_fromager_passes_constraints_file_to_bootstrap_and_build_sequence(tmp_path, make_wheel):
    (tmp_path / "sdists").mkdir()
    constraints = tmp_path / "constraints.txt"
    constraints.write_text("setuptools<82\n")
    runner = wheel_builder(make_wheel)
    run_fromager(
        runner,
        tmp_path / "output",
        tmp_path / "sdists",
        tmp_path / "settings",
        Package("demo", "1.0"),
        {},
        constraints_file=constraints,
    )
    fromager_calls = [args for args, _ in runner.calls if args[0] == "fromager"]
    assert len(fromager_calls) == 2
    for args in fromager_calls:
        idx = args.index("--constraints-file")
        assert args[idx + 1] == str(constraints)


def test_run_fromager_bootstraps_computed_version(tmp_path, make_wheel):
    (tmp_path / "sdists").mkdir()
    runner = wheel_builder(make_wheel)
    run_fromager(
        runner,
        tmp_path / "output",
        tmp_path / "sdists",
        tmp_path / "settings",
        Package("demo", "1.0"),
        {},
        computed="1.0+rhlw.1",
    )
    bootstrap = next(a for a, _ in runner.calls if "bootstrap" in a)
    assert "demo==1.0+rhlw.1" in bootstrap
    assert "demo==1.0" not in bootstrap


def test_run_fromager_omits_constraints_file_when_not_given(tmp_path, make_wheel):
    (tmp_path / "sdists").mkdir()
    runner = wheel_builder(make_wheel)
    run_fromager(
        runner,
        tmp_path / "output",
        tmp_path / "sdists",
        tmp_path / "settings",
        Package("demo", "1.0"),
        {},
    )
    for args, _ in runner.calls:
        assert "--constraints-file" not in args


def _stage_checkout(tmp_path, base):
    """Create a double-nested checkout layout the way Task 4's export does.

    Args:
        tmp_path: Per-test temporary directory.
        base: ``f"{package.name}-{computed}"`` directory name fromager expects.

    Returns:
        The inner content directory (``checkout/<base>/<base>``).
    """
    (tmp_path / "checkout" / base / ".git").mkdir(parents=True)
    inner = tmp_path / "checkout" / base / base
    inner.mkdir()
    return inner


def test_run_fromager_checkout_invokes_three_steps_and_synthesizes_summary(tmp_path, make_wheel):
    """Matches real Fromager's "step" behavior: a built wheel lands in
    wheels-repo/build, not wheels-repo/downloads -- only update_wheel_mirror()
    moves it, and "step build-wheel" only calls that before building, not
    after (see e2e/test_build_steps.sh in Fromager's own source, which does
    the same `mv wheels-repo/build/*.whl wheels-repo/downloads/` by hand).
    """
    calls = []

    def record(args, kwargs):
        if "step" in args:
            timestamp = datetime.fromtimestamp(int(kwargs["env"]["SOURCE_DATE_EPOCH"]), UTC)
            info = zipfile.ZipInfo("demo.py", timestamp.timetuple()[:6])
            assert info.date_time == (1980, 1, 1, 0, 0, 0)
        calls.append(args)
        if "step" in args and args[args.index("step") + 1] == "build-wheel":
            make_wheel(kwargs["cwd"] / "wheels-repo/build")

    runner = FakeRunner(record)
    base = "demo-1.0+rhlw.1"
    inner = _stage_checkout(tmp_path, base)
    run_fromager_checkout(
        runner,
        tmp_path / "output",
        inner,
        tmp_path / "settings",
        Package("demo", "1.0"),
        "1.0+rhlw.1",
        {},
    )
    step_calls = [c for c in calls if "step" in c]
    steps = [c[c.index("step") + 1] for c in step_calls]
    assert steps == ["prepare-build", "build-sdist", "build-wheel"]
    for call in step_calls:
        assert call[-2:] == ["demo", "1.0+rhlw.1"]
    assert not list((tmp_path / "output/wheels-repo/build").glob("*.whl"))
    assert list((tmp_path / "output/wheels-repo/downloads").glob("*.whl"))
    assert read_json(tmp_path / "output/build-sequence-summary-demo.json") == [
        {"name": "demo", "version": "1.0+rhlw.1", "prebuilt": False, "skipped": False}
    ]
    staged_git = tmp_path / "output/work-dir" / base / ".git"
    assert staged_git.is_dir()
    assert not staged_git.is_symlink()
    assert (tmp_path / "output/work-dir" / base / base).is_dir()
    assert not (tmp_path / "checkout" / base).exists()


def test_run_fromager_checkout_defaults_wheel_server_to_pypi(tmp_path, make_wheel):
    """An empty wheel_server must not mean "no index": `step` commands, unlike
    bootstrap, never fall back to resolving build-system/backend dependencies
    from PyPI themselves, so prepare-build/build-wheel need a real index or
    they can only ever see their own empty local wheel server.
    """
    calls = []

    def record(args, kwargs):
        calls.append(args)
        if "step" in args and args[args.index("step") + 1] == "build-wheel":
            make_wheel(kwargs["cwd"] / "wheels-repo/build")

    runner = FakeRunner(record)
    inner = _stage_checkout(tmp_path, "demo-1.0+rhlw.1")
    run_fromager_checkout(
        runner,
        tmp_path / "output",
        inner,
        tmp_path / "settings",
        Package("demo", "1.0"),
        "1.0+rhlw.1",
        {},
    )
    step_calls = {c[c.index("step") + 1]: c for c in calls if "step" in c}
    for step in ("prepare-build", "build-wheel"):
        assert "--wheel-server-url" in step_calls[step]
        idx = step_calls[step].index("--wheel-server-url")
        assert step_calls[step][idx + 1] == "https://pypi.org/simple/"
    assert "--wheel-server-url" not in step_calls["build-sdist"]


def test_run_fromager_checkout_uses_given_wheel_server(tmp_path, make_wheel):
    calls = []

    def record(args, kwargs):
        calls.append(args)
        if "step" in args and args[args.index("step") + 1] == "build-wheel":
            make_wheel(kwargs["cwd"] / "wheels-repo/build")

    runner = FakeRunner(record)
    inner = _stage_checkout(tmp_path, "demo-1.0+rhlw.1")
    run_fromager_checkout(
        runner,
        tmp_path / "output",
        inner,
        tmp_path / "settings",
        Package("demo", "1.0"),
        "1.0+rhlw.1",
        {},
        wheel_server="https://cache.example.com/simple/",
    )
    step_calls = {c[c.index("step") + 1]: c for c in calls if "step" in c}
    for step in ("prepare-build", "build-wheel"):
        idx = step_calls[step].index("--wheel-server-url")
        assert step_calls[step][idx + 1] == "https://cache.example.com/simple/"


def test_run_fromager_checkout_passes_constraints_file_to_all_steps(tmp_path, make_wheel):
    calls = []

    def record(args, kwargs):
        calls.append(args)
        if "step" in args and args[args.index("step") + 1] == "build-wheel":
            make_wheel(kwargs["cwd"] / "wheels-repo/build")

    runner = FakeRunner(record)
    inner = _stage_checkout(tmp_path, "demo-1.0+rhlw.1")
    constraints = tmp_path / "constraints.txt"
    constraints.write_text("setuptools<82\n")
    run_fromager_checkout(
        runner,
        tmp_path / "output",
        inner,
        tmp_path / "settings",
        Package("demo", "1.0"),
        "1.0+rhlw.1",
        {},
        constraints_file=constraints,
    )
    step_calls = {c[c.index("step") + 1]: c for c in calls if "step" in c}
    for step in ("prepare-build", "build-sdist", "build-wheel"):
        idx = step_calls[step].index("--constraints-file")
        assert step_calls[step][idx + 1] == str(constraints)


def test_run_fromager_checkout_missing_checkout_fails(tmp_path):
    """A missing checkout directory fails with TaskError, not a raw FileNotFoundError.

    It must also fail before creating `output`, leaving no stray empty directory
    behind for a caller to clean up or collide with on retry.
    """
    missing = tmp_path / "checkout" / "demo-1.0+rhlw.1" / "demo-1.0+rhlw.1"
    output = tmp_path / "output"
    with pytest.raises(TaskError, match="missing"):
        run_fromager_checkout(
            FakeRunner(),
            output,
            missing,
            tmp_path / "settings",
            Package("demo", "1.0"),
            "1.0+rhlw.1",
            {},
        )
    assert not output.exists()


def test_run_fromager_checkout_no_wheel_fails(tmp_path):
    inner = _stage_checkout(tmp_path, "demo-1.0+rhlw.1")
    with pytest.raises(TaskError, match="wheel"):
        run_fromager_checkout(
            FakeRunner(),
            tmp_path / "output",
            inner,
            tmp_path / "settings",
            Package("demo", "1.0"),
            "1.0+rhlw.1",
            {},
        )


def test_fromager_uses_reproducible_zip_compatible_timestamps(tmp_path, make_wheel):
    (tmp_path / "sdists").mkdir()
    runner = wheel_builder(make_wheel)
    build = runner.callback

    def check_timestamp(args, kwargs):
        if args[0] == "fromager":
            timestamp = datetime.fromtimestamp(int(kwargs["env"]["SOURCE_DATE_EPOCH"]), UTC)
            info = zipfile.ZipInfo("demo.py", timestamp.timetuple()[:6])
            assert info.date_time == (1980, 1, 1, 0, 0, 0)
        return build(args, kwargs)

    runner.callback = check_timestamp
    environment = {"SOURCE_DATE_EPOCH": "0"}
    run_fromager(
        runner,
        tmp_path / "output",
        tmp_path / "sdists",
        tmp_path / "settings",
        Package("demo", "1.0"),
        environment,
    )
    assert environment == {"SOURCE_DATE_EPOCH": "0"}
    assert sum(args[0] == "fromager" for args, _ in runner.calls) == 2


def attribution(models: str, date: str = "2026-10-27T08:05:09Z") -> dict:
    """Build the attribution annotation expected for a model list.

    Args:
        models: Comma-separated model IDs recorded in the comment.
        date: Expected annotationDate string.

    Returns:
        The SPDX 2.3 annotation dictionary.
    """
    return {
        "annotationType": "OTHER",
        "annotator": "Organization: Red Hat Lightwell",
        "annotationDate": date,
        "comment": (
            f"lightwell:aiAssisted=true; lightwell:aiModels={models}; "
            "lightwell:aiSource=Red Hat Lightwell"
        ),
    }


@pytest.fixture
def sbom_file(tmp_path):
    """Provide a minimal SPDX 2.3 document on disk that has no annotations key.

    Args:
        tmp_path: Per-test temporary directory.

    Returns:
        Path to the written SPDX JSON file.
    """
    path = tmp_path / "sbom.spdx.json"
    path.write_text(json.dumps({"spdxVersion": "SPDX-2.3", "packages": []}))
    return path


def test_annotation_is_created_when_missing(sbom_file):
    """A document without annotations gets a new list and keeps the rest of its content.

    The rewrite uses two-space indentation and a trailing newline.
    """
    annotate_ai_attribution(sbom_file, "model-a,model-b", now=FIXED_NOW)
    expected = {
        "spdxVersion": "SPDX-2.3",
        "packages": [],
        "annotations": [attribution("model-a,model-b")],
    }
    assert sbom_file.read_text() == json.dumps(expected, indent=2) + "\n"


def test_annotation_is_appended_after_existing_annotations(tmp_path):
    """Existing annotations keep their position and the attribution follows them."""
    existing = {
        "annotationType": "REVIEW",
        "annotator": "Person: Jane Reviewer",
        "annotationDate": "2026-01-01T00:00:00Z",
        "comment": "reviewed",
    }
    path = tmp_path / "sbom.spdx.json"
    path.write_text(json.dumps({"annotations": [existing]}))
    annotate_ai_attribution(path, "model-a", now=FIXED_NOW)
    assert json.loads(path.read_text())["annotations"] == [existing, attribution("model-a")]


def test_fixed_now_sets_the_exact_utc_date(sbom_file):
    """An injected timestamp is formatted as the exact UTC string with a Z suffix."""
    annotate_ai_attribution(sbom_file, "model-a", now=FIXED_NOW)
    (annotation,) = json.loads(sbom_file.read_text())["annotations"]
    assert annotation["annotationDate"] == "2026-10-27T08:05:09Z"


def test_default_timestamp_is_current_utc(sbom_file):
    """Without an injected time, the annotation date falls inside the call's UTC window."""
    before = datetime.now(UTC).replace(microsecond=0)
    annotate_ai_attribution(sbom_file, "model-a")
    after = datetime.now(UTC)
    (annotation,) = json.loads(sbom_file.read_text())["annotations"]
    stamp = datetime.strptime(annotation["annotationDate"], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=UTC
    )
    assert before <= stamp <= after


@pytest.mark.parametrize("annotations", [{}, "text", None, 7])
def test_non_list_annotations_fail_without_rewriting(tmp_path, annotations):
    """A malformed annotations value fails closed and leaves the SBOM bytes unchanged."""
    path = tmp_path / "sbom.spdx.json"
    path.write_text(json.dumps({"annotations": annotations}))
    before = path.read_bytes()
    with pytest.raises(TaskError, match="annotations must be a list"):
        annotate_ai_attribution(path, "model-a", now=FIXED_NOW)
    assert path.read_bytes() == before


@pytest.mark.parametrize("document", [[], "text", None])
def test_non_object_document_fails_without_rewriting(tmp_path, document):
    """A top-level value that is not a JSON object fails closed and stays unchanged."""
    path = tmp_path / "sbom.spdx.json"
    path.write_text(json.dumps(document))
    before = path.read_bytes()
    with pytest.raises(TaskError, match="must be a JSON object"):
        annotate_ai_attribution(path, "model-a", now=FIXED_NOW)
    assert path.read_bytes() == before


def test_non_utc_now_is_converted_to_utc(sbom_file):
    """An aware timestamp in another zone is converted before the Z suffix is added."""
    offset = timezone(timedelta(hours=2))
    annotate_ai_attribution(sbom_file, "model-a", now=FIXED_NOW.astimezone(offset))
    (annotation,) = json.loads(sbom_file.read_text())["annotations"]
    assert annotation["annotationDate"] == "2026-10-27T08:05:09Z"


def test_duplicate_json_keys_fail_without_rewriting(tmp_path):
    """A document with a repeated key is rejected like other trusted JSON inputs."""
    path = tmp_path / "sbom.spdx.json"
    path.write_text('{"spdxVersion": "SPDX-2.3", "spdxVersion": "SPDX-2.2"}')
    before = path.read_bytes()
    with pytest.raises(TaskError, match="Duplicate JSON key"):
        annotate_ai_attribution(path, "model-a", now=FIXED_NOW)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "models",
    [
        "my-model; lightwell:aiSource=NotRedHat",
        "model-a, model-b",
        "model=a",
        "model-a,",
        ",model-a",
        "model-a,,model-b",
    ],
)
def test_unsafe_models_fail_without_rewriting(sbom_file, models):
    """Model values that could inject or break comment fields fail closed.

    The first case is the forged-aiSource example from review on PR #61.
    """
    before = sbom_file.read_bytes()
    with pytest.raises(TaskError, match="AI_MODELS must be"):
        annotate_ai_attribution(sbom_file, models, now=FIXED_NOW)
    assert sbom_file.read_bytes() == before


@pytest.mark.parametrize("models", ["", "vendor-model-4@20250514", "org/model:v1.2+build_3", "a,b"])
def test_safe_models_are_recorded_exactly(sbom_file, models):
    """Empty and realistic model IDs pass validation and are recorded unchanged."""
    annotate_ai_attribution(sbom_file, models, now=FIXED_NOW)
    (annotation,) = json.loads(sbom_file.read_text())["annotations"]
    assert annotation == attribution(models)


@pytest.fixture
def run_wheels(tmp_path, wheel_input, make_wheel):
    """Provide a runner for the wheel task that uses the fake builder and registry.

    Args:
        tmp_path: Per-test temporary directory.
        wheel_input: Restored sdist and build-config tree.
        make_wheel: Fixture that writes a primary wheel.

    Returns:
        A callable that accepts extra wheels.run keyword arguments, executes the task
        once, and returns the recording registry and the task scratch directory.
    """

    def run(**options):
        """Run the wheel task once with the given options.

        Args:
            **options: Extra keyword arguments forwarded to wheels.run.

        Returns:
            Tuple of the FakeRegistry and the task scratch directory.
        """
        work = tmp_path / "task"
        work.mkdir()
        registry = FakeRegistry()
        wheels.run(
            workdir=work,
            results=tmp_path / "results",
            package=Package("demo", "1.0"),
            computed="1.0+rhlw.1",
            build_type=BuildType.BACKPORT,
            sdists_dir=wheel_input,
            image="localhost:5000/org/repo:latest",
            python_builder_image="localhost:5000/org/python-builder@sha256:" + "e" * 64,
            manifest_output=tmp_path / "manifest-output.json",
            registry=registry,
            runner=wheel_builder(make_wheel),
            **options,
        )
        return registry, work

    return run


def _run_wheels_with_runner(tmp_path, sdists_dir, runner):
    """Run the wheel task once against a prepared sdists tree, returning the runner's calls.

    Unlike the `run_wheels` fixture, this exposes the runner so callers can inspect
    the exact Fromager invocation -- needed to assert on --constraints-file.
    """
    work = tmp_path / "task"
    work.mkdir()
    wheels.run(
        workdir=work,
        results=tmp_path / "results",
        package=Package("demo", "1.0"),
        computed="1.0+rhlw.1",
        build_type=BuildType.BACKPORT,
        sdists_dir=sdists_dir,
        image="localhost:5000/org/repo:latest",
        python_builder_image="localhost:5000/org/python-builder@sha256:" + "e" * 64,
        manifest_output=tmp_path / "manifest-output.json",
        registry=FakeRegistry(),
        runner=runner,
    )


def test_wheels_run_passes_rendered_constraints_file_to_fromager(
    tmp_path, sdist_input, package_config, make_wheel
):
    package_config["version_configs"] = {
        "1.0": {
            "changelog": ["Initial Lightwell validated build"],
            "build_constraints": ["setuptools<82"],
        }
    }
    write_json(sdist_input / "build-configs/packages/demo.json", package_config)
    write_json(sdist_input / "backend-env.json", {})
    (sdist_input / ".commit").write_text("abcdef1")

    runner = wheel_builder(make_wheel)
    _run_wheels_with_runner(tmp_path, sdist_input, runner)

    fromager_calls = [args for args, _ in runner.calls if args[0] == "fromager"]
    assert len(fromager_calls) == 2
    for args in fromager_calls:
        idx = args.index("--constraints-file")
        assert Path(args[idx + 1]).read_text(encoding="utf-8") == "setuptools<82\n"


def test_wheels_run_omits_constraints_file_when_config_has_none(
    tmp_path, wheel_input, make_wheel, caplog
):
    caplog.set_level("INFO")
    runner = wheel_builder(make_wheel)
    _run_wheels_with_runner(tmp_path, wheel_input, runner)

    fromager_calls = [args for args, _ in runner.calls if args[0] == "fromager"]
    assert len(fromager_calls) == 2
    for args in fromager_calls:
        assert "--constraints-file" not in args
    assert "No shared changelog catalog found; using primary settings only" in caplog.messages
    assert "Fromager settings ready" in caplog.messages


@pytest.mark.parametrize("checkout", [False, True])
@pytest.mark.parametrize("empty_dependency", [False, True])
def test_wheels_share_dependency_histories_with_every_fromager_command(
    tmp_path, wheel_input, checkout_input, make_wheel, checkout, caplog, empty_dependency
):
    """Every build phase receives the catalog while the primary keeps one entry."""
    import yaml

    caplog.set_level("INFO")
    restored = checkout_input if checkout else wheel_input
    catalog = {
        "certifi": {
            "2026.11.20": [] if empty_dependency else ["Initial Lightwell validated build"]
        },
        "demo": {"1.0": ["Initial Lightwell validated build"]},
    }
    path = restored / "build-configs/changelogs.json"
    write_json(path, catalog)
    before = path.read_bytes()
    if checkout:

        def build(args, kwargs):
            if "step" in args and args[args.index("step") + 1] == "build-wheel":
                make_wheel(kwargs["cwd"] / "wheels-repo/downloads")

        runner = FakeRunner(build)
    else:
        runner = wheel_builder(make_wheel)
    _run_wheels_with_runner(tmp_path, restored, runner)
    commands = [args for args, _ in runner.calls if args[0] == "fromager"]
    assert len(commands) == (3 if checkout else 2)
    for args in commands:
        directory = Path(args[args.index("--settings-dir") + 1])
        assert yaml.safe_load((directory / "certifi.yaml").read_text()) == {
            "changelog": catalog["certifi"]
        }
        primary = yaml.safe_load((directory / "demo.yaml").read_text())
        assert primary["changelog"] == catalog["demo"]
        assert primary["purl"]["version"] == "1.0+rhlw.1"
    assert path.read_bytes() == before
    assert "Preparing Fromager settings for demo==1.0" in caplog.messages
    assert "Loaded shared histories: 2 packages, 2 versions" in caplog.messages
    assert "Using the primary package's configured changelog" in caplog.messages
    assert "Fromager settings ready" in caplog.messages
    assert "Persisted primary build" not in caplog.text
    assert "Initial Lightwell validated build" not in caplog.text


def test_empty_catalog_logs_zero_histories_instead_of_legacy_handoff(
    tmp_path, wheel_input, make_wheel, caplog
):
    """An empty configured catalog is different from an older handoff without one."""
    caplog.set_level("INFO")
    write_json(wheel_input / "build-configs/changelogs.json", {})
    _run_wheels_with_runner(tmp_path, wheel_input, wheel_builder(make_wheel))
    assert "Loaded shared histories: 0 packages, 0 versions" in caplog.messages
    assert "No shared changelog catalog found; using primary settings only" not in caplog.messages


def test_conflicting_primary_and_shared_histories_fail_before_build(
    tmp_path, wheel_input, make_wheel
):
    """Disagreement in the handoff cannot silently assign another build number."""
    path = wheel_input / "build-configs/packages/demo.json"
    config = json.loads(path.read_text())
    config["version_configs"] = {
        ">=0": {
            "changelog": ["Initial Lightwell validated build"],
            "fromager_settings": {"changelog": {"1.0": ["primary"]}},
        }
    }
    write_json(path, config)
    write_json(wheel_input / "build-configs/changelogs.json", {"demo": {"1.0": ["different"]}})
    runner = wheel_builder(make_wheel)
    with pytest.raises(TaskError, match="Conflicting changelog"):
        _run_wheels_with_runner(tmp_path, wheel_input, runner)
    assert not runner.calls
    assert not (tmp_path / "manifest-output.json").exists()


def attached_sbom(registry: FakeRegistry) -> bytes:
    """Return the bytes of the SBOM file the registry was asked to attach.

    Args:
        registry: Fake registry that recorded the attach call.

    Returns:
        Raw bytes of the attached SBOM file.
    """
    (sbom,) = [call[2] for call in registry.calls if call[0] == "sbom"]
    return Path(sbom).read_bytes()


def embedded_sbom(work: Path) -> bytes:
    """Return the redhat.spdx.json bytes stored inside the built primary wheel.

    Args:
        work: Task scratch directory containing the collected artifact.

    Returns:
        Raw bytes of the embedded SPDX document.
    """
    (wheel,) = (work / "artifact").glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        return archive.read("demo-1.0+rhlw.1.dist-info/sboms/redhat.spdx.json")


@pytest.mark.parametrize("models", ["model-a,model-b", ""])
def test_ai_assisted_build_attaches_annotated_sbom(run_wheels, models):
    """Assisted builds attach the SBOM with one AI annotation and no other changes.

    The embedded SBOM has no annotations, so removing the new one from the attached
    document must reproduce the embedded content. Empty models still record the flag.
    """
    registry, work = run_wheels(ai_assisted=True, ai_models=models)

    attached = json.loads(attached_sbom(registry))
    embedded = json.loads(embedded_sbom(work))
    (annotation,) = attached.pop("annotations")
    assert annotation["annotationType"] == "OTHER"
    assert annotation["annotator"] == "Organization: Red Hat Lightwell"
    assert annotation["comment"] == (
        f"lightwell:aiAssisted=true; lightwell:aiModels={models}; "
        "lightwell:aiSource=Red Hat Lightwell"
    )
    datetime.strptime(annotation["annotationDate"], "%Y-%m-%dT%H:%M:%SZ")
    assert "annotations" not in embedded
    assert attached == embedded


def test_unassisted_build_attaches_embedded_sbom_bytes(run_wheels):
    """Builds without AI assistance attach the embedded SBOM byte for byte.

    Models supplied without the assistance flag must not add an annotation.
    """
    registry, work = run_wheels(ai_models="model-a")
    assert attached_sbom(registry) == embedded_sbom(work)


def test_unsafe_models_fail_before_build(run_wheels, tmp_path):
    """An assisted run with unsafe models fails before the build copies any inputs."""
    with pytest.raises(TaskError, match="AI_MODELS must be"):
        run_wheels(ai_assisted=True, ai_models="m; lightwell:aiSource=x")
    assert list((tmp_path / "task").iterdir()) == []


@pytest.fixture
def checkout_input(tmp_path, package_config):
    """Provide a git-mode restored input tree, mirroring Task 4's export layout.

    Unlike wheel_input, there is no downloads/ sdist tarball and no builds/ dir —
    only a staged checkout/<base>/<base> tree (with .git alongside it), plus the
    usual build-config snapshot, backend-env.json, and .commit.

    Args:
        tmp_path: Per-test temporary directory.
        package_config: Base package JSON body shared with the sdist-mode fixtures.

    Returns:
        Path to the restored input tree's root.
    """
    path = tmp_path / "git-input"
    config = {
        **package_config,
        "canonical_source": {
            "type": "git",
            "upstream_url": "https://example.test/demo",
            "ref": "1.0",
        },
    }
    write_json(path / "build-configs/packages/demo.json", config)
    write_json(path / "backend-env.json", {})
    (path / ".commit").write_text("abcdef1")
    base = "demo-1.0+rhlw.1"
    staged = path / "checkout" / base
    (staged / ".git").mkdir(parents=True)
    inner = staged / base
    inner.mkdir()
    (inner / "PKG-INFO").write_text("Name: demo\nVersion: 1.0\n")
    return path


def test_checkout_mode_builds_and_publishes_wheel(tmp_path, checkout_input, make_wheel):
    """Git-mode input (canonical_source type 'git') takes the checkout build path.

    The FakeRunner callback only recognizes 'step build-wheel', not
    'build-sequence', so this fails loudly if run() wrongly took the sdist-mode
    find_sdist/run_fromager path instead of run_fromager_checkout.
    """

    def build(args, kwargs):
        if "step" in args and args[args.index("step") + 1] == "build-wheel":
            make_wheel(kwargs["cwd"] / "wheels-repo/downloads")

    work = tmp_path / "task"
    work.mkdir()
    registry = FakeRegistry()
    wheels.run(
        workdir=work,
        results=tmp_path / "results",
        package=Package("demo", "1.0"),
        computed="1.0+rhlw.1",
        build_type=BuildType.BACKPORT,
        sdists_dir=checkout_input,
        image="localhost:5000/org/repo:latest",
        python_builder_image="localhost:5000/org/python-builder@sha256:" + "e" * 64,
        manifest_output=tmp_path / "manifest-output.json",
        registry=registry,
        runner=FakeRunner(build),
    )
    assert any(call[0] == "push" for call in registry.calls)

    base = "demo-1.0+rhlw.1"
    # Restored input is untouched.
    assert (checkout_input / "checkout" / base / ".git").is_dir()
    assert (checkout_input / "checkout" / base / base).is_dir()
    # Scratch copy was moved out of sdists-repo, not left behind.
    assert not (work / "sdists-repo/checkout" / base).exists()
    # Fromager's work-dir received the moved checkout, not a symlinked copy.
    staged_git = work / "output/work-dir" / base / ".git"
    assert staged_git.is_dir()
    assert not staged_git.is_symlink()
    assert (work / "output/work-dir" / base / base).is_dir()


@pytest.mark.parametrize("build_type", list(BuildType))
def test_manifest_classifies_prebuilt_and_skipped_dependencies(tmp_path, build_type):
    write_json(
        tmp_path / "build-sequence-summary-demo.json",
        [
            {"name": "demo", "version": "1.0"},
            {"name": "prebuilt-dep", "version": "2.0", "prebuilt": True},
            {"name": "skipped-dep", "version": "3.0", "skipped": True},
            {"name": "demo", "version": "1.0", "prebuilt": True},
        ],
    )
    assert build_manifest(tmp_path, build_type, frozenset({"demo"})) == {
        "produced": [{"name": "demo", "version": "1.0"}],
        "cached": [
            {"name": "prebuilt-dep", "version": "2.0"},
            {"name": "skipped-dep", "version": "3.0"},
        ],
    }


def test_run_fromager_requires_network_isolation_by_default(tmp_path, make_wheel):
    """Every fromager invocation must pass --network-isolation before the
    subcommand: fromager's default silently disables isolation when its
    startup probe fails, so the explicit flag turns that into a hard error.
    """
    (tmp_path / "sdists").mkdir()
    runner = wheel_builder(make_wheel)
    run_fromager(
        runner,
        tmp_path / "output",
        tmp_path / "sdists",
        tmp_path / "settings",
        Package("demo", "1.0"),
        {},
    )
    fromager_calls = [args for args, _ in runner.calls if args[0] == "fromager"]
    assert len(fromager_calls) == 2
    for args in fromager_calls:
        assert "--network-isolation" in args
        subcommand = next(a for a in args[1:] if a in {"bootstrap", "build-sequence"})
        assert args.index("--network-isolation") < args.index(subcommand)


def test_run_fromager_can_opt_out_of_network_isolation(tmp_path, make_wheel):
    """hermetic=False restores the pre-flag behavior for callers that need it."""
    (tmp_path / "sdists").mkdir()
    runner = wheel_builder(make_wheel)
    run_fromager(
        runner,
        tmp_path / "output",
        tmp_path / "sdists",
        tmp_path / "settings",
        Package("demo", "1.0"),
        {},
        hermetic=False,
    )
    fromager_calls = [args for args, _ in runner.calls if args[0] == "fromager"]
    assert len(fromager_calls) == 2
    for args in fromager_calls:
        assert "--network-isolation" not in args


def test_run_fromager_checkout_requires_network_isolation(tmp_path, make_wheel):
    """Checkout step builds must also run under --network-isolation."""
    calls = []

    def record(args, kwargs):
        calls.append(args)
        if "step" in args and args[args.index("step") + 1] == "build-wheel":
            make_wheel(kwargs["cwd"] / "wheels-repo/build")

    runner = FakeRunner(record)
    inner = _stage_checkout(tmp_path, "demo-1.0+rhlw.1")
    run_fromager_checkout(
        runner,
        tmp_path / "output",
        inner,
        tmp_path / "settings",
        Package("demo", "1.0"),
        "1.0+rhlw.1",
        {},
    )
    step_calls = [c for c in calls if c[0] == "fromager" and "step" in c]
    assert len(step_calls) == 3
    for args in step_calls:
        assert "--network-isolation" in args
        assert args.index("--network-isolation") < args.index("step")


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _patched(directory, make_wheel, **kwargs):
    """A wheel in the state the pipeline publishes: redhat SBOM only, no CDX."""
    wheel = make_wheel(directory, **kwargs)
    patch_wheel(wheel)
    return wheel


def test_already_patched_is_true_only_for_the_published_shape(tmp_path, make_wheel):
    fresh = make_wheel(tmp_path / "fresh")
    patched = _patched(tmp_path / "patched", make_wheel)
    assert not already_patched(fresh)
    assert already_patched(patched)


def test_already_patched_rejects_mixed_or_markerless_wheels(tmp_path, make_wheel):
    dist = "demo-1.0+rhlw.1.dist-info"
    both = _patched(tmp_path / "both", make_wheel)
    with zipfile.ZipFile(both, "a") as archive:
        archive.writestr(f"{dist}/sboms/fromager.spdx.json", "{}")
    cdx = _patched(tmp_path / "cdx", make_wheel)
    with zipfile.ZipFile(cdx, "a") as archive:
        archive.writestr(f"{dist}/sboms/auditwheel.cdx.json", "{}")
    legacy = make_wheel(tmp_path / "legacy")
    with zipfile.ZipFile(legacy) as source:
        members = {n: source.read(n) for n in source.namelist() if "sboms/" not in n}
    with zipfile.ZipFile(legacy, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    broken = tmp_path / "broken-1.0-py3-none-any.whl"
    broken.write_bytes(b"not a zip")
    assert not any(already_patched(w) for w in (both, cdx, legacy, broken))


def test_already_patched_ignores_vendored_metadata(tmp_path, make_wheel):
    wheel = make_wheel(tmp_path)
    with zipfile.ZipFile(wheel, "a") as archive:
        archive.writestr("demo/_vendor/x-1.dist-info/sboms/redhat.spdx.json", "{}")
    assert not already_patched(wheel)


@pytest.mark.parametrize("native", [False, True])
def test_repair_leaves_already_patched_wheels_byte_identical(tmp_path, make_wheel, native):
    wheel = _patched(tmp_path, make_wheel, native=native)
    before = wheel.read_bytes()
    runner = FakeRunner()
    repair_wheels(runner, tmp_path, {})
    assert wheel.read_bytes() == before
    assert runner.calls == []


def test_repair_leaves_patched_wheel_with_directory_record_rows(tmp_path, make_wheel):
    wheel = _patched(tmp_path, make_wheel, native=True)
    with zipfile.ZipFile(wheel) as source:
        contents = {n: source.read(n) for n in source.namelist()}
    record = next(n for n in contents if n.endswith("/RECORD"))
    contents[record] = b"demo/,,\n" + contents[record]
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, data in contents.items():
            archive.writestr(name, data)
    before = wheel.read_bytes()
    repair_wheels(FakeRunner(), tmp_path, {})
    assert wheel.read_bytes() == before


def test_repair_patches_fresh_wheel_and_keeps_patched_neighbour(tmp_path, make_wheel):
    cached = _patched(tmp_path, make_wheel, name="dep", version="2.0")
    fresh = make_wheel(tmp_path, name="demo")
    cached_before = cached.read_bytes()
    repair_wheels(FakeRunner(), tmp_path, {})
    assert cached.read_bytes() == cached_before
    assert already_patched(fresh)


def test_repair_is_idempotent(tmp_path, make_wheel):
    make_wheel(tmp_path)
    repair_wheels(FakeRunner(), tmp_path, {})
    first = {p.name: _sha(p) for p in tmp_path.glob("*.whl")}
    repair_wheels(FakeRunner(), tmp_path, {})
    assert {p.name: _sha(p) for p in tmp_path.glob("*.whl")} == first


def _all_skipped_summary(output, *names):
    """Fromager's sdist bootstrap marks every entry skipped (verified in 0.105/0.106)."""
    write_json(
        output / "work-dir/build-sequence-summary.json",
        [{"name": n, "version": "1.0", "prebuilt": False, "skipped": True} for n in names],
    )


def test_run_fromager_patches_primary_when_every_summary_entry_is_skipped(tmp_path, make_wheel):
    (tmp_path / "sdists").mkdir()
    cached_wheel = {}

    def build(args, kwargs):
        if "build-sequence" in args:
            output = kwargs["cwd"]
            downloads = output / "wheels-repo/downloads"
            cached_wheel["path"] = _patched(downloads, make_wheel, name="dep", version="1.0")
            cached_wheel["before"] = cached_wheel["path"].read_bytes()
            make_wheel(downloads, version="1.0", name="demo")
            _all_skipped_summary(output, "dep", "demo")
            (Path(kwargs["env"]["FROMAGER_SDISTS_REPO"]) / "builds").mkdir()

    output = tmp_path / "output"
    run_fromager(
        FakeRunner(build),
        output,
        tmp_path / "sdists",
        tmp_path / "settings",
        Package("demo", "1.0"),
        {},
    )
    downloads = output / "wheels-repo/downloads"
    assert cached_wheel["path"].read_bytes() == cached_wheel["before"]
    assert already_patched(downloads / "demo-1.0-py3-none-any.whl")


def test_run_fromager_checkout_patches_built_wheel_and_keeps_cached(tmp_path, make_wheel):
    base = "demo-1.0+rhlw.1"
    inner = _stage_checkout(tmp_path, base)
    state = {}

    def build(args, kwargs):
        if "step" in args and args[args.index("step") + 1] == "build-wheel":
            downloads = kwargs["cwd"] / "wheels-repo/downloads"
            state["cached"] = _patched(downloads, make_wheel, name="dep", version="1.0")
            state["before"] = state["cached"].read_bytes()
            make_wheel(kwargs["cwd"] / "wheels-repo/build")

    output = tmp_path / "output"
    run_fromager_checkout(
        FakeRunner(build),
        output,
        inner,
        tmp_path / "settings",
        Package("demo", "1.0"),
        "1.0+rhlw.1",
        {},
    )
    assert state["cached"].read_bytes() == state["before"]
    assert already_patched(next((output / "wheels-repo/downloads").glob("demo-*.whl")))


def test_repair_rejects_built_wheel_that_ships_the_marker(tmp_path, make_wheel):
    wheel = _patched(tmp_path, make_wheel)
    with pytest.raises(TaskError, match="built from source"):
        repair_wheels(FakeRunner(), tmp_path, {}, built={wheel.name})


def test_run_fromager_rejects_source_built_wheel_shipping_the_marker(tmp_path, make_wheel):
    (tmp_path / "sdists").mkdir()

    def build(args, kwargs):
        if "build-sequence" in args:
            output = kwargs["cwd"]
            downloads = output / "wheels-repo/downloads"
            # Cache hit: already patched, no sdist built for it.
            _patched(downloads, make_wheel, name="dep", version="1.0")
            # Source build whose upstream sdist shipped redhat.spdx.json.
            _patched(downloads, make_wheel, name="demo", version="1.0")
            _all_skipped_summary(output, "dep", "demo")
            builds = Path(kwargs["env"]["FROMAGER_SDISTS_REPO"]) / "builds"
            builds.mkdir()
            (builds / "demo-1.0.tar.gz").write_bytes(b"built")

    with pytest.raises(TaskError, match="demo-1.0-py3-none-any.whl"):
        run_fromager(
            FakeRunner(build),
            tmp_path / "output",
            tmp_path / "sdists",
            tmp_path / "settings",
            Package("demo", "1.0"),
            {},
        )


def test_run_fromager_ignores_sdists_that_existed_before_the_run(tmp_path, make_wheel):
    builds = tmp_path / "sdists/builds"
    builds.mkdir(parents=True)
    (builds / "dep-1.0.tar.gz").write_bytes(b"old")

    def build(args, kwargs):
        if "build-sequence" in args:
            output = kwargs["cwd"]
            _patched(output / "wheels-repo/downloads", make_wheel, name="dep", version="1.0")
            make_wheel(output / "wheels-repo/downloads", version="1.0", name="demo")
            _all_skipped_summary(output, "dep", "demo")

    run_fromager(
        FakeRunner(build),
        tmp_path / "output",
        tmp_path / "sdists",
        tmp_path / "settings",
        Package("demo", "1.0"),
        {},
    )


def test_run_fromager_checkout_rejects_built_wheel_shipping_the_marker(tmp_path, make_wheel):
    inner = _stage_checkout(tmp_path, "demo-1.0+rhlw.1")

    def build(args, kwargs):
        if "step" in args and args[args.index("step") + 1] == "build-wheel":
            _patched(kwargs["cwd"] / "wheels-repo/build", make_wheel)

    with pytest.raises(TaskError, match="built from source"):
        run_fromager_checkout(
            FakeRunner(build),
            tmp_path / "output",
            inner,
            tmp_path / "settings",
            Package("demo", "1.0"),
            "1.0+rhlw.1",
            {},
        )


def test_repair_rejects_built_wheel_with_upstream_and_fromager_sboms(tmp_path, make_wheel):
    """A mirrored sdist shipping its own redhat SBOM, built with Fromager's SBOM on.

    The wheel has both SBOMs, so it is not "already patched"; patching must refuse
    to overwrite the upstream document rather than publish either silently.
    """
    wheel = make_wheel(tmp_path)
    with zipfile.ZipFile(wheel, "a") as archive:
        archive.writestr("demo-1.0+rhlw.1.dist-info/sboms/redhat.spdx.json", "{}")
    assert not already_patched(wheel)
    with pytest.raises(TaskError, match="collides"):
        repair_wheels(FakeRunner(), tmp_path, {}, built={wheel.name})
