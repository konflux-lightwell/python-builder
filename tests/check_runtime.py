"""Check the installed builder tools without network access or registry writes.

Run this with the task interpreter, /opt/lightwell/bin/python. The
Containerfile.cli runs it after assembly so missing tools, plugins, shared libraries,
or CLI options fail the image build before the image can be used by Tekton.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

CLI_COMMANDS = (
    "lightwell-source-to-sdist",
    "lightwell-build-wheels",
    "lightwell-build-sdist",
)


def run(command: list[str], required_options: tuple[str, ...] = ()) -> None:
    """Execute a local probe and verify options used by the task package.

    Args:
        command: Argument vector for a help or version probe.
        required_options: CLI flags that must occur in its output.

    Raises:
        RuntimeError: An executable or required option is missing, or a probe fails.
        subprocess.TimeoutExpired: The command does not finish within one minute.
    """
    if shutil.which(command[0]) is None:
        raise RuntimeError(f"Required executable is missing from PATH: {command[0]}")
    try:
        result = subprocess.run(
            command,
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=60,
        )
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"Probe failed: {' '.join(command)}\n{error.stdout}") from error
    for option in required_options:
        if option not in result.stdout:
            raise RuntimeError(f"{' '.join(command)} does not expose required option {option}")
    print(f"OK: {' '.join(command)}", flush=True)


def main() -> None:
    """Verify task dependencies and native builder tools."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("builder", "plugins"), required=True)
    args = parser.parse_args()

    if args.profile == "plugins":
        check_fromager_plugins()
        return

    for distribution in ("lightwell-python", "packaging", "PyYAML"):
        print(f"{distribution}=={importlib.metadata.version(distribution)}", flush=True)

    for command in CLI_COMMANDS:
        run([command, "--help"])

    common_probes = (
        (["git", "--version"], ()),
        (["oras", "push", "--help"], ("--export-manifest", "--registry-config")),
        (["oras", "tag", "--help"], ("--registry-config",)),
    )
    for command, options in common_probes:
        run(command, options)

    check_registry_auth()
    check_builder()
    check_network_isolation()
    check_adversarial_build()

    for parent in (Path.cwd(), Path.home()):
        with tempfile.TemporaryDirectory(dir=parent, prefix="builder-smoke-") as directory:
            Path(directory, "write-check").write_text("ok\n")
    print(f"{args.profile} runtime checks passed as UID {os.getuid()}", flush=True)


def check_registry_auth() -> None:
    """Exercise select-oci-auth with synthetic credentials without contacting a registry."""
    with tempfile.TemporaryDirectory(prefix="builder-auth-smoke-") as directory:
        auth = Path(directory) / ".docker/config.json"
        auth.parent.mkdir()
        auth.write_text(json.dumps({"auths": {"registry.test/team": {"auth": "smoke-only"}}}))
        # The pinned helper reads ~/.docker/config.json. Isolate the child process
        # from developer credentials, including versions that support env overrides.
        environment = dict(os.environ) | {
            "HOME": directory,
            "AUTHFILE": str(auth),
            "DOCKER_CONFIG": str(auth.parent),
        }
        try:
            result = subprocess.run(
                ["select-oci-auth", "registry.test/team/image:tag"],
                env=environment,
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            )
        except subprocess.CalledProcessError as error:
            # This probe uses only synthetic credentials, so stderr is safe to show.
            raise RuntimeError(
                f"select-oci-auth smoke check failed (exit {error.returncode}): {error.stderr}"
            ) from error
        expected = {"auths": {"registry.test": {"auth": "smoke-only"}}}
        if json.loads(result.stdout) != expected:
            raise RuntimeError("select-oci-auth did not select the repository credential")
    print("OK: select-oci-auth credential selection", flush=True)


