"""Exercise persisted Fromager histories and the dependency settings handoff."""

import copy
import json

import pytest
import yaml

from lightwell_python.changelogs import (
    collect_changelogs,
    load_changelogs,
    merge_changelogs,
    render_changelogs,
)
from lightwell_python.config import BuildConfig
from lightwell_python.runtime import Package, TaskError, write_json


def configured_package(package_config, *, name="demo", versions=None, rules=None):
    config = copy.deepcopy(package_config)
    config.update(
        package=name,
        canonical_name=name,
        lightwell_builds_repo=f"pypi.org-{name}",
        versions=versions or ["1.0"],
    )
    if rules is not None:
        config["version_configs"] = rules
    return config


def test_collects_combined_histories_for_declared_matching_versions(tmp_path, package_config):
    config = configured_package(
        package_config,
        name="dependency",
        versions=["1.0", "2.0", "3.0"],
        rules={
            "<2": {"changelog": ["old range"]},
            ">=2": {
                "changelog": ["new range"],
                "fromager_settings": {
                    "env": {"DEPENDENCY_ONLY": "value"},
                    "changelog": {"1.0": ["wrong range"], "2.0": ["first"], "4.0": ["future"]},
                },
            },
        },
    )
    write_json(tmp_path / "dependency.json", config)
    write_json(tmp_path / "demo.json", package_config)
    assert collect_changelogs(tmp_path) == {
        "demo": {"1.0": ["Initial Lightwell validated build"]},
        "dependency": {
            "1.0": ["old range"],
            "2.0": ["new range", "first"],
            "3.0": ["new range"],
        },
    }


def test_collects_empty_additions_and_equivalent_version_spelling(tmp_path, package_config):
    config = configured_package(
        package_config,
        versions=["1.0.0", "2.0"],
        rules={
            ">=0": {
                "changelog": ["initial"],
                "fromager_settings": {"changelog": {"1.0": [], "2.0": ["one", "two"]}},
            }
        },
    )
    write_json(tmp_path / "demo.json", config)
    assert collect_changelogs(tmp_path) == {
        "demo": {"1.0.0": ["initial"], "2.0": ["initial", "one", "two"]}
    }


@pytest.mark.parametrize("kind", ["ambiguous", "uncovered", "invalid", "identity"])
def test_collect_rejects_invalid_package_configs(tmp_path, package_config, kind):
    if kind == "ambiguous":
        package_config["version_configs"] = {">=0": {}, "==1.0": {}}
    elif kind == "uncovered":
        package_config["version_configs"] = {">2": {}}
    elif kind == "invalid":
        package_config["version_configs"] = {">=0": {"fromager_settings": []}}
    else:
        package_config["canonical_name"] = "other"
    write_json(tmp_path / "demo.json", package_config)
    with pytest.raises(TaskError, match="Invalid build config"):
        collect_changelogs(tmp_path)


@pytest.mark.parametrize(
    "history",
    [None, [], {"invalid": ["entry"]}, {"1.0": "entry"}, {"1.0": [1]}, {"1.0": [" "]}],
)
def test_malformed_histories_are_rejected(history):
    with pytest.raises(TaskError, match="changelog|Changelog"):
        merge_changelogs(history)


def test_merge_deduplicates_equivalent_versions_without_mutating_inputs():
    original = {"1.0": ["first"]}
    assert merge_changelogs(original, {"1.0.0": ["first"], "2.0": []}) == {
        "1.0": ["first"],
        "2.0": [],
    }
    merged = merge_changelogs(original)
    merged["1.0"].append("second")
    assert original == {"1.0": ["first"]}


def test_conflicting_equivalent_histories_are_rejected():
    with pytest.raises(TaskError, match="Conflicting changelog"):
        merge_changelogs({"1.0": ["first"]}, {"1.0.0": ["different"]})


def test_missing_catalog_supports_legacy_handoffs(tmp_path):
    assert load_changelogs(tmp_path / "missing.json") == {}


