# Wheel build changelogs

A Fromager changelog records build revisions of a package version. Fromager
counts its entries to determine the wheel's **build tag**:

| Entries for a version | Build tag | Example wheel |
| --- | --- | --- |
| None or an empty list | `0` | `demo-1.0-0-py3-none-any.whl` |
| One | `1` | `demo-1.0-1-py3-none-any.whl` |
| Two | `2` | `demo-1.0-2-py3-none-any.whl` |

The package version remains `1.0` in all three examples. A suffix such as
`+rhlw.4` belongs to the package version and is separate from the build tag.

## Why we add it

A package can first enter the wheel cache when Fromager builds it as a
dependency. Without a changelog, that wheel normally has tag `0`.

When Lightwell later builds that package as the primary, an initial changelog
entry makes Fromager expect tag `1`. This prevents the tag-0 wheel from being
reused and makes Fromager build from the prepared source.

Originally, the wheel task created this entry only during the primary build.
Another run using the published tag-1 wheel as a dependency had no matching
history and expected tag `0`. It could fail with:

```text
Found build tag (1, '') but expected (0, '')
```

Sharing the committed histories lets producers and consumers expect the same tag.

## Where the settings come from

The source is the **calunga-python build-config repository**, in
`packages/<canonical-package-name>.json`. The source task reads the revision
selected by `BUILD_CONFIGS_REVISION`.

Changelogs use the existing `fromager_settings` inside a version rule. For
example, this package-config excerpt records the first build of two versions:

```json
{
  "canonical_name": "demo",
  "versions": ["1.0", "2.0"],
  "version_configs": {
    ">=0": {
      "fromager_settings": {
        "changelog": {
          "1.0": ["Initial Lightwell validated build"],
          "2.0": ["Initial Lightwell validated build"]
        }
      }
    }
  }
}
```

The range `>=0` selects the configuration for both versions. Each key inside
`changelog` records the history of one version. Both versions expect tag `1`.
Adding a version to `versions` alone does not create its changelog.

## How the builder passes it to Fromager

1. The source task scans package configs and collects explicit histories for
   versions listed in `versions` and covered by their matching version rule.
2. It saves the shared catalog as `build-configs/changelogs.json` alongside the
   prepared source and primary package config.
3. The wheel task restores that handoff and writes one YAML file per configured
   package into `fromager-settings/`.
4. Both `fromager bootstrap` and `fromager build-sequence` receive that directory
   through `--settings-dir`.

For the example above, `fromager-settings/demo.yaml` contains:

```yaml
changelog:
  '1.0':
    - Initial Lightwell validated build
  '2.0':
    - Initial Lightwell validated build
```

When another package needs `demo==2.0`, Fromager expects tag `1` and can reuse
`demo-2.0-1-py3-none-any.whl`. Other dependency source and environment settings
are not included in the shared changelog files.

## Recording a rebuild

Append an entry to the affected version's history, for example:

```yaml
changelog:
  '2.0':
    - Initial Lightwell validated build
    - Rebuild with updated bundled libraries
```

Version `2.0` now expects tag `2`; version `1.0` keeps its existing history.
A retry of the same build does not need another entry. A matching cached wheel
can still be reused: a changelog is not an unconditional rebuild switch.
