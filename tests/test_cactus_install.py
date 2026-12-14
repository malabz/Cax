"""Release selection and command discovery without downloading a release."""
import subprocess
from pathlib import Path

import pytest

from cax import command_prompt, detectors

ROOT = Path(__file__).resolve().parents[1]
BASE_FLAGS = "avx avx2 bmi1 bmi2 f16c fma movbe"


def _check_cpu(tmp_path, text):
    cpuinfo = tmp_path / "cpuinfo"
    cpuinfo.write_text(text)
    return subprocess.run(
        ["bash", "-c", 'source "$1"; cpu_supports_x86_64_v3 "$2"',
         "bash", str(ROOT / "cactus-install.sh"), str(cpuinfo)],
        capture_output=True, text=True, check=False,
    )


@pytest.mark.parametrize("suffix", ["abm", "lzcnt popcnt"])
def test_detects_x86_64_v3_per_processor(tmp_path, suffix):
    good = f"flags\t\t: {BASE_FLAGS} {suffix}\n"
    assert _check_cpu(tmp_path, good * 2).returncode == 0
    for flag in f"{BASE_FLAGS} {suffix}".split():
        incomplete = good.replace(" " + flag + " ", " ").replace(" " + flag + "\n", "\n")
        result = _check_cpu(tmp_path, good + incomplete)
        assert result.returncode != 0, flag
        assert flag in result.stderr
    assert _check_cpu(tmp_path, "").returncode != 0


@pytest.mark.parametrize("script", ["cactus-install.sh", "docker-build-legacy.sh"])
def test_installer_syntax(script):
    subprocess.run(["bash", "-n", str(ROOT / script)], check=True)


def test_legacy_build_passes_selected_version(tmp_path, monkeypatch):
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.delenv("CACTUS_LEGACY_TARBALL", raising=False)
    monkeypatch.delenv("CACTUS_VERSION", raising=False)
    for version in ("4.0.0", "3.1.4"):
        if version != "4.0.0":
            monkeypatch.setenv("CACTUS_VERSION", version)
        result = subprocess.run(["bash", str(ROOT / "docker-build-legacy.sh")],
                                text=True, capture_output=True, check=True)
        assert f"CACTUS_VERSION=v{version}" in result.stdout.splitlines()
        assert "CACTUS_LEGACY=1" in result.stdout.splitlines()


def test_version_detection_runs_no_shell(monkeypatch):
    calls = []

    def run(argv, **kwargs):
        assert isinstance(argv, list) and not kwargs.get("shell")
        calls.append(argv)
        if argv[0] == "pip":
            raise FileNotFoundError
        return subprocess.CompletedProcess(argv, 0, stdout="Name: cactus\nversion: 4.0.0\n")

    monkeypatch.setattr(detectors.subprocess, "run", run)
    assert detectors.detect_cactus_version() == "4.0.0"
    assert len(calls) == 2


def test_wizard_exposes_only_supported_validation_options():
    common = "  --other      Another option\n  --hdf5Codec {deflate,lz4,zstd,none}\n"
    assert "--noValidate" not in [opt.flag for opt in command_prompt._parse_prepare_help_options(common)]
    options = command_prompt._parse_prepare_help_options(common + "  --noValidate    Skip validation\n")
    assert [opt.flag for opt in options] == ["--noValidate", "--hdf5Codec", "--other"]
    assert command_prompt.codec_notice("--noValidate") == ""
    assert "supported steps" in command_prompt.codec_notice("--hdf5Codec deflate")
    assert "HAL/RaMAx" in command_prompt.codec_notice("--hdf5Codec=lz4")
