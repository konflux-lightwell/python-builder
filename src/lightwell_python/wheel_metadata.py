"""Wheel SBOM transformations with correctly regenerated CSV RECORD hashes."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import re
import tempfile
import zipfile
from datetime import UTC, datetime
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import quote

from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version

from lightwell_python.runtime import Package, TaskError, read_json, write_json

AI_MODEL_ID = r"[A-Za-z0-9._:/@+-]+"
AI_MODELS_PATTERN = re.compile(rf"(?:{AI_MODEL_ID}(?:,{AI_MODEL_ID})*)?")


def system_libraries(output: str) -> dict[str, list[str]]:
    """Parse system library names and version symbols from auditwheel output.

    Args:
        output: Text returned by auditwheel show, possibly containing wrapped lines.

    Returns:
        Library sonames mapped to sorted symbol lists, or an empty mapping when no
        system-library section is present.
    """
    text = " ".join(output.split())
    match = re.search(r"system-provided shared libraries:\s*(.+?)(?:This constrains|$)", text)
    if not match:
        return {}

    libraries = {}
    library_pattern = r"(\S+\.so\S*)\s+with\s+versions\s+\{([^}]+)\}"
    for library_match in re.finditer(library_pattern, match[1]):
        name = library_match[1]
        symbols = library_match[2].split(",")
        libraries[name] = sorted(symbol.strip().strip("'\"") for symbol in symbols)
    return libraries


def patch_sbom(sbom: dict, filename: str, libraries: dict[str, list[str]]) -> dict:
    """Enrich an SPDX document with system dependencies and wheel filenames.

    Args:
        sbom: Decoded SPDX document, modified in place.
        filename: Final wheel basename used in file_name PURL qualifiers.
        libraries: External library sonames and their referenced version symbols.

    Returns:
        The same document with missing dependency entries and filename qualifiers
        added. Existing entries are preserved, and the upstream package PURL is
        left unchanged. Reapplying the same enrichment does not duplicate entries.
    """
    packages = sbom.setdefault("packages", [])
    relationships = sbom.setdefault("relationships", [])
    root = _root_package_id(sbom)
    if root is None and packages:
        root = packages[0].get("SPDXID")
    existing = {p.get("name") for p in packages}
    ids = {p.get("SPDXID") for p in packages}
    if root:
        for name, symbols in sorted(libraries.items()):
            if name in existing:
                continue
            identifier = "SPDXRef-SystemLib-" + re.sub(r"[^a-zA-Z0-9.-]", "-", name)
            if identifier in ids:
                identifier += "-" + hashlib.sha256(name.encode()).hexdigest()[:8]
            ids.add(identifier)
            entry = {
                "SPDXID": identifier,
                "name": name,
                "downloadLocation": "NOASSERTION",
                "filesAnalyzed": False,
                "primaryPackagePurpose": "LIBRARY",
                "supplier": "NOASSERTION",
            }
            if symbols:
                entry["comment"] = (
                    "System-provided shared library detected by auditwheel. "
                    "Referenced versioned symbols: " + ", ".join(symbols)
                )
            packages.append(entry)
            relationships.append(
                {
                    "spdxElementId": root,
                    "relationshipType": "DEPENDS_ON",
                    "relatedSpdxElement": identifier,
                }
            )
    for package in packages:
        if package.get("SPDXID") != root:
            continue
        for ref in package.get("externalRefs", []):
            if ref.get("referenceType") == "purl" and "file_name=" not in ref["referenceLocator"]:
                purl = ref["referenceLocator"]
                ref["referenceLocator"] = (
                    purl + ("&" if "?" in purl else "?") + "file_name=" + quote(filename, safe="")
                )
    return sbom


def _root_package_id(sbom: dict) -> str | None:
    """Find the uniquely described SPDX package without assuming a package ID."""
    described = list(sbom.get("documentDescribes", []))
    document_id = sbom.get("SPDXID", "SPDXRef-DOCUMENT")
    described.extend(
        relationship.get("relatedSpdxElement")
        for relationship in sbom.get("relationships", [])
        if relationship.get("relationshipType") == "DESCRIBES"
        and relationship.get("spdxElementId") == document_id
    )
    if any(not isinstance(identifier, str) or not identifier for identifier in described):
        raise TaskError("Primary wheel SBOM has an invalid described package ID")
    identifiers = set(described)
    if len(identifiers) > 1:
        raise TaskError("Primary wheel SBOM describes multiple packages")
    return next(iter(identifiers), None)


def _dist_info_directory(archive: zipfile.ZipFile) -> str:
    """Find the wheel's unique root metadata directory, excluding vendored metadata."""
    directories = sorted(
        {
            name.split("/", 1)[0]
            for name in archive.namelist()
            if "/" in name and name.split("/", 1)[0].endswith(".dist-info")
        }
    )
    if len(directories) != 1:
        raise TaskError(
            f"Wheel {archive.filename} must contain exactly one top-level .dist-info directory; "
            f"found {len(directories)}: {directories}"
        )
    return directories[0]


