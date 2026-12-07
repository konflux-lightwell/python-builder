"""Cover upload-py-pulp: content-aware skipping, conflicts, replacement, and CLI wiring."""

import hashlib
import re
import stat
from pathlib import Path

import pytest
import yaml

from lightwell_python import cli
from lightwell_python.runtime import TaskError
from lightwell_python.tasks import upload

from .conftest import FakeRunner

REPO_HREF = "/api/pulp/d/api/v3/repositories/python/python/r/"
WHEEL = "demo-1.0+rhlw.1-1-py3-none-any.whl"
SDIST = "demo-1.0+rhlw.1.tar.gz"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakePulp:
    """Stateful Pulp stand-in: a repository holding one unit per filename."""

    def __init__(self, existing=None, distributions=None, task_state="completed"):
        self.units = {name: (f"/units/{name}/", sha) for name, sha in (existing or {}).items()}
        self.distributions = (
            [{"base_path": "dist", "base_url": "https://pulp.test/api/pypi/d/dist/"}]
            if distributions is None
            else distributions
        )
        self.task_state = task_state
        self.removed: list[str] = []
        self.version = 1

    def get(self, path, **params):
        if path == "repositories/python/python/":
            return {
                "results": [
                    {
                        "name": params["name"],
                        "pulp_href": REPO_HREF,
                        "latest_version_href": f"{REPO_HREF}versions/{self.version}/",
                    }
                ]
            }
        if path == "distributions/python/pypi/":
            assert params["repository"] == REPO_HREF
            return {"results": self.distributions}
        assert path == "content/python/packages/"
        unit = self.units.get(params["filename"])
        return {"results": [{"pulp_href": unit[0], "sha256": unit[1]}] if unit else []}

    def get_href(self, href):
        return {"state": self.task_state}

    def post(self, href, body):
        assert href == f"{REPO_HREF}modify/"
        for name, (unit_href, _) in list(self.units.items()):
            if unit_href in body["remove_content_units"]:
                self.removed.append(name)
                del self.units[name]
        return {"task": "/api/pulp/d/api/v3/tasks/t1/"}


@pytest.fixture
def files(tmp_path):
    directory = tmp_path / "files"
    directory.mkdir()
    for name, data in ((WHEEL, b"wheel"), (SDIST, b"sdist")):
        (directory / name).write_bytes(data)
        (directory / f"{name}.attestation").write_text("{}")
    return directory


def uploading_runner(pulp):
    """Return a runner whose 'pulp' call stores the local file's digest in the fake repo."""

    def pulp_cli(args, call):
        name = args[args.index("--relative-path") + 1]
        pulp.units[name] = (f"/units/new-{name}/", digest((call["cwd"] / name).read_bytes()))
        pulp.version += 1

    return FakeRunner(pulp_cli)


def invoke(files, pulp, tmp_path, *, runner=None, **kwargs):
    """Run the task against the fake repository."""
    runner = runner or uploading_runner(pulp)
    cli_config = tmp_path / "pulp.toml"
    cli_config.write_text("")
    outcome = upload.run(
        workdir=tmp_path / "work",
        results=tmp_path / "results",
        runner=runner,
        files_dir=files,
        api=pulp,
        repository="r",
        cli_config=cli_config,
        task_poll=0,
        **kwargs,
    )
    return outcome, runner


def uploads(runner):
    return [c[0][c[0].index("--relative-path") + 1] for c in runner.calls if c[0][0] == "pulp"]


def test_uploads_new_files_with_attestations(files, tmp_path):
    pulp = FakePulp()
    outcome, runner = invoke(files, pulp, tmp_path)
    assert sorted(outcome.uploaded) == sorted([WHEEL, SDIST])
    args, kwargs = next(c for c in runner.calls if WHEEL in c[0])
    assert args[:2] == ["pulp", "--config"]
    assert args[args.index("--repository") + 1] == REPO_HREF
    assert args[args.index("--attestation") + 1] == f"@{WHEEL}.attestation"
    assert kwargs["cwd"] == files


