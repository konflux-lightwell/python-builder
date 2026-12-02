"""Drift check: Containerfile COPY sources must be covered by build triggers.

The python-builder and python-builder-cli PipelineRuns use explicit CEL
``pathChanged()`` triggers (see ``.tekton/python-builder*.yaml``). With
explicit path filters, a newly added ``COPY`` in a Containerfile whose source
is not in the CEL list means the image silently stops rebuilding on changes
to that input. This test fails CI on the same PR that introduces the drift:
parse the ``COPY`` statements of each Containerfile, parse the CEL path globs
of the matching PipelineRuns, and require every COPY source to be covered.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]

# Component -> (Containerfile, [PipelineRun files])
IMAGES = {
    "python-builder": (
        "Containerfile",
        [
            ".tekton/python-builder-pull-request.yaml",
            ".tekton/python-builder-push.yaml",
        ],
    ),
    "python-builder-cli": (
        "Containerfile.cli",
        [
            ".tekton/python-builder-cli-pull-request.yaml",
            ".tekton/python-builder-cli-push.yaml",
        ],
    ),
}

CEL_ANNOTATION = "pipelinesascode.tekton.dev/on-cel-expression"
COPY_LINE = re.compile(r"^COPY\s+(.*)$")
ADD_LINE = re.compile(r"^ADD\s")


def copy_sources(containerfile: Path) -> set[str]:
    """Extract repository paths consumed by COPY (ignoring stage copies)."""
    # Join backslash line continuations and drop comments first, so a
    # multi-line COPY is seen as one statement.
    text = containerfile.read_text()
    text = re.sub(r"\\\n\s*", " ", text)
    lines = [
        line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")
    ]

    sources: set[str] = set()
    for line in lines:
        stripped = line.strip()
        if ADD_LINE.match(stripped):
            raise AssertionError(
                f"ADD statement in {containerfile}: extend the drift-check parser to cover it"
            )
        match = COPY_LINE.match(stripped)
        if match is None:
            continue
        # JSON-array form: COPY ["src", ..., "dest"]
        raw = match.group(1).strip()
        if raw.startswith("["):
            try:
                tokens = json.loads(raw)
            except json.JSONDecodeError as error:  # pragma: no cover - defensive
                raise AssertionError(f"unparseable COPY in {containerfile}: {line}") from error
        else:
            tokens = raw.split()
            # COPY --from=<stage> copies between image stages, not from the
            # repository; skip those statements entirely.
            if any(t.startswith("--from=") for t in tokens):
                continue
        # Strip flag arguments (--chmod, --chown, ...): their values are
        # not sources. Any flag other than --from= is unexpected here (the
        # --from= statements were skipped above); fail loudly so the parser
        # is extended rather than silently missing sources.
        for flag in (t for t in tokens if t.startswith("--")):
            raise AssertionError(
                f"unexpected COPY flag {flag!r} in {containerfile}: "
                "extend the drift-check parser for it"
            )
        tokens = [t for t in tokens if not t.startswith("--")]
        if len(tokens) < 2:
            continue
        # The final token is the destination; everything before it is a
        # source relative to the build context (the repository root).
        sources.update(tokens[:-1])
    return sources


def cel_expression(pipelinerun: Path) -> str:
    """Read the CEL expression from the PipelineRun's annotations.

    Parsed as YAML rather than matched as text so folded (``>-``) scalar
    annotations, used for readability, are read identically.
    """
    doc = yaml.safe_load(pipelinerun.read_text())
    expression = doc["metadata"]["annotations"].get(CEL_ANNOTATION)
    assert expression, f"no {CEL_ANNOTATION} in {pipelinerun}"
    return expression


def cel_globs(pipelinerun: Path) -> set[str]:
    """Extract the pathChanged() glob arguments from the CEL expression."""
    return set(re.findall(r'"([^"]+)"\.pathChanged\(\)', cel_expression(pipelinerun)))


def covers(glob: str, source: str) -> bool:
    """Whether a CEL path glob covers a COPY source path.

    Deliberately stricter than (or equal to) the real trigger matching:
    ``dir/***`` covers the directory and everything below it (recursively,
    the convention the task components already use); a plain ``*`` matches
    within a single path segment only. If the real matcher is more
    permissive, the check may flag a source the trigger would cover --
    a false alarm, never a silent miss.
    """
    if glob.endswith("/***"):
        base = glob[: -len("/***")]
        return source == base or source.startswith(base + "/")
    # Translate to an anchored regex: * stays within one segment, ** and ***
    # span separators.
    pattern = ""
    i = 0
    while i < len(glob):
        if glob[i : i + 3] == "***" or glob[i : i + 2] == "**":
            pattern += ".*"
            i += 3 if glob[i : i + 3] == "***" else 2
            continue
        if glob[i] == "*":
            pattern += "[^/]*"
            i += 1
            continue
        pattern += re.escape(glob[i])
        i += 1
    return re.fullmatch(pattern, source) is not None


@pytest.mark.parametrize(
    ("glob", "source", "expected"),
    [
        # Recursive directory globs cover the directory and everything below.
        ("tests/***", "tests", True),
        ("tests/***", "tests/unit/foo.py", True),
        ("tests/***", "testsuite/x", False),
        # Single-star globs stay within one path segment (non-recursive).
        ("scripts/*", "scripts/tool.sh", True),
        ("scripts/*", "scripts/sub/tool.sh", False),
        ("requirements*.txt", "requirements-dev.txt", True),
        ("requirements*.txt", "sub/requirements.txt", False),
        # Exact paths match only themselves.
        ("Containerfile", "Containerfile", True),
        ("Containerfile", "Containerfile.cli", False),
        # Mid-glob ** spans separators.
        ("a/**/b", "a/x/y/b", True),
        ("a/**/b", "a/b", False),
    ],
)
def test_covers_semantics(glob: str, source: str, expected: bool) -> None:
    """Pin the glob semantics the drift check relies on."""
    assert covers(glob, source) is expected


