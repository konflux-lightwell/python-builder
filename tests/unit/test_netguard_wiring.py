"""Tests for the fromager netguard isolation redirect (LWLP-1290)."""

from __future__ import annotations

import importlib.util
import platform
import shutil
import subprocess
import sys
import tempfile
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
NETGUARD_DIR = REPO_ROOT / "netguard"
WIRING_MODULE = NETGUARD_DIR / "lightwell_netguard_isolation.py"
PTH_FILE = NETGUARD_DIR / "lightwell-netguard-isolation.pth"


def _load_wiring_module() -> tuple[types.ModuleType, types.ModuleType]:
    """Load the wiring module against a stub fromager.external_commands."""
    fromager = types.ModuleType("fromager")
    external_commands = types.ModuleType("fromager.external_commands")
    external_commands.NETWORK_ISOLATION = ["/unshare/upstream/wrapper.sh"]
    fromager.external_commands = external_commands
    sys.modules["fromager"] = fromager
    sys.modules["fromager.external_commands"] = external_commands
    try:
        spec = importlib.util.spec_from_file_location("lightwell_netguard_isolation", WIRING_MODULE)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module, external_commands
    finally:
        # Never leak the stub fromager modules into other tests; the stub
        # object itself stays alive for the caller's assertions.
        del sys.modules["fromager"]
        del sys.modules["fromager.external_commands"]


def test_wiring_redirects_network_isolation_to_netguard() -> None:
    """Importing the wiring module points fromager at the netguard binary."""
    _, stub = _load_wiring_module()
    assert stub.NETWORK_ISOLATION == ["/usr/local/libexec/netguard"]


def test_pth_file_imports_wiring_module() -> None:
    """The .pth entry imports the wiring module at interpreter startup."""
    content = PTH_FILE.read_text().strip()
    assert content == "import lightwell_netguard_isolation"


def test_netguard_source_pins_security_properties() -> None:
    """The filter must support both arch blocks and fail closed elsewhere."""
    source = (NETGUARD_DIR / "netguard.c").read_text()
    # x86_64 and aarch64 rule blocks must both be present: syscall numbers
    # differ per architecture, and an architecture without a block must be
    # killed rather than allowed to run unfiltered.
    assert "AUDIT_ARCH_X86_64" in source
    assert "AUDIT_ARCH_AARCH64" in source
    assert "SECCOMP_RET_KILL_PROCESS" in source
    # Address families are an allowlist: only AF_UNIX may pass.
    assert "AF_UNIX" in source
    assert "EAFNOSUPPORT" in source
    # The socket-bypass and parent-theft vectors must be closed.
    assert "io_uring_setup" in source
    assert "pidfd_getfd" in source
    assert "ptrace" in source
    assert "process_vm_readv" in source and "process_vm_writev" in source
    assert "process_madvise" in source
    # The x32 ABI must not slip past the number checks.
    assert "X32_ABI_MASK" in source


# Per-arch syscall numbers the filter must deny with EPERM, matching
# netguard.c. Keep in sync with the ARCH_BLOCK invocations there.
DENIED_SYSCALLS = {
    "x86_64": {
        "io_uring_setup": 425,
        "pidfd_getfd": 438,
        "ptrace": 101,
        "process_vm_readv": 310,
        "process_vm_writev": 311,
        "process_madvise": 440,
    },
    "aarch64": {
        "io_uring_setup": 425,
        "pidfd_getfd": 438,
        "ptrace": 117,
        "process_vm_readv": 270,
        "process_vm_writev": 271,
        "process_madvise": 440,
    },
}


@pytest.mark.skipif(
    platform.system() != "Linux"
    or platform.machine() not in DENIED_SYSCALLS
    or shutil.which("gcc") is None,
    reason="behavior test needs Linux (x86_64 or aarch64) with gcc (seccomp audit arch must match)",
)
def test_netguard_binary_enforces_denials() -> None:
    """Compile netguard and verify its actual kernel-level behavior.

    Guards against jump-offset or syscall-number regressions that the
    source-level assertions above cannot catch.
    """
    with tempfile.TemporaryDirectory() as workdir:
        binary = Path(workdir) / "netguard"
        compile_result = subprocess.run(
            ["gcc", "-O2", "-o", str(binary), str(NETGUARD_DIR / "netguard.c")],
            capture_output=True,
            text=True,
        )
        assert compile_result.returncode == 0, compile_result.stderr

        def wrapped(code: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [str(binary), sys.executable, "-c", code],
                capture_output=True,
                text=True,
                timeout=60,
            )

        # Network socket creation is denied with EAFNOSUPPORT.
        for family in ("AF_INET", "AF_INET6"):
            result = wrapped(f"import socket; socket.socket(socket.{family}, socket.SOCK_STREAM)")
            assert result.returncode != 0, f"{family} socket was created"
            assert "Errno 97" in result.stderr, result.stderr

        # Unix sockets keep working.
        result = wrapped(
            "import socket; a, b = socket.socketpair(socket.AF_UNIX, "
            "socket.SOCK_STREAM); a.send(b'x'); assert b.recv(1) == b'x'"
        )
        assert result.returncode == 0, result.stderr

        # io_uring_setup, pidfd_getfd, ptrace, process_vm_* and
        # process_madvise are denied with EPERM (per-arch numbers).
        machine = platform.machine()
        if machine == "AMD64":
            machine = "x86_64"
        for name, nr in DENIED_SYSCALLS[machine].items():
            result = wrapped(
                "import ctypes, errno; "
                "libc = ctypes.CDLL(None, use_errno=True); "
                f"rc = libc.syscall({nr}, 0, 0, 0, 0); "
                "err = ctypes.get_errno(); "
                "raise SystemExit(0 if rc == -1 and err == errno.EPERM else "
                "f'denial missing: rc={rc} errno={err}')"
            )
            assert result.returncode == 0, f"{name}: {result.stderr or result.stdout}"

        # The x32 ABI (nr | 0x40000000) must not create a socket. The
        # filter's verdict for x32 is KILL_PROCESS, so the wrapped process
        # dies from SIGSYS rather than returning an errno; any nonzero
        # exit means no socket was created.
        result = wrapped(
            "import ctypes; "
            "libc = ctypes.CDLL(None, use_errno=True); "
            "rc = libc.syscall(0x40000000 | 41, 2, 1, 0); "
            "raise SystemExit(0 if rc == -1 else 1)"
        )
        assert result.returncode != 0, "x32 socket was created"
