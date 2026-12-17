import urllib.error
import urllib.request

import pytest

from lightwell_python.runtime import Package, TaskError
from lightwell_python.sdist_index import serve_sdist_index


def test_serves_archive_unchanged_under_computed_version(tmp_path):
    archive = tmp_path / "demo-1.0.tar.gz"
    archive.write_bytes(b"sdist bytes")
    with serve_sdist_index(archive, Package("demo", "1.0"), "1.0+rhlw.1") as url:
        assert url.startswith("http://127.0.0.1:")
        root = urllib.request.urlopen(url).read().decode()
        page = urllib.request.urlopen(url + "demo/").read().decode()
        body = urllib.request.urlopen(url + "demo/demo-1.0%2Brhlw.1.tar.gz").read()
    assert 'href="demo/"' in root
    assert 'href="demo-1.0%2Brhlw.1.tar.gz"' in page
    assert "demo-1.0.tar.gz" not in page
    assert body == b"sdist bytes"


def test_keeps_zip_extension(tmp_path):
    archive = tmp_path / "demo-1.0.zip"
    archive.write_bytes(b"zip")
    with serve_sdist_index(archive, Package("demo", "1.0"), "1.0+rhlw.1") as url:
        assert "demo-1.0%2Brhlw.1.zip" in urllib.request.urlopen(url + "demo/").read().decode()


def test_stops_serving_on_exit(tmp_path):
    archive = tmp_path / "demo-1.0.tar.gz"
    archive.write_bytes(b"x")
    with serve_sdist_index(archive, Package("demo", "1.0"), "1.0+rhlw.1") as url:
        pass
    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen(url, timeout=2)


def test_stops_serving_when_body_raises(tmp_path):
    archive = tmp_path / "demo-1.0.tar.gz"
    archive.write_bytes(b"x")
    with (
        pytest.raises(RuntimeError),
        serve_sdist_index(archive, Package("demo", "1.0"), "1.0+rhlw.1") as url,
    ):
        raise RuntimeError("boom")
    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen(url, timeout=2)


@pytest.mark.parametrize("name", ["other-1.0.tar.gz", "demo-1.0.tar.bz2", "demo-2.0.tar.gz"])
def test_rejects_archive_that_does_not_match_package(tmp_path, name):
    archive = tmp_path / name
    archive.write_bytes(b"x")
    with (
        pytest.raises(TaskError, match="does not match"),
        serve_sdist_index(archive, Package("demo", "1.0"), "1.0+rhlw.1"),
    ):
        pass