def test_identical_existing_content_is_skipped(files, tmp_path):
    pulp = FakePulp({WHEEL: digest(b"wheel"), SDIST: digest(b"sdist")})
    outcome, runner = invoke(files, pulp, tmp_path)
    assert sorted(outcome.skipped_identical) == sorted([WHEEL, SDIST])
    assert uploads(runner) == []


def test_different_content_under_same_filename_fails_without_changes(files, tmp_path):
    pulp = FakePulp({WHEEL: digest(b"old build"), SDIST: digest(b"sdist")})
    with pytest.raises(TaskError, match="1 content conflict"):
        invoke(files, pulp, tmp_path)
    assert pulp.removed == []
    assert pulp.units[WHEEL][1] == digest(b"old build")


def test_conflict_does_not_stop_remaining_files(files, tmp_path):
    pulp = FakePulp({WHEEL: digest(b"old build")})
    with pytest.raises(TaskError):
        invoke(files, pulp, tmp_path)
    assert SDIST in pulp.units  # the sdist was still processed and uploaded


def test_replace_removes_stale_content_then_uploads(files, tmp_path):
    pulp = FakePulp({WHEEL: digest(b"old build")})
    outcome, runner = invoke(files, pulp, tmp_path, on_mismatch="replace")
    assert pulp.removed == [WHEEL]
    assert outcome.replaced == [WHEEL]
    assert outcome.uploaded == [SDIST]
    assert pulp.units[WHEEL][1] == digest(b"wheel")


def test_replace_fails_when_the_removal_task_fails(files, tmp_path):
    pulp = FakePulp({WHEEL: digest(b"old build")}, task_state="failed")
    runner = uploading_runner(pulp)
    with pytest.raises(TaskError, match="1 upload"):
        invoke(files, pulp, tmp_path, runner=runner, on_mismatch="replace")
    assert WHEEL not in uploads(runner)


def test_upload_that_leaves_other_bytes_is_a_failure(files, tmp_path):
    pulp = FakePulp()

    def wrong_bytes(args, call):
        name = args[args.index("--relative-path") + 1]
        pulp.units[name] = (f"/units/{name}/", digest(b"someone else's bytes"))

    with pytest.raises(TaskError, match="2 upload"):
        invoke(files, pulp, tmp_path, runner=FakeRunner(wrong_bytes))


def test_upload_that_adds_nothing_is_a_failure(files, tmp_path):
    pulp = FakePulp()
    runner = FakeRunner(lambda args, call: None)
    with pytest.raises(TaskError, match="2 upload"):
        invoke(files, pulp, tmp_path, runner=runner)


def test_missing_attestation_fails_after_processing_the_rest(files, tmp_path):
    (files / f"{SDIST}.attestation").unlink()
    pulp = FakePulp()
    with pytest.raises(TaskError, match="1 file"):
        invoke(files, pulp, tmp_path)
    assert WHEEL in pulp.units
    assert SDIST not in pulp.units


def test_rejects_unknown_mismatch_mode(files, tmp_path):
    with pytest.raises(TaskError, match="on-content-mismatch"):
        invoke(files, FakePulp(), tmp_path, on_mismatch="force")


def test_missing_files_directory(tmp_path):
    with pytest.raises(TaskError, match="files directory"):
        invoke(tmp_path / "absent", FakePulp(), tmp_path)


@pytest.mark.parametrize(
    ("distributions", "base_path", "message"),
    [
        ([], "", "no Python distributions"),
        ([{"base_path": "x", "base_url": "https://p/x/"}], "dist", "not associated"),
        ([{"base_path": "dist", "base_url": ""}], "", "no base_url"),
    ],
)
def test_distribution_resolution_failures(files, tmp_path, distributions, base_path, message):
    with pytest.raises(TaskError, match=message):
        invoke(
            files,
            FakePulp(distributions=distributions),
            tmp_path,
            distribution_base_path=base_path,
        )


def test_read_credentials(tmp_path):
    (tmp_path / "username").write_text("user\n")
    (tmp_path / "password").write_text("pass\n")
    assert upload.read_credentials(tmp_path) == ("user", "pass")
    (tmp_path / "password").write_text("")
    with pytest.raises(TaskError, match="password"):
        upload.read_credentials(tmp_path)