@pytest.mark.parametrize("name", ["../escape", "Mixed_Case", "", "demo.yaml/other"])
def test_catalog_rejects_unsafe_or_noncanonical_package_names(tmp_path, name):
    path = tmp_path / "catalog.json"
    write_json(path, {name: {"1.0": ["first"]}})
    with pytest.raises(TaskError, match="package name"):
        load_changelogs(path)


@pytest.mark.parametrize("value", [None, [], {"demo": None}, {"demo": {"bad-version": []}}])
def test_catalog_rejects_malformed_data(tmp_path, value):
    path = tmp_path / "catalog.json"
    write_json(path, value)
    with pytest.raises(TaskError):
        load_changelogs(path)


def test_catalog_rejects_duplicate_keys_and_invalid_json(tmp_path):
    path = tmp_path / "catalog.json"
    path.write_text('{"demo": {}, "demo": {}}')
    with pytest.raises(TaskError, match="Duplicate JSON key"):
        load_changelogs(path)
    path.write_text("{")
    with pytest.raises(json.JSONDecodeError):
        load_changelogs(path)


def test_rendered_dependency_settings_contain_only_changelog(tmp_path):
    path = tmp_path / "catalog.json"
    catalog = {"dependency": {"1.0": ["first"], "2.0": ["first", "rebuild"]}}
    write_json(path, catalog)
    loaded = load_changelogs(path)
    render_changelogs(loaded, tmp_path / "settings")
    assert yaml.safe_load((tmp_path / "settings/dependency.yaml").read_text()) == {
        "changelog": catalog["dependency"]
    }


@pytest.mark.parametrize("history", [[], ["initial"], ["initial", "rebuild"]])
def test_primary_keeps_explicit_history_without_runtime_append(
    tmp_path, package_config, history, caplog
):
    caplog.set_level("INFO")
    package_config["version_configs"] = {
        ">=0": {"fromager_settings": {"changelog": {"1.0.0": history}}}
    }
    package_config["version_configs"][">=0"]["changelog"] = ["base"]
    write_json(tmp_path / "demo.json", package_config)
    config = BuildConfig.load(tmp_path / "demo.json", Package("demo", "1.0"))
    config.render_settings(tmp_path / "settings/demo.yaml", Package("demo", "1.0"), "1.0+rhlw.1")
    settings = yaml.safe_load((tmp_path / "settings/demo.yaml").read_text())
    assert settings["changelog"] == {"1.0": ["base", *history]}
    assert config.settings["changelog"] == {"1.0": ["base", *history]}
    assert "Using the primary package's configured changelog" in caplog.messages
    assert "No stored primary changelog; adding the initial build entry" not in caplog.messages


def test_primary_merges_shared_history_and_retains_source_settings(tmp_path, package_config):
    package_config["version_configs"][">=0"]["changelog"] = ["published"]
    write_json(tmp_path / "demo.json", package_config)
    config = BuildConfig.load(tmp_path / "demo.json", Package("demo", "1.0"))
    config.render_settings(
        tmp_path / "settings/demo.yaml",
        Package("demo", "1.0"),
        "1.0+rhlw.1",
        changelog={"1.0.0": ["published"], "2.0": ["another version"]},
    )
    settings = yaml.safe_load((tmp_path / "settings/demo.yaml").read_text())
    assert settings["changelog"] == {"1.0": ["published"], "2.0": ["another version"]}
    assert settings["purl"]["version"] == "1.0+rhlw.1"
    assert "destination_filename" in settings["download_source"]


def test_primary_without_configured_history_fails_without_runtime_injection(
    tmp_path, package_config, caplog
):
    caplog.set_level("INFO")
    write_json(tmp_path / "demo.json", package_config)
    config = BuildConfig.load(tmp_path / "demo.json", Package("demo", "1.0"))
    with pytest.raises(TaskError, match="No configured changelog"):
        config.render_settings(tmp_path / "demo.yaml", Package("demo", "2.0"), "2.0")
    assert not (tmp_path / "demo.yaml").exists()
