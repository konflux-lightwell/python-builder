"""Publish signed Python distributions and their attestations to a Pulp repository."""

from __future__ import annotations

import base64
import json
import logging
import os
import ssl
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from lightwell_python.runtime import Runner, TaskError, log_stage, sha256

LOG = logging.getLogger(__name__)

ON_MISMATCH_CHOICES = ("fail", "replace")
_HTTP_ATTEMPTS = 3


class PulpApi(Protocol):
    """The Pulp REST operations the upload task needs."""

    def get(self, path: str, **params: str) -> Any:
        """Return the decoded JSON body of a GET below the domain API root."""

    def get_href(self, href: str) -> Any:
        """Return the decoded JSON body of a GET of an absolute Pulp href."""

    def post(self, href: str, body: dict[str, Any]) -> Any:
        """Return the decoded JSON body of a JSON POST to an absolute Pulp href."""


@dataclass
class HttpPulpApi:
    """Pulp REST client using basic authentication and bounded retries.

    Attributes:
        base_url: Pulp server URL without a trailing slash.
        query_base: Path prefix of the domain's ``api/v3/`` endpoints.
        credentials: Basic-auth header value. Never logged or placed in errors.
        timeout: Per-request timeout in seconds.
        context: TLS context carrying any internal CA trust.
    """

    base_url: str
    query_base: str
    credentials: str = field(repr=False)
    timeout: float = 30
    context: ssl.SSLContext | None = None

    def _request(self, url: str, data: bytes | None = None) -> Any:
        request = urllib.request.Request(  # noqa: S310 - scheme validated by caller
            url,
            data=data,
            headers={
                "Authorization": self.credentials,
                "Accept": "application/json",
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        for attempt in range(_HTTP_ATTEMPTS):
            try:
                with urllib.request.urlopen(  # noqa: S310
                    request, timeout=self.timeout, context=self.context
                ) as response:
                    return json.loads(response.read() or b"null")
            except urllib.error.HTTPError as exc:
                # Retry only server-side failures of idempotent reads.
                if data is None and exc.code >= 500 and attempt + 1 < _HTTP_ATTEMPTS:
                    time.sleep(2**attempt)
                    continue
                detail = exc.read().decode("utf-8", "replace")[:500]
                raise TaskError(f"Pulp request failed: HTTP {exc.code}: {detail}") from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                if data is None and attempt + 1 < _HTTP_ATTEMPTS:
                    time.sleep(2**attempt)
                    continue
                raise TaskError(f"Pulp request failed: {type(exc).__name__}") from exc
        raise AssertionError("unreachable")  # pragma: no cover

    def get(self, path: str, **params: str) -> Any:
        """Return the decoded JSON body of a GET below the domain API root."""
        query = "?" + urllib.parse.urlencode(params) if params else ""
        return self._request(f"{self.base_url}{self.query_base}{path}{query}")

    def get_href(self, href: str) -> Any:
        """Return the decoded JSON body of a GET of an absolute Pulp href."""
        return self._request(f"{self.base_url}{href}")

    def post(self, href: str, body: dict[str, Any]) -> Any:
        """Return the decoded JSON body of a JSON POST to an absolute Pulp href."""
        return self._request(f"{self.base_url}{href}", json.dumps(body).encode())


def read_credentials(secret: Path) -> tuple[str, str]:
    """Read Pulp service-account credentials from a mounted secret directory.

    Args:
        secret: Directory holding non-empty ``username`` and ``password`` files.

    Returns:
        The username and password.

    Raises:
        TaskError: A credential file is missing or empty.
    """
    values = []
    for name in ("username", "password"):
        path = secret / name
        value = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
        if not value:
            raise TaskError(f"Pulp credential is missing or empty: {name}")
        values.append(value)
    return values[0], values[1]


def _toml(value: str) -> str:
    """Escape a value for a TOML basic string."""
    return json.dumps(value)


@contextmanager
def pulp_cli_config(
    base_url: str, api_root: str, domain: str, username: str, password: str
) -> Generator[Path, None, None]:
    """Write a private pulp-cli configuration that is removed on exit.

    Args:
        base_url: Pulp server URL.
        api_root: API root, for example ``/api/``.
        domain: Pulp domain.
        username: Service-account user.
        password: Service-account password.

    Yields:
        Path of a 0600 configuration file. Credentials never reach argv or logs.
    """
    cli_root = api_root.rstrip("/") + "/pulp/"
    descriptor, name = tempfile.mkstemp(prefix="pulp-cli-", suffix=".toml")
    path = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(
                "[cli]\n"
                f"base_url = {_toml(base_url.rstrip('/'))}\n"
                f"api_root = {_toml(cli_root)}\n"
                f"domain = {_toml(domain)}\n"
                f"username = {_toml(username)}\n"
                f"password = {_toml(password)}\n"
            )
        yield path
    finally:
        path.unlink(missing_ok=True)


def basic_auth(username: str, password: str) -> str:
    """Return an HTTP basic-authentication header value."""
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


@dataclass
class Outcome:
    """Per-file results reported in the task summary."""

    uploaded: list[str] = field(default_factory=list)
    replaced: list[str] = field(default_factory=list)
    skipped_identical: list[str] = field(default_factory=list)
    skipped_no_attestation: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def _content(api: PulpApi, filename: str, version: str) -> list[dict[str, str]]:
    """List the content units named ``filename`` in a repository version."""
    found = api.get("content/python/packages/", filename=filename, repository_version=version)
    return [{"pulp_href": unit["pulp_href"], "sha256": unit["sha256"]} for unit in found["results"]]


def _repository(api: PulpApi, name: str) -> dict[str, str]:
    """Return the named repository's href and latest version href."""
    for repo in api.get("repositories/python/python/", name=name)["results"]:
        if repo["name"] == name and repo.get("pulp_href") and repo.get("latest_version_href"):
            return {"href": repo["pulp_href"], "version": repo["latest_version_href"]}
    raise TaskError(f"Could not find repository {name!r} in Pulp")


def _index_urls(api: PulpApi, repository_href: str, base_path: str) -> list[str]:
    """Resolve the simple index URLs of the repository's Python distributions."""
    distributions = api.get("distributions/python/pypi/", repository=repository_href)["results"]
    if not distributions:
        raise TaskError("Repository has no Python distributions")
    if base_path:
        distributions = [d for d in distributions if d.get("base_path") == base_path]
        if not distributions:
            raise TaskError(f"Distribution {base_path!r} is not associated with the repository")
    urls = []
    for distribution in distributions:
        if not distribution.get("base_url"):
            raise TaskError("A distribution has no base_url")
        urls.append(distribution["base_url"].rstrip("/") + "/simple/")
    return sorted(urls)


def _wait_for_task(api: PulpApi, task_href: str, *, timeout: float, poll: float) -> None:
    """Block until a Pulp task completes; fail on error, cancellation, or timeout."""
    waited = 0.0
    while True:
        state = api.get_href(task_href)["state"]
        if state == "completed":
            return
        if state in {"failed", "canceled"}:
            raise TaskError(f"Pulp task {state}: {task_href}")
        if poll <= 0 or waited >= timeout:
            raise TaskError(f"Timed out waiting for Pulp task: {task_href}")
        time.sleep(poll)
        waited += poll


def _remove_units(
    api: PulpApi, repository_href: str, hrefs: list[str], *, timeout: float, poll: float
) -> None:
    """Remove content units from a repository and wait for the resulting task."""
    response = api.post(f"{repository_href}modify/", {"remove_content_units": hrefs})
    task = (response or {}).get("task")
    if not task:
        raise TaskError("Repository modify did not return a task")
    _wait_for_task(api, task, timeout=timeout, poll=poll)


def run(
    *,
    workdir: Path,
    results: Path,
    runner: Runner,
    files_dir: Path,
    api: PulpApi,
    repository: str,
    cli_config: Path,
    distribution_base_path: str = "",
    on_mismatch: str = "fail",
    task_timeout: float = 300,
    task_poll: float = 5,
) -> Outcome:
    """Upload each distribution that is not already published with identical content.

    A filename already present in the repository is skipped only when the existing
    content has the same SHA-256; this keeps re-publication idempotent. A different
    digest under the same filename is never skipped silently: ``fail`` reports a
    conflict and fails the task, ``replace`` removes the stale unit first. After
    every upload the repository is re-read and must hold exactly the local bytes.

    Args:
        workdir: Scratch directory (unused; kept for the common task signature).
        results: Tekton results mount (unused; the task emits no results).
        runner: Adapter that executes ``pulp``.
        files_dir: Restored directory of ``*.whl``/``*.tar.gz`` with ``.attestation`` files.
        api: Pulp REST client for lookups and repository modification.
        repository: Pulp Python repository name.
        cli_config: Private pulp-cli configuration file.
        distribution_base_path: Restrict reported index URLs to this distribution.
        on_mismatch: ``fail`` or ``replace`` for a same-name, different-content file.
        task_timeout: Seconds to wait for a repository-modify task.
        task_poll: Seconds between task polls.

    Returns:
        The per-file outcome, when no file failed, conflicted or lacked attestation.

    Raises:
        TaskError: Invalid inputs, lookup failures, or any failed/conflicting/
            unattested file. Failures are raised only after every file is processed.
    """
    del workdir, results
    if on_mismatch not in ON_MISMATCH_CHOICES:
        raise TaskError(f"on-content-mismatch must be one of {ON_MISMATCH_CHOICES}")
    if not files_dir.is_dir():
        raise TaskError("files directory is missing")

    repo = _repository(api, repository)
    indexes = _index_urls(api, repo["href"], distribution_base_path)
    outcome = Outcome()
    version = repo["version"]

    for path in sorted([*files_dir.glob("*.whl"), *files_dir.glob("*.tar.gz")]):
        name = path.name
        attestation = files_dir / f"{name}.attestation"
        if not attestation.is_file():
            LOG.error("Skipping %s - attestation file missing", name)
            outcome.skipped_no_attestation.append(name)
            continue

        local = sha256(path)
        existing = _content(api, name, version)
        replacing = False
        if existing:
            if any(unit["sha256"] == local for unit in existing):
                LOG.info("Skipping %s - identical content already in Pulp (%s)", name, local)
                outcome.skipped_identical.append(name)
                continue
            LOG.error(
                "%s already exists in Pulp with DIFFERENT content: local %s, remote %s",
                name,
                local,
                ", ".join(unit["sha256"] for unit in existing),
            )
            if on_mismatch != "replace":
                outcome.conflicts.append(name)
                continue
            LOG.warning("on-content-mismatch=replace: removing existing %s first", name)
            try:
                _remove_units(
                    api,
                    repo["href"],
                    [unit["pulp_href"] for unit in existing],
                    timeout=task_timeout,
                    poll=task_poll,
                )
            except TaskError as exc:
                LOG.error("Failed to remove existing content for %s: %s", name, exc)
                outcome.failed.append(name)
                continue
            replacing = True

        try:
            with log_stage(f"Upload {name}"):
                runner.run(
                    [
                        "pulp",
                        "--config",
                        cli_config,
                        "python",
                        "content",
                        "create",
                        "--relative-path",
                        name,
                        "--file",
                        name,
                        "--repository",
                        repo["href"],
                        "--attestation",
                        f"@{name}.attestation",
                    ],
                    cwd=files_dir,
                )
            version = _repository(api, repository)["version"]
            published = _content(api, name, version)
        except TaskError as exc:
            LOG.error("Failed to upload %s: %s", name, exc)
            outcome.failed.append(name)
            continue
        if len(published) != 1 or published[0]["sha256"] != local:
            LOG.error("%s does not match the local sha256 %s in Pulp after upload", name, local)
            outcome.failed.append(name)
            continue
        LOG.info("Uploaded %s with attestation (sha256 %s)", name, local)
        (outcome.replaced if replacing else outcome.uploaded).append(name)

    _log_summary(outcome, indexes)
    if outcome.failed or outcome.conflicts or outcome.skipped_no_attestation:
        raise TaskError(
            f"{len(outcome.failed)} upload(s) failed, {len(outcome.conflicts)} content "
            f"conflict(s), {len(outcome.skipped_no_attestation)} file(s) missing attestation"
        )
    return outcome


def _log_summary(outcome: Outcome, indexes: list[str]) -> None:
    """Log every file category so a green run is auditable."""
    sections = (
        ("Uploaded", outcome.uploaded),
        ("Replaced - different content under the same filename", outcome.replaced),
        ("Skipped - already in Pulp with identical content", outcome.skipped_identical),
        ("Skipped - missing attestation", outcome.skipped_no_attestation),
        ("Conflict - same filename, different content", outcome.conflicts),
        ("Failed", outcome.failed),
    )
    for title, names in sections:
        LOG.info("%s (%d): %s", title, len(names), ", ".join(names) or "-")
    LOG.info("Index URL(s): %s", ", ".join(indexes))