def test_pulp_cli_config_is_private_and_removed():
    with upload.pulp_cli_config("https://pulp.test/", "/api/", "dom", 'us"er', "p\\w") as path:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        text = path.read_text()
        assert 'base_url = "https://pulp.test"' in text
        assert 'api_root = "/api/pulp/"' in text
        assert 'domain = "dom"' in text
        assert r'username = "us\"er"' in text
        assert r'password = "p\\w"' in text
    assert not path.exists()


# --- CLI and Tekton contract -------------------------------------------------

TASK = Path(__file__).resolve().parents[2] / "tekton/tasks/upload-py-pulp/0.2/upload-py-pulp.yaml"


def test_cli_dispatches_with_credentials_in_a_private_config(tmp_path, monkeypatch):
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "username").write_text("user")
    (secret / "password").write_text("pass")
    calls = []

    def fake_run(**kwargs):
        mode = stat.S_IMODE(kwargs["cli_config"].stat().st_mode)
        calls.append({**kwargs, "mode": mode, "config": kwargs["cli_config"].read_text()})

    monkeypatch.setattr(cli.upload, "run", fake_run)
    argv = [
        "--workdir", str(tmp_path / "w"),
        "--results-dir", str(tmp_path / "r"),
        "--ca-bundle", str(tmp_path / "missing"),
        "--files-dir", str(tmp_path / "files"),
        "--pulp-base-url", "https://pulp.test",
        "--pulp-domain", "d",
        "--pulp-repository", "r",
        "--pulp-secret", str(secret),
        "--on-content-mismatch", "replace",
    ]  # fmt: skip
    assert cli.execute("upload-py-pulp", argv) == 0
    (call,) = calls
    assert call["on_mismatch"] == "replace"
    assert call["repository"] == "r"
    assert call["api"].query_base == "/api/pulp/d/api/v3/"
    assert call["mode"] == 0o600
    assert 'password = "pass"' in call["config"]
    assert "pass" not in repr(call["api"])  # credentials stay out of logs/reprs
    assert not call["cli_config"].exists()
    assert "package" not in call


def test_cli_requires_an_https_pulp_url(tmp_path):
    secret = tmp_path / "secret"
    secret.mkdir()
    for name in ("username", "password"):
        (secret / name).write_text("x")
    argv = [
        "--workdir", str(tmp_path / "w"),
        "--files-dir", str(tmp_path),
        "--pulp-base-url", "http://pulp.test",
        "--pulp-domain", "d",
        "--pulp-repository", "r",
        "--pulp-secret", str(secret),
    ]  # fmt: skip
    assert cli.execute("upload-py-pulp", argv) == 1


def test_cli_rejects_unknown_mismatch_mode():
    with pytest.raises(SystemExit):
        cli.parser("upload-py-pulp").parse_args(
            ["--files-dir", "f", "--pulp-base-url", "u", "--pulp-domain", "d",
             "--pulp-repository", "r", "--on-content-mismatch", "force"]
        )  # fmt: skip


def test_tekton_task_matches_the_cli_contract(tmp_path, monkeypatch):
    task = yaml.safe_load(TASK.read_text())
    spec = task["spec"]
    params = {p["name"]: p.get("default", p["name"].lower()) for p in spec["params"]}
    assert params["ON_CONTENT_MISMATCH"] == "fail"
    assert all(step.get("onError", "stopAndFail") == "stopAndFail" for step in spec["steps"])
    assert all("script" not in step for step in spec["steps"])

    use, step = spec["steps"]
    assert use["args"][0] == "use"
    assert step["command"] == ["lightwell-upload-py-pulp"]
    assert step["image"] == "$(params.PYTHON_BUILDER_IMAGE)"

    secret = tmp_path / "secret"
    secret.mkdir()
    for name in ("username", "password"):
        (secret / name).write_text("x")
    params["PULP_BASE_URL"] = "https://pulp.test"
    args = [
        re.sub(r"\$\(params\.([^)]+)\)", lambda m: params[m[1]], arg)
        .replace("/var/workdir", str(tmp_path / "work"))
        .replace("/tekton/results", str(tmp_path / "results"))
        .replace("/etc/service-account-secret", str(secret))
        for arg in step["args"]
    ]
    calls = []
    monkeypatch.setattr(cli.upload, "run", lambda **kwargs: calls.append(kwargs))
    assert cli.execute("upload-py-pulp", args) == 0
    assert calls[0]["files_dir"] == (tmp_path / "work/files").resolve()
    assert calls[0]["on_mismatch"] == "fail"
    assert "ARTIFACT" not in " ".join(args)
    mounts = {m["mountPath"] for m in step["volumeMounts"]}
    assert "/etc/service-account-secret" in mounts
    assert {v["name"] for v in spec["volumes"]} >= {"service-account-secret", "workdir"}