def normalize_wheel_record(path: Path) -> None:
    """Remove legacy directory rows before auditwheel iterates the wheel's RECORD.

    File paths, recorded hashes and sizes, and embedded metadata are preserved.
    Rewritten RECORDs use LF line endings. Wheels with no directory rows are left
    byte-for-byte unchanged; modified wheels are replaced atomically.

    Args:
        path: Writable wheel copied into the build's scratch directory.

    Raises:
        TaskError: The wheel has a missing or malformed RECORD, or requires
            normalization but is signed or has duplicate members.
    """
    with zipfile.ZipFile(path) as source:
        member_names = source.namelist()
        record_name = f"{_dist_info_directory(source)}/RECORD"
        if record_name not in member_names:
            raise TaskError(f"Wheel {path.name} is missing its top-level RECORD: {record_name}")

        try:
            record_text = source.read(record_name).decode()
            record_rows = list(csv.reader(io.StringIO(record_text), strict=True))
        except (UnicodeDecodeError, csv.Error) as exc:
            raise TaskError(f"Wheel {path.name}: invalid RECORD: {exc}") from exc
        file_rows = []
        for row in record_rows:
            # RECORD is CSV: the first column is a path; directory paths end in '/'.
            if row and row[0].endswith("/"):
                continue
            file_rows.append(row)
        if len(file_rows) == len(record_rows):
            return

        # Only check modification restrictions when the wheel needs changing.
        if len(set(member_names)) != len(member_names):
            raise TaskError("Wheel contains duplicate members")
        has_jws_signature = f"{record_name}.jws" in member_names
        has_p7s_signature = f"{record_name}.p7s" in member_names
        if has_jws_signature or has_p7s_signature:
            raise TaskError("Cannot modify an already signed wheel")

        record_buffer = io.StringIO(newline="")
        csv.writer(record_buffer, lineterminator="\n").writerows(file_rows)
        corrected_record = record_buffer.getvalue().encode()

        # Copy the archive, replacing only RECORD. Keep the original until this succeeds.
        with tempfile.TemporaryDirectory(dir=path.parent, prefix=".wheel-") as directory:
            corrected_wheel = Path(directory) / path.name
            with zipfile.ZipFile(corrected_wheel, "w") as output:
                output.comment = source.comment
                for member in source.infolist():
                    if member.filename == record_name:
                        data = corrected_record
                    else:
                        data = source.read(member)
                    output.writestr(member, data)
            corrected_wheel.replace(path)


def already_patched(path: Path) -> bool:
    """Report whether a wheel already carries this pipeline's SBOM rewrite.

    ``patch_wheel`` renames the Fromager SPDX SBOM to ``redhat.spdx.json`` and
    drops every CycloneDX SBOM, so a wheel with that exact shape (and no Fromager
    SBOM) was processed earlier, e.g. a wheel fetched from the wheel cache. Such a
    wheel must be published byte-for-byte: rewriting it again changes its sha256.

    Structurally unreadable wheels return False so the normal repair path reports
    the error as it always has.

    Args:
        path: Wheel file to inspect.

    Returns:
        True only when ``redhat.spdx.json`` exists and neither a Fromager SBOM nor
        a CycloneDX SBOM remains under the root ``sboms/`` directory.
    """
    try:
        with zipfile.ZipFile(path) as archive:
            sboms = f"{_dist_info_directory(archive)}/sboms/"
            names = {name for name in archive.namelist() if name.startswith(sboms)}
    except (TaskError, zipfile.BadZipFile):
        return False
    return (
        f"{sboms}redhat.spdx.json" in names
        and f"{sboms}fromager.spdx.json" not in names
        and not any(name.endswith(".cdx.json") for name in names)
    )


