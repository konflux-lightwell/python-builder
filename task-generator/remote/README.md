# python-fromager-build-wheels remote task generation

The `python-fromager-build-wheels` task builds Python wheels with
`lightwell-build-wheels` and publishes them as an OCI artifact. The standard
task runs in-cluster. The remote variant offloads the `build-wheels` step to a
VM provisioned by the
[Multi-Platform Controller](https://github.com/konflux-ci/multi-platform-controller)
(MPC), which provides SSH credentials via a Kubernetes Secret.

The remote task is **programmatically generated** from the vanilla task so the
two stay in sync. **Do not hand-edit**
`tekton/tasks/python-fromager-build-wheels-remote/0.1/python-fromager-build-wheels-remote.yaml`.
Edit `tekton/tasks/python-fromager-build-wheels/0.2/python-fromager-build-wheels.yaml`
and regenerate.

This tool is used by `hack/generate-fromager-build-wheels-remote.sh`.

## Arguments

- `source-task` — path to the vanilla task YAML (required)
- `remote-task` — path to the remote task YAML to overwrite (required)
- `remote-version` — catalog version stamped on the generated task's
  `app.kubernetes.io/version` label; the remote task has its own release
  lineage, independent of the vanilla task's version directory (required)

Example:

```bash
go run . \
  --source-task ../../tekton/tasks/python-fromager-build-wheels/0.2/python-fromager-build-wheels.yaml \
  --remote-task ../../tekton/tasks/python-fromager-build-wheels-remote/0.1/python-fromager-build-wheels-remote.yaml \
  --remote-version 0.1
```

Or from the repository root:

```bash
./hack/generate-fromager-build-wheels-remote.sh
```

## MPC contract

The generated task:

1. Declares a required volume secret named `multi-platform-ssh-$(context.taskRun.name)`
2. Adds a `PLATFORM` parameter (e.g. `linux/arm64`)
3. Adds `IMAGE_APPEND_PLATFORM` (default `false`) so matrixed pipelines can set
   it to `true` and get unique per-arch OCI tags (same as buildah-remote)

MPC watches TaskRuns with that secret prefix and `PLATFORM`, provisions a host,
and creates the secret. The `build-wheels` step then SSHes to the VM, rsyncs
`workdir`, runs `$(params.PYTHON_BUILDER_IMAGE)` via `podman run`, and rsyncs
results back so the local `create-manifest-artifact` step continues to work.

Registry push on the remote VM: Tekton SA dockerconfig is rsynced from
`$HOME/.docker` and mounted at `/root/.docker`. The remote `podman run` sets
`HOME=/root` so `select-oci-auth` (used by `lightwell-build-wheels`) finds those
credentials. Without that override, the image's `HOME=/home/builder` leaves
auth empty and `oras push` fails with Quay 401 on non-localhost platforms.

Pipelines fan out platforms with a Tekton matrix over `build-platforms` (array)
injecting `PLATFORM` into a single remote task — not one hardcoded task per arch.

The published OCI artifact's config is stamped with the build platform
(`os`/`architecture` derived from the VM's kernel by `lightwell-build-wheels`),
so `build-image-index` infers each child's platform from the artifact itself —
no external `IMAGE_PLATFORM_MAP` needed. The manifests carry no `artifactType`:
containers/image skips config-based platform inference for artifact manifests.

## Param handling

Tekton substitutes `$(params.*)` into step scripts as plain text before bash
parses them, so a value containing whitespace, a glob, or shell metacharacters
would be word-split or executed — in the task pod and on the remote build VM.
The generated task therefore never inlines `$(params.*)` into a script: the
generator rewrites every param reference in the vanilla step's `command`/`args`
to a quoted env reference (`--package=$(params.PACKAGE)` becomes
`"--package=$PACKAGE"`), adds the matching `stepTemplate` env entries, and the
remote `podman run` forwards each one with `-e NAME="${NAME@Q}"`. This is the
same contract as upstream `buildah-remote`. `PYTHON_BUILDER_IMAGE` reuses the
existing `BUILDER_IMAGE` env entry. If the vanilla task grows a param reference
the generator cannot express this way, generation fails loudly instead of
emitting shell-interpolated text.
