"""Expand required histories, including empty legacy histories."""

import copy

import pytest
import yaml

from lightwell_python.changelogs import collect_changelogs
from lightwell_python.config import BuildConfig
from lightwell_python.config_validation import validate_file
from lightwell_python.runtime import Package, TaskError, write_json


def configured(package_config):
    value = copy.deepcopy(package_config)
    value["versions"] = ["1.0", "1.1", "2.0"]
    value["version_configs"] = {
        "<2": {
            "changelog": ["Initial build"],
            "fromager_settings": {
                "env": {"ONLY_PRIMARY": "yes"},
                "changelog": {"1.0.0": ["Rebuild"], "9.0": ["Not onboarded"]},
            },
        },
        ">=2": {"changelog": ["New build", "Range rebuild"]},
    }
    return value


def test_expands_base_and_specific_history_for_only_matching_onboarded_versions(
    tmp_path, package_config
):
    value = configured(package_config)
    path = tmp_path / "demo.json"
    write_json(path, value)
    before = path.read_bytes()
    assert collect_changelogs(tmp_path) == {
        "demo": {
            "1.0": ["Initial build", "Rebuild"],
            "1.1": ["Initial build"],
            "2.0": ["New build", "Range rebuild"],
        }
    }
    assert path.read_bytes() == before


@pytest.mark.parametrize("version", ["1.0", "1.1", "2.0"])
def test_primary_and_catalog_use_identical_effective_histories(tmp_path, package_config, version):
    path = tmp_path / "demo.json"
    write_json(path, configured(package_config))
    catalog = collect_changelogs(tmp_path)
    package = Package("demo", version)
    config = BuildConfig.load(path, package)
    original = copy.deepcopy(config.settings)
    config.render_settings(
        tmp_path / "settings/demo.yaml", package, version, changelog=catalog["demo"]
    )
    rendered = yaml.safe_load((tmp_path / "settings/demo.yaml").read_text())
    assert rendered["changelog"] == catalog["demo"]
    assert config.settings == original


@pytest.mark.parametrize("value", [None, {}, "Initial", [""], [" "], [1]])
def test_range_history_requires_nonempty_list_of_nonempty_strings(tmp_path, package_config, value):
    package_config["version_configs"] = {">=0": {"changelog": value}}
    write_json(tmp_path / "demo.json", package_config)
    errors = validate_file(tmp_path / "demo.json")
    assert errors and any("changelog" in error for error in errors)
    with pytest.raises(TaskError, match="changelog"):
        collect_changelogs(tmp_path)


def test_range_history_is_required_even_with_specific_entries(tmp_path, package_config):
    package_config["version_configs"] = {
        ">=0": {"fromager_settings": {"changelog": {"1.0": ["Specific"]}}}
    }
    write_json(tmp_path / "demo.json", package_config)
    assert any(
        "missing required field 'changelog'" in error
        for error in validate_file(tmp_path / "demo.json")
    )


@pytest.mark.parametrize("rules", [None, {}])
def test_declared_versions_require_range_configuration(tmp_path, package_config, rules):
    if rules is None:
        package_config.pop("version_configs", None)
    else:
        package_config["version_configs"] = rules
    write_json(tmp_path / "demo.json", package_config)
    assert validate_file(tmp_path / "demo.json")


def test_specific_entries_do_not_cross_range_boundaries(tmp_path, package_config):
    value = configured(package_config)
    value["version_configs"]["<2"]["fromager_settings"]["changelog"]["2.0"] = ["Wrong range"]
    write_json(tmp_path / "demo.json", value)
    assert collect_changelogs(tmp_path)["demo"]["2.0"] == ["New build", "Range rebuild"]


def test_specific_history_uses_public_version_identity(tmp_path, package_config):
    value = configured(package_config)
    value["versions"] = ["1.0+rhlw.1"]
    value["version_configs"] = {"<2": value["version_configs"]["<2"]}
    write_json(tmp_path / "demo.json", value)
    assert collect_changelogs(tmp_path) == {"demo": {"1.0": ["Initial build", "Rebuild"]}}


def test_empty_specific_history_keeps_range_history(tmp_path, package_config):
    value = configured(package_config)
    value["version_configs"]["<2"]["fromager_settings"]["changelog"]["1.0.0"] = []
    write_json(tmp_path / "demo.json", value)
    assert collect_changelogs(tmp_path)["demo"]["1.0"] == ["Initial build"]


@pytest.mark.parametrize(
    "specific",
    [
        None,
        [],
        {"bad": ["entry"]},
        {"1.0": "entry"},
        {"1.0": [1]},
        {"1.0": [" "]},
        {"1.0+local": ["entry"]},
        {"1.0": ["one"], "1.0.0": ["different"]},
    ],
)
def test_malformed_specific_histories_fail_validation(tmp_path, package_config, specific):
    value = configured(package_config)
    value["version_configs"]["<2"]["fromager_settings"]["changelog"] = specific
    write_json(tmp_path / "demo.json", value)
    errors = validate_file(tmp_path / "demo.json")
    assert errors and any("changelog" in error for error in errors)
    with pytest.raises(TaskError, match="changelog"):
        BuildConfig.load(tmp_path / "demo.json", Package("demo", "1.0"))


def test_equivalent_specific_keys_are_appended_only_once(tmp_path, package_config):
    value = configured(package_config)
    value["version_configs"]["<2"]["fromager_settings"]["changelog"]["1.0"] = ["Rebuild"]
    write_json(tmp_path / "demo.json", value)
    assert collect_changelogs(tmp_path)["demo"]["1.0"] == ["Initial build", "Rebuild"]


def test_expanded_lists_are_independent(tmp_path, package_config):
    value = configured(package_config)
    write_json(tmp_path / "demo.json", value)
    catalog = collect_changelogs(tmp_path)
    catalog["demo"]["1.1"].append("later")
    assert catalog["demo"]["1.0"] == ["Initial build", "Rebuild"]
    assert value["version_configs"]["<2"]["changelog"] == ["Initial build"]


def test_local_versions_cannot_assign_conflicting_histories_to_one_public_version(
    tmp_path, package_config
):
    package_config["versions"] = ["1.0+one", "1.0+two"]
    package_config["version_configs"] = {
        "==1.0+one": {"changelog": ["first"]},
        "==1.0+two": {"changelog": ["different"]},
    }
    write_json(tmp_path / "demo.json", package_config)
    with pytest.raises(TaskError, match="Conflicting changelog"):
        collect_changelogs(tmp_path)


def test_empty_range_history_is_preserved_for_primary_and_dependencies(tmp_path, package_config):
    value = configured(package_config)
    value["version_configs"]["<2"]["changelog"] = []
    value["version_configs"]["<2"]["fromager_settings"].pop("changelog")
    path = tmp_path / "demo.json"
    write_json(path, value)
    assert validate_file(path) == []
    expected = {"1.0": [], "1.1": [], "2.0": ["New build", "Range rebuild"]}
    assert collect_changelogs(tmp_path) == {"demo": expected}
    config = BuildConfig.load(path, Package("demo", "1.0"))
    config.render_settings(tmp_path / "demo.yaml", Package("demo", "1.0"), "1.0")
    assert yaml.safe_load((tmp_path / "demo.yaml").read_text())["changelog"] == expected
    assert config.settings["changelog"] == expected