def patch_wheel(path: Path, libraries: dict[str, list[str]] | None = None) -> None:
    """Update embedded SBOMs and regenerate the wheel's CSV RECORD.

    Fromager SBOMs become redhat.spdx.json; auditwheel CDX documents are removed.
    Members are processed one at a time. A temporary sibling wheel replaces the
    original only after the rewrite completes successfully. Metadata nested inside
    vendored dependencies is preserved; only the root distribution is rewritten.

    Args:
        path: Wheel file to modify in place.
        libraries: Optional system dependencies to add to the Fromager SBOM.

    Raises:
        TaskError: The wheel is signed, has duplicate members, has no unique RECORD,
            or an SBOM rename collides with an existing member.
        zipfile.BadZipFile: The input is not a readable wheel archive.
    """
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".wheel-") as directory:
        target = Path(directory) / path.name
        with (
            zipfile.ZipFile(path) as source,
            zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as output,
        ):
            names = source.namelist()
            if len(set(names)) != len(names):
                raise TaskError("Wheel contains duplicate members")
            dist_info = _dist_info_directory(source)
            record_name = f"{dist_info}/RECORD"
            if record_name not in names:
                raise TaskError(f"Wheel {path.name} is missing its top-level RECORD: {record_name}")
            if any(f"{record_name}{suffix}" in names for suffix in (".jws", ".p7s")):
                raise TaskError("Cannot modify an already signed wheel")
            rows = []
            written: set[str] = set()
            for info in source.infolist():
                if info.is_dir():
                    continue
                name = info.filename
                if name == record_name or (
                    name.startswith(f"{dist_info}/sboms/") and name.endswith(".cdx.json")
                ):
                    continue
                data = source.read(name)
                if name == f"{dist_info}/sboms/fromager.spdx.json":
                    data = json.dumps(
                        patch_sbom(json.loads(data), path.name, libraries or {}), indent=2
                    ).encode()
                    name = name.removesuffix("fromager.spdx.json") + "redhat.spdx.json"
                if name in written:
                    raise TaskError("SBOM rename collides with an existing wheel member")
                written.add(name)
                info.filename = name
                output.writestr(info, data)
                digest = (
                    base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
                )
                rows.append((name, f"sha256={digest}", str(len(data))))
            rows.append((record_name, "", ""))
            record = io.StringIO(newline="")
            csv.writer(record, lineterminator="\n").writerows(rows)
            output.writestr(record_name, record.getvalue())
        target.replace(path)


def _version_matches(candidate: str, computed: str) -> bool:
    """Compare *candidate* to *computed* under PEP 440 normalization.

    A local version segment can be spelled non-canonically (case, underscores
    vs dots) while remaining valid, and build backends canonicalize the
    metadata they emit, so raw string comparison would spuriously fail.
    Invalid or missing candidates simply do not match.
    """
    try:
        return Version(candidate) == Version(computed)
    except InvalidVersion:
        return False


def verify_primary_wheels(artifact: Path, package: Package, computed: str) -> list[Path]:
    """Require the primary wheel's filename and embedded versions to agree.

    Args:
        artifact: Staging directory containing wheels to inspect.
        package: Primary distribution; unrelated dependency wheels are ignored.
        computed: Expected version in the filename, METADATA, and primary SPDX entry.

    Returns:
        Sorted paths of all successfully verified primary wheels.

    Raises:
        TaskError: No primary wheel exists, required metadata is missing/ambiguous,
            or the embedded identity/version differs from the requested build.
    """
    found = []
    for path in sorted(artifact.glob("*.whl")):
        name, version, _, _ = parse_wheel_filename(path.name)
        if name != package.name:
            continue
        if version != Version(computed):
            raise TaskError(
                f"Primary wheel filename version mismatch in {path.name}: "
                f"expected {computed!r}, found {str(version)!r}"
            )
        with zipfile.ZipFile(path) as wheel:
            dist_info = _dist_info_directory(wheel)
            metadata = f"{dist_info}/METADATA"
            sbom_name = f"{dist_info}/sboms/redhat.spdx.json"
            if wheel.namelist().count(metadata) != 1 or wheel.namelist().count(sbom_name) != 1:
                raise TaskError(
                    f"Primary wheel {path.name} must contain one METADATA "
                    "and one redhat.spdx.json: "
                    f"found {wheel.namelist().count(metadata)} METADATA entries and "
                    f"{wheel.namelist().count(sbom_name)} redhat.spdx.json entries"
                )
            headers = BytesParser().parsebytes(wheel.read(metadata))
            if (
                not _version_matches(headers.get("Version", ""), computed)
                or canonicalize_name(headers.get("Name", "")) != package.name
            ):
                raise TaskError(
                    f"Primary wheel METADATA identity/version mismatch in {path.name}: "
                    f"expected name {package.name!r}, found {headers.get('Name')!r}; "
                    f"expected version {computed!r}, found {headers.get('Version')!r}"
                )
            sbom = json.loads(wheel.read(sbom_name))
            root = _root_package_id(sbom)
            primary = [p for p in sbom.get("packages", []) if p.get("SPDXID") == root]
            if root is None or len(primary) != 1:
                raise TaskError(
                    "Primary wheel SBOM must describe exactly one existing package "
                    f"in {path.name}: "
                    f"described ID {root!r}, found {len(primary)} matching package entries"
                )
            if canonicalize_name(primary[0].get("name", "")) != package.name:
                raise TaskError(
                    f"Primary wheel SBOM package identity mismatch in {path.name} ({root}): "
                    f"expected {package.name!r}, found {primary[0].get('name')!r}"
                )
            if not _version_matches(primary[0].get("versionInfo", ""), computed):
                raise TaskError(
                    f"Primary wheel SBOM version mismatch in {path.name}: expected {computed!r}, "
                    f"found {primary[0].get('versionInfo')!r} in {root}"
                )
        found.append(path)
    if not found:
        raise TaskError(f"No primary wheel produced for {package.name}")
    return found


