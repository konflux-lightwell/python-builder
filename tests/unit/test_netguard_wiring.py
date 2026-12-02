"""Tests for the fromager netguard isolation redirect (LWLP-1290)."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
NETGUARD_DIR = REPO_ROOT / "netguard"
WIRING_MODULE = NETGUARD_DIR / "lightwell_netguard_isolation.py"
PTH_FILE = NETGUARD_DIR / "lightwell-netguard-isolation.pth"


def _load_wiring_module() -> types.ModuleType:
    """Load the wiring module against a stub fromager.external_commands."""
    fromager = types.ModuleType("fromager")
    external_commands = types.ModuleType("fromager.external_commands")
    external_commands.NETWORK_ISOLATION = ["/unshare/upstream/wrapper.sh"]
    fromager.external_commands = external_commands
    sys.modules.setdefault("fromager", fromager)
    sys.modules["fromager.external_commands"] = external_commands
    try:
        spec = importlib.util.spec_from_file_location("lightwell_netguard_isolation", WIRING_MODULE)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        del sys.modules["fromager.external_commands"]


def test_wiring_redirects_network_isolation_to_netguard() -> None:
    """Importing the wiring module points fromager at the netguard binary."""
    _load_wiring_module()
    fromager = sys.modules["fromager"]
    assert fromager.external_commands.NETWORK_ISOLATION == ["/usr/local/libexec/netguard"]


def test_pth_file_imports_wiring_module() -> None:
    """The .pth entry imports the wiring module at interpreter startup."""
    content = PTH_FILE.read_text().strip()
    assert content == "import lightwell_netguard_isolation"


def test_netguard_source_dies_on_unsupported_architecture() -> None:
    """The seccomp filter rejects anything but x86_64 (audit architecture)."""
    source = (NETGUARD_DIR / "netguard.c").read_text()
    # A wrong-architecture process must be killed, not allowed through.
    assert "AUDIT_ARCH_X86_64" in source
    assert "SECCOMP_RET_KILL_PROCESS" in source
    # Inet and inet6 socket creation must be denied with EAFNOSUPPORT.
    assert "AF_INET" in source and "AF_INET6" in source
    assert "EAFNOSUPPORT" in source


def test_netguard_source_blocks_io_uring() -> None:
    """io_uring can create sockets without socket(), bypassing the filter."""
    source = (NETGUARD_DIR / "netguard.c").read_text()
    assert "__NR_io_uring_setup" in source
    assert "EPERM" in source