# --- HTTP client ---------------------------------------------------------------


class _Response:
    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


def _http_error(code, body=b"nope"):
    import io
    import urllib.error

    return urllib.error.HTTPError("https://pulp.test/x", code, "err", {}, io.BytesIO(body))


def _api():
    return upload.HttpPulpApi(
        base_url="https://pulp.test",
        query_base="/api/pulp/d/api/v3/",
        credentials=upload.basic_auth("user", "secret"),
    )


def test_http_get_builds_url_and_sends_credentials(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout, context):
        seen["url"], seen["auth"] = request.full_url, request.get_header("Authorization")
        return _Response(b'{"results": []}')

    monkeypatch.setattr(upload.urllib.request, "urlopen", fake_urlopen)
    assert _api().get("content/python/packages/", filename="a b.whl") == {"results": []}
    assert seen["url"] == (
        "https://pulp.test/api/pulp/d/api/v3/content/python/packages/?filename=a+b.whl"
    )
    assert seen["auth"] == upload.basic_auth("user", "secret")
    assert "secret" not in repr(_api())


def test_http_get_retries_server_errors_then_succeeds(monkeypatch):
    outcomes = [_http_error(503), _http_error(502), _Response(b'{"ok": true}')]

    def fake_urlopen(request, timeout, context):
        result = outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(upload.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(upload.time, "sleep", lambda seconds: None)
    assert _api().get_href("/api/pulp/d/api/v3/tasks/t/") == {"ok": True}
    assert outcomes == []


def test_http_client_error_is_not_retried_and_hides_credentials(monkeypatch):
    calls = []

    def fake_urlopen(request, timeout, context):
        calls.append(request)
        raise _http_error(403, b"forbidden")

    monkeypatch.setattr(upload.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(TaskError, match="HTTP 403: forbidden") as raised:
        _api().get("repositories/python/python/")
    assert len(calls) == 1
    assert "secret" not in str(raised.value)


def test_http_post_is_never_retried(monkeypatch):
    calls = []

    def fake_urlopen(request, timeout, context):
        calls.append(request.data)
        raise _http_error(500)

    monkeypatch.setattr(upload.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(TaskError, match="HTTP 500"):
        _api().post("/repo/modify/", {"remove_content_units": ["/u/"]})
    assert calls == [b'{"remove_content_units": ["/u/"]}']


def test_http_connection_errors_exhaust_retries(monkeypatch):
    calls = []

    def fake_urlopen(request, timeout, context):
        calls.append(1)
        raise upload.urllib.error.URLError("refused")

    monkeypatch.setattr(upload.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(upload.time, "sleep", lambda seconds: None)
    with pytest.raises(TaskError, match="URLError"):
        _api().get("x/")
    assert len(calls) == 3


def test_repository_not_found(files, tmp_path):
    class NoRepo(FakePulp):
        def get(self, path, **params):
            return (
                {"results": []}
                if path == "repositories/python/python/"
                else super().get(path, **params)
            )

    with pytest.raises(TaskError, match="Could not find repository"):
        invoke(files, NoRepo(), tmp_path)


def test_modify_without_a_task_fails(files, tmp_path):
    class NoTask(FakePulp):
        def post(self, href, body):
            return {}

    with pytest.raises(TaskError, match="1 upload"):
        invoke(files, NoTask({WHEEL: digest(b"old")}), tmp_path, on_mismatch="replace")


def test_removal_task_that_never_completes_times_out(files, tmp_path):
    pulp = FakePulp({WHEEL: digest(b"old")}, task_state="running")
    with pytest.raises(TaskError, match="1 upload"):
        invoke(files, pulp, tmp_path, on_mismatch="replace", task_timeout=0)