def extract_sbom(wheel: Path, target: Path) -> None:
    """Copy the unique primary SPDX document out of a verified wheel.

    Args:
        wheel: Wheel containing a redhat.spdx.json under its dist-info directory.
        target: Destination file; its parent directory must already exist.

    Raises:
        TaskError: The wheel does not contain exactly one primary SPDX document.
    """
    with zipfile.ZipFile(wheel) as archive:
        dist_info = _dist_info_directory(archive)
        member = f"{dist_info}/sboms/redhat.spdx.json"
        if archive.namelist().count(member) != 1:
            raise TaskError("Expected exactly one primary SBOM")
        target.write_bytes(archive.read(member))


def validate_ai_models(models: str) -> None:
    """Reject AI model lists that could change the structured attribution comment.

    The comment uses ``key=value; key=value`` fields, so a model value with ``;``,
    ``=``, or spaces could add or override a field (for example a forged
    ``lightwell:aiSource``). Only comma-separated IDs from a safe character set
    are allowed.

    Args:
        models: Comma-separated AI model IDs, or an empty string for no models.

    Raises:
        TaskError: The value is not empty and is not a list of safe model IDs.
    """
    if not AI_MODELS_PATTERN.fullmatch(models):
        raise TaskError(
            "AI_MODELS must be comma-separated model IDs using only "
            "letters, digits, and . _ : / @ + -"
        )


def annotate_ai_attribution(sbom: Path, models: str, now: datetime | None = None) -> None:
    """Append a document-level AI attribution annotation to an extracted SPDX 2.3 SBOM.

    The annotation is appended after any existing annotations, and the list is
    created when missing. The file is read with duplicate-key rejection and
    rewritten in place with two-space JSON indentation and a trailing newline.
    Only call this on the extracted copy; the embedded wheel SBOM must stay
    unchanged.

    Args:
        sbom: Extracted SPDX JSON document to modify in place.
        models: Comma-separated AI model IDs, recorded exactly as given. An empty
            string records an empty model list.
        now: Annotation timestamp, converted to UTC before formatting. A naive
            value is treated as local time. Defaults to the current UTC time.

    Raises:
        TaskError: The models value is unsafe, the document has a duplicate key,
            its top level is not a JSON object, or its annotations value exists
            but is not a list.
    """
    validate_ai_models(models)
    document = read_json(sbom)
    if not isinstance(document, dict):
        raise TaskError("SBOM top level must be a JSON object")
    annotations = document.get("annotations", [])
    if not isinstance(annotations, list):
        raise TaskError("SBOM annotations must be a list")
    if now is None:
        now = datetime.now(UTC)
    annotations.append(
        {
            "annotationType": "OTHER",
            "annotator": "Organization: Red Hat Lightwell",
            "annotationDate": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "comment": (
                "lightwell:aiAssisted=true; "
                f"lightwell:aiModels={models}; "
                "lightwell:aiSource=Red Hat Lightwell"
            ),
        }
    )
    document["annotations"] = annotations
    write_json(sbom, document)