@pytest.mark.parametrize("image", sorted(IMAGES))
def test_copy_sources_are_covered_by_build_triggers(image: str) -> None:
    """Every COPY source must be covered by a pathChanged() trigger."""
    containerfile_name, run_names = IMAGES[image]
    containerfile = REPO_ROOT / containerfile_name
    sources = copy_sources(containerfile)
    assert sources, f"no COPY sources parsed from {containerfile_name}"

    for run_name in run_names:
        run = REPO_ROOT / run_name
        globs = cel_globs(run)
        assert globs, f"no pathChanged() globs in {run_name}"
        uncovered = {source for source in sources if not any(covers(g, source) for g in globs)}
        assert not uncovered, (
            f"{containerfile_name} COPY sources not covered by the build "
            f"triggers in {run_name}: {sorted(uncovered)}. Add them to the "
            "on-cel-expression pathChanged() list (or a covering directory "
            "glob), or the image will not rebuild when they change."
        )


def test_pull_request_events_use_underscore_form() -> None:
    """PaC sets event to "pull_request" (underscore); a hyphen makes the
    whole expression permanently false, so PRs never build. The drift
    check cannot see this because it only reads pathChanged() arguments.
    """
    for f in (REPO_ROOT / ".tekton").glob("*-pull-request.yaml"):
        expression = cel_expression(f)
        assert 'event == "pull_request"' in expression, (
            f'{f.name}: event must be "pull_request" (underscore), or the expression never matches'
        )
    for f in (REPO_ROOT / ".tekton").glob("*-push.yaml"):
        expression = cel_expression(f)
        assert 'event == "push"' in expression, f'{f.name}: event must be "push"'


def test_pipelineruns_are_valid_yaml() -> None:
    """All PipelineRun files parse and reference existing local Pipelines."""
    pipelines = set()
    for f in (REPO_ROOT / ".tekton").glob("*.yaml"):
        for doc in yaml.safe_load_all(f.read_text()):
            if doc and doc.get("kind") == "Pipeline":
                pipelines.add(doc["metadata"]["name"])
    assert pipelines, "no local Pipelines found"
    for f in (REPO_ROOT / ".tekton").glob("*.yaml"):
        for doc in yaml.safe_load_all(f.read_text()):
            if doc and doc.get("kind") == "PipelineRun":
                ref = doc["spec"]["pipelineRef"]["name"]
                assert ref in pipelines, f"{f.name}: unknown pipeline {ref}"
