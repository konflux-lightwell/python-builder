# Task execution image

The [Containerfile.cli](../Containerfile.cli) extends a digest-pinned multi-arch
[python-builder](../Containerfile) image. Publish the result and pass its
digest as `PYTHON_BUILDER_IMAGE` to the [Tekton tasks](../tekton/tasks/README.md).
Wheel builds on remote (MPC) platforms base on the matching image variant.

## Dependencies

| Source | Provides |
| --- | --- |
| Native python-builder base | CPython 3.12, Fromager, Git, auditwheel, patchelf, native compilers/libraries, and Fromager overrides (linux/amd64 and linux/arm64) |
| `uv.lock` | Task package dependencies, installed in `/opt/lightwell` with `uv sync --locked --no-dev --no-editable` |
| Pinned Konflux ORAS image | ORAS, `select-oci-auth`, `get-reference-base`, and `yq` |
| Pinned cosign image | SPDX SBOM attachment client |
| `dnf install` in Containerfile.cli | `openssh-clients` and `rsync` for MPC remote wheel orchestration |
| `/etc/passwd` entry for UID 1001 | Lets OpenSSH run as the non-root image user |

The base supplies `/src/venv/bin/python`, `/src/venv/bin/uv`, and settings/plugins
under `/usr/local/share/fromager/overrides`. Fromager keeps its own environment.
Update the base digest to change native libraries, Fromager, or overrides; local
`build_scripts/`, `overrides/`, and `requirements*.txt` are not used by this build.
For task dependencies, edit `pyproject.toml`, run `uv lock`, and commit `uv.lock`.

## Build and check

```sh
podman build --platform linux/amd64 --target python-builder \
  -f Containerfile.cli -t localhost/lightwell-python-builder:dev .
```

To change the base, add
`--build-arg BUILDER_IMAGE=quay.io/light-factory/python-builder:latest@sha256:<digest>`.
The exact default image pins are in Containerfile.cli.

The build checks package dependencies and runs [runtime smoke checks](../tests/check_runtime.py)
as UID 1001: CLI options, native tools, Fromager plugins (including `faiss_cpu`),
writable directories, credential selection using synthetic credentials, and the
netguard build-isolation checks. `netguard` (`netguard/netguard.c`) replaces
Fromager's upstream `unshare(1)`-based network isolation, which restricted
build environments cannot support: it is a self-imposed seccomp filter that
denies `socket(AF_INET/AF_INET6)` — kernel-enforced, inherited by all
descendants, no privileges required. The Fromager environment imports a
redirect (`netguard/lightwell_netguard_isolation.py`, installed via a `.pth`
entry) so Fromager's `--network-isolation` flag and startup probe use netguard
transparently. The smoke checks verify the redirect is active, that wrapped
processes cannot create network sockets, and that Unix sockets still work; an
image or Fromager change that breaks build isolation fails the task image
build. Wrapped builds also lose loopback TCP (the filter cannot distinguish
destinations); Fromager stages build dependencies before invoking PEP 517
backends, so wheel builds do not need it.
These probes do not contact a registry. To repeat them:

```sh
podman run --rm --user 1001 --entrypoint /opt/lightwell/bin/python \
  localhost/lightwell-python-builder:dev \
  /usr/local/libexec/lightwell-check-runtime.py --profile builder
```

Before rollout, exercise pure Python, native-wheel, and sdist ingestion builds
in staging. Smoke checks do not validate complete package builds.
