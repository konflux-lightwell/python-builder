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

Each version rule requires a `changelog` list. Calunga-python validates whether
a version may have an empty history; the builder accepts empty lists without
loading an exception policy. A non-empty list applies to every onboarded version
matching the range. For example:

```json
{
  "canonical_name": "demo",
  "versions": ["1.0", "2.0"],
  "version_configs": {
    ">=0": {
      "changelog": ["Initial Lightwell validated build"]
    }
  }
}
```

Both versions expect tag `1`. Adding another version to `versions` gives it the
same history automatically, provided it matches the range. Versions absent from
`versions` do not inherit the history. Every declared version must match exactly
one rule. The `changelog` field remains required, but `[]` is accepted for an empty
history. For example, `"==0.4.0": {"changelog": []}` expands to `"0.4.0": []`.
That entry survives the source snapshot and dependency settings handoff without
a synthetic build entry. Calunga owns the allowlist for these historical versions.

## How the builder passes it to Fromager

1. The source task expands range histories for versions listed in `versions`,
   appending any version-specific additions from their matching rule.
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

When another package depends on `demo==2.0`, the shared changelog tells Fromager
to expect build tag `1`. It can therefore reuse the matching cached wheel,
`demo-2.0-1-py3-none-any.whl`.

## Recording a rebuild

To rebuild every onboarded version in a range, append an item to that range's
`changelog`. To rebuild only one version, add its extra entries inside
`fromager_settings.changelog`:

```json
{
  "versions": ["1.0", "2.0"],
  "version_configs": {
    ">=0": {
      "changelog": ["Initial Lightwell validated build"],
      "fromager_settings": {
        "changelog": {
          "2.0": ["Rebuild with updated bundled libraries"]
        }
      }
    }
  }
}
```

The builder concatenates the range entries first, then that version's entries:

```yaml
changelog:
  '1.0':
    - Initial Lightwell validated build
  '2.0':
    - Initial Lightwell validated build
    - Rebuild with updated bundled libraries
```

Version `2.0` expects tag `2`; version `1.0` still expects tag `1`. Version-specific
lists contain **additional entries only**: do not repeat the initial range entry.
An empty version-specific list adds nothing; the range list remains required.
Additions apply only within their containing range. Equivalent version keys such
as `2.0` and `2.0.0` identify the same public version.

A retry of the same build does not need another entry. A matching cached wheel
can still be reused: a changelog is not an unconditional rebuild switch.