def check_network_isolation() -> None:
    """Verify wheel builds are isolated from the network by netguard.

    Fromager's upstream isolation uses unshare(1) network namespaces, which
    the Konflux restricted SCC (seccompProfile RuntimeDefault) blocks, so it
    can never engage in the tenant. The task image redirects fromager's
    isolation to netguard, a self-imposed seccomp filter that denies network
    sockets for the wrapped process and its descendants -- only AF_UNIX is
    allowed (LWLP-1290). Verify here, without needing network access, that:

    - the redirect is active in the fromager environment,
    - a wrapped process cannot create an AF_INET socket (kernel-enforced),
    - a wrapped process can still use Unix sockets (local IPC),
    so an image or fromager change that breaks build isolation fails the
    task image build instead of producing non-hermetic builds.
    """
    # The redirect module lives in the fromager environment, not the task venv.
    wrapper_check = (
        "from fromager import external_commands; "
        "cmd = external_commands.network_isolation_cmd(); "
        "print(cmd[0])"
    )
    result = subprocess.run(
        ["/src/venv/bin/python", "-c", wrapper_check],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=60,
    )
    wrapper = result.stdout.strip()
    if not wrapper or not os.path.exists(wrapper):
        raise RuntimeError(
            "fromager network isolation is not redirected to netguard "
            f"(network_isolation_cmd: {wrapper!r})"
        )
    print(f"OK: fromager network isolation redirected to {wrapper}", flush=True)

    # Wrapped AF_INET socket creation must fail with EAFNOSUPPORT. Creating
    # a socket needs no network, so this assertion also holds in build
    # environments without outbound connectivity.
    for family, label in (
        ("socket.AF_INET", "AF_INET"),
        ("socket.AF_INET6", "AF_INET6"),
    ):
        denial = subprocess.run(
            [
                wrapper,
                "/src/venv/bin/python",
                "-c",
                f"import socket; socket.socket({family}, socket.SOCK_STREAM)",
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=60,
        )
        if denial.returncode == 0:
            raise RuntimeError(f"netguard did not deny {label} socket creation")
        if "Errno 97" not in denial.stdout:
            raise RuntimeError(
                f"netguard {label} denial is not the expected kernel EAFNOSUPPORT:\n{denial.stdout}"
            )
    print("OK: netguard denies AF_INET/AF_INET6 sockets for wrapped processes", flush=True)

    # Syscalls netguard denies with EPERM, per architecture: io_uring_setup
    # (io_uring can create sockets without socket(), which seccomp cannot
    # filter), pidfd_getfd and ptrace (steal from or inject into the
    # unfiltered parent), and process_vm_readv/writev/process_madvise
    # (parent memory access via the kernel's own PTRACE_MODE_ATTACH check,
    # not blocked by denying ptrace). A kernel lacking a syscall returns
    # ENOSYS when unwrapped, so requiring EPERM specifically proves the
    # filter engaged rather than the syscall being absent.
    machine = platform.machine()
    denied_syscalls = {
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
    numbers = denied_syscalls.get(machine)
    if numbers is None:
        raise RuntimeError(f"no netguard deny-syscall table for {machine}")
    for name, number in numbers.items():
        denial = subprocess.run(
            [
                wrapper,
                "/src/venv/bin/python",
                "-c",
                "import ctypes, errno; "
                "libc = ctypes.CDLL(None, use_errno=True); "
                f"rc = libc.syscall({number}, 0, 0); "
                "err = ctypes.get_errno(); "
                f"raise SystemExit(0 if rc == -1 and err == errno.EPERM else "
                f"f'{name} not denied: rc={{rc}} errno={{err}}')",
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=60,
        )
        if denial.returncode != 0:
            raise RuntimeError(f"netguard did not deny {name} with EPERM:\n{denial.stdout}")
    print(
        f"OK: netguard denies bypass/theft syscalls for {machine}",
        flush=True,
    )

    # Local IPC must keep working inside the wrapper.
    run(
        [
            wrapper,
            "/src/venv/bin/python",
            "-c",
            "import socket; a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM); "
            "a.send(b'x'); assert b.recv(1) == b'x'",
        ]
    )
    print("OK: Unix sockets still available inside netguard", flush=True)


def check_builder() -> None:
    """Verify the native build tools and load the Fromager plugin entrypoints."""
    probes = (
        (["fromager", "--help"], ("--settings-file", "--settings-dir", "--patches-dir")),
        (["fromager", "bootstrap", "--help"], ("--cache-wheel-server-url",)),
        (["fromager", "build-sequence", "--help"], ()),
        (["fromager", "step", "prepare-source", "--help"], ()),
        (["fromager", "step", "build-sdist", "--help"], ()),
        (["auditwheel", "repair", "--help"], ()),
        (["patchelf", "--version"], ()),
        (["cosign", "attach", "sbom", "--help"], ("--sbom", "--type")),
        (["gcc", "--version"], ()),
        (["g++", "--version"], ()),
        (["gfortran", "--version"], ()),
        (["make", "--version"], ()),
        (["cmake", "--version"], ()),
        (["pkg-config", "--version"], ()),
        (["cargo", "--version"], ()),
        (["rustc", "--version"], ()),
    )
    for command, options in probes:
        run(command, options)

    check_rust_toolchain_pin_ignored()

    overrides = Path("/usr/local/share/fromager/overrides")
    if not (overrides / "settings.yaml").is_file() or not (overrides / "patches").is_dir():
        raise RuntimeError("Fromager settings or patches are missing")

    # The plugin belongs to Fromager's environment, not the isolated task venv.
    run(
        [
            "/src/venv/bin/python",
            str(Path(__file__).resolve()),
            "--profile",
            "plugins",
        ]
    )


def check_rust_toolchain_pin_ignored() -> None:
    """Verify how the cargo and rustc wrappers treat a rust-toolchain.toml pin.

    Wheel builds run with network isolation, so rustup must never try to install a
    toolchain that a crate pins. The wrappers select the image toolchain explicitly,
    so a pin that is the same as or older than the image must not change what cargo
    and rustc report. Rust is backward compatible, so a pin newer than the image (or
    one that cannot be compared, such as nightly) must fail the build instead.

    Raises:
        RuntimeError: A pin is honoured, or a newer or incomparable pin is accepted.
    """
    for tool in ("cargo", "rustc"):
        baseline = _run_in(tool, "/").stdout
        match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", baseline)
        if match is None:
            raise RuntimeError(f"Cannot read the image Rust version from: {baseline.strip()}")
        major, minor, patch = (int(part) for part in match.groups())
        accepted = ("1.0.0", f"{major}.{minor}.{patch}", f"{major}.{minor}", "stable")
        refused = (f"{major}.{minor}.{patch + 1}", f"{major}.{minor + 1}.0", "nightly", "beta")
        for channel in accepted:
            pinned = _run_pinned(tool, channel)
            if pinned.returncode != 0 or pinned.stdout != baseline:
                raise RuntimeError(
                    f"{tool} did not use the image toolchain for a pin of {channel}\n"
                    f"image: {baseline.strip()}\npinned: {pinned.stdout.strip()}"
                )
        for channel in refused:
            pinned = _run_pinned(tool, channel)
            if pinned.returncode == 0 or "rust-pin-check" not in pinned.stdout:
                raise RuntimeError(
                    f"{tool} accepted a pin of {channel}, which is newer than the image "
                    f"toolchain or cannot be compared\n{pinned.stdout.strip()}"
                )
    print("OK: rust-toolchain.toml pins: older or equal use the image, newer fail", flush=True)


def _run_pinned(tool: str, channel: str) -> subprocess.CompletedProcess[str]:
    """Run `<tool> --version` in a temporary directory pinned to a toolchain channel."""
    with tempfile.TemporaryDirectory() as workdir:
        Path(workdir, "rust-toolchain.toml").write_text(
            f'[toolchain]\nchannel = "{channel}"\n', encoding="utf-8"
        )
        return _run_in(tool, workdir)


def _run_in(tool: str, cwd: str) -> subprocess.CompletedProcess[str]:
    """Run `<tool> --version` in a directory, capturing output without raising."""
    return subprocess.run(
        [tool, "--version"],
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        cwd=cwd,
        timeout=60,
    )


def check_fromager_plugins() -> None:
    """Load the package overrides using Fromager's own Python environment."""
    print(f"fromager=={importlib.metadata.version('fromager')}", flush=True)
    plugins = importlib.metadata.entry_points(group="fromager.project_overrides")
    if not any(plugin.name == "faiss_cpu" for plugin in plugins):
        raise RuntimeError("Fromager package override is missing: faiss_cpu")

    # Load every installed override, including any supplied by a newer base.
    for plugin in sorted(plugins, key=lambda entry: entry.name):
        plugin.load()
        print(f"OK: Fromager override {plugin.name}", flush=True)


def check_adversarial_build() -> None:
    """Build a wheel whose PEP 517 backend opens a network socket at build time.

    The fixture backend (installed next to this script) tries to create an
    AF_INET socket inside build_wheel and fails the build if it succeeds;
    when the socket is denied with the kernel EAFNOSUPPORT that netguard
    returns, it produces a valid wheel. A successful fromager build of the
    fixture therefore proves that builds are hermetic, not merely that they
    can succeed. The probe needs no network connectivity, so this check
    runs unconditionally, including in hermetic image builds.
    """
    # Sanity control, also network-free: unwrapped, the same socket call
    # must succeed. It distinguishes a genuine netguard denial from an
    # environment where AF_INET is unavailable for other reasons.
    unwrapped = subprocess.run(
        [
            "/src/venv/bin/python",
            "-c",
            "import socket; socket.socket(socket.AF_INET, socket.SOCK_STREAM)",
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=60,
    )
    if unwrapped.returncode != 0:
        raise RuntimeError(
            "sanity control failed: AF_INET sockets are unavailable even "
            f"without netguard:\n{unwrapped.stdout}"
        )

    fixture = Path(__file__).resolve().parent / "netguard-adversarial"
    with tempfile.TemporaryDirectory(dir=Path.cwd(), prefix="adversarial-") as workdir:
        work = Path(workdir)
        # Private result path inside the per-run temp directory, passed to
        # the build backend through the environment; fromager forwards its
        # environment to wrapped build subprocesses.
        result_file = work / "adversarial-result.txt"
        source = work / "work-dir" / "adversarial-1.0" / "adversarial-1.0"
        source.mkdir(parents=True)
        shutil.copytree(fixture, source, dirs_exist_ok=True)
        build = subprocess.run(
            [
                "/src/venv/bin/fromager",
                "--network-isolation",
                "--work-dir",
                str(work / "work-dir"),
                "step",
                "build-wheel",
                "adversarial",
                "1.0",
            ],
            cwd=work,
            env={
                **os.environ,
                "HOME": str(work),
                "NETGUARD_ADVERSARIAL_RESULT": str(result_file),
            },
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=300,
        )
        outcome = result_file.read_text().strip() if result_file.exists() else "(no result)"
    if build.returncode != 0:
        raise RuntimeError(f"adversarial wheel build failed:\n{build.stdout}")
    if outcome != "DENIED_EAFNOSUPPORT":
        raise RuntimeError(f"adversarial build was not network-isolated: {outcome}\n{build.stdout}")
    print("OK: adversarial build backend could not create a network socket", flush=True)


if __name__ == "__main__":
    main()
