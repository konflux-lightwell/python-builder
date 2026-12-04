"""Check that a Rust toolchain pin newer than the builder image fails the build."""

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "build_scripts/rust-pin-check.sh"
IMAGE_VERSION = "1.98.1"


def run_check(
    workdir: Path, image_version: str = IMAGE_VERSION
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), image_version],
        cwd=workdir,
        check=False,
        text=True,
        capture_output=True,
        timeout=30,
    )


def write_pin(directory: Path, channel: str, name: str = "rust-toolchain.toml") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(f'[toolchain]\nchannel = "{channel}"\n', encoding="utf-8")


def test_no_pin_passes(tmp_path):
    assert run_check(tmp_path).returncode == 0


@pytest.mark.parametrize(
    "channel",
    [
        "1.97.1",  # the uv_build 0.11.33 pin that motivated the wrappers
        "1.98.1",
        "1.0.0",
        "1.98",
        "1.97",
        "1.97.1-x86_64-unknown-linux-gnu",
        "1.08.0",
        "stable",
    ],
)
def test_pin_same_or_older_than_image_passes(tmp_path, channel):
    write_pin(tmp_path, channel)
    assert run_check(tmp_path).returncode == 0


@pytest.mark.parametrize("channel", ["1.98.2", "1.99.0", "1.99", "1.100.0", "2.0.0"])
def test_pin_newer_than_image_fails(tmp_path, channel):
    write_pin(tmp_path, channel)
    result = run_check(tmp_path)
    assert result.returncode == 1
    assert channel in result.stderr
    assert IMAGE_VERSION in result.stderr


@pytest.mark.parametrize("channel", ["beta", "nightly", "nightly-2026-01-01", "garbage"])
def test_incomparable_channel_fails(tmp_path, channel):
    write_pin(tmp_path, channel)
    result = run_check(tmp_path)
    assert result.returncode == 1
    assert channel in result.stderr


def test_pin_is_found_in_a_parent_directory(tmp_path):
    write_pin(tmp_path, "1.99.0")
    nested = tmp_path / "crates" / "uv-build"
    nested.mkdir(parents=True)
    assert run_check(nested).returncode == 1


def test_nearest_pin_wins(tmp_path):
    write_pin(tmp_path, "1.99.0")
    nested = tmp_path / "crates" / "uv-build"
    write_pin(nested, "1.97.1")
    assert run_check(nested).returncode == 0


def test_legacy_rust_toolchain_file(tmp_path):
    (tmp_path / "rust-toolchain").write_text("1.99.0\n", encoding="utf-8")
    assert run_check(tmp_path).returncode == 1
    (tmp_path / "rust-toolchain").write_text("1.90.0\n", encoding="utf-8")
    assert run_check(tmp_path).returncode == 0


def test_single_quoted_channel(tmp_path):
    (tmp_path / "rust-toolchain.toml").write_text(
        "[toolchain]\nchannel = '1.99.0'\n", encoding="utf-8"
    )
    assert run_check(tmp_path).returncode == 1


def test_file_without_channel_pins_nothing(tmp_path):
    (tmp_path / "rust-toolchain.toml").write_text(
        '[toolchain]\ncomponents = ["rustfmt"]\n', encoding="utf-8"
    )
    assert run_check(tmp_path).returncode == 0


def test_unparsable_image_version_is_an_error(tmp_path):
    write_pin(tmp_path, "1.97.1")
    assert run_check(tmp_path, image_version="not-a-version").returncode == 2


def test_missing_argument_is_an_error(tmp_path):
    result = subprocess.run(
        ["bash", str(SCRIPT)], cwd=tmp_path, check=False, text=True, capture_output=True, timeout=30
    )
    assert result.returncode == 2
