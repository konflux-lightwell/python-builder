"""Serve one staged sdist from a localhost-only PEP 503 index.

Fromager resolves the version it builds against an index before it consults any
wheel cache. Resolving the upstream version lets a cached upstream wheel stand in
for a remediated build, so remediated primaries resolve their computed version
(``1.0+rhlw.1``) from this index instead. No upstream index lists that version, so
no cached upstream wheel can match it.
"""

from __future__ import annotations

import functools
import logging
import shutil
import tempfile
import threading
from collections.abc import Generator
from contextlib import contextmanager
from html import escape
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

from lightwell_python.archives import SDIST_EXTENSIONS
from lightwell_python.runtime import Package, TaskError

LOG = logging.getLogger(__name__)


class _Handler(SimpleHTTPRequestHandler):
    """Read-only static handler that routes request logging to the task logger."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        LOG.debug("sdist index: " + format, *args)


def _page(links: list[str]) -> str:
    anchors = "".join(f'<a href="{quote(name)}">{escape(name)}</a>\n' for name in links)
    return f"<!DOCTYPE html>\n<html><body>\n{anchors}</body></html>\n"


@contextmanager
def serve_sdist_index(archive: Path, package: Package, computed: str) -> Generator[str, None, None]:
    """Serve ``archive`` as ``<name>-<computed>`` on a loopback-only simple index.

    Args:
        archive: Staged sdist named ``<name>-<upstream version><extension>``. Its
            bytes are served unchanged.
        package: Canonical distribution name and upstream version.
        computed: Full build version the archive is published under.

    Yields:
        The index base URL, suitable for a Fromager ``pypi-sdist`` ``index_url``.
        The server binds to 127.0.0.1 on an OS-assigned port and stops on exit.

    Raises:
        TaskError: The archive name does not match the package or is not an sdist.
    """
    stem = f"{package.name}-{package.version}"
    extension = archive.name[len(stem) :]
    if not archive.name.startswith(stem) or extension not in SDIST_EXTENSIONS:
        raise TaskError(f"Staged sdist {archive.name} does not match {package.requirement}")
    filename = f"{package.name}-{computed}{extension}"
    with tempfile.TemporaryDirectory(prefix="lightwell-sdist-index-") as directory:
        root = Path(directory)
        project = root / "simple" / package.name
        project.mkdir(parents=True)
        shutil.copyfile(archive, project / filename)
        (project / "index.html").write_text(_page([filename]), encoding="utf-8")
        (root / "simple" / "index.html").write_text(_page([f"{package.name}/"]), encoding="utf-8")
        server = ThreadingHTTPServer(
            ("127.0.0.1", 0), functools.partial(_Handler, directory=str(root))
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/simple/"
            LOG.info("Serving staged sdist %s as %s at %s", archive.name, filename, url)
            yield url
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
