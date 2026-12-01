"""Tests for the GitHub Releases self-updater."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import pytest

from vaultline import updater


def test_version_comparison():
    assert updater.parse_version("v1.5.1") == (1, 5, 1)
    assert updater.parse_version("1.5.0-rc1") == ()
    assert updater.is_newer("v1.5.1", "1.5.0") is True
    assert updater.is_newer("v1.5.0", "1.5.0") is False
    assert updater.is_newer("v1.4.9", "1.5.0") is False
    assert updater.is_newer("v1.5.1-beta", "1.5.0") is False


def test_parse_sha256sums():
    h1 = "a" * 64
    h2 = "B" * 64
    text = f"{h1}  Vaultline.exe\n{h2} *dist/vaultline-cli.exe\nbadline\nshort  x.exe\n"
    assert updater.parse_sha256sums(text) == {
        "Vaultline.exe": h1,
        "vaultline-cli.exe": h2.lower(),
    }


def test_check_latest(monkeypatch):
    payload = {
        "tag_name": "v9.9.9",
        "html_url": "https://github.com/evega85/vaultline/releases/tag/v9.9.9",
        "draft": False,
        "prerelease": False,
        "assets": [
            {"name": "Vaultline.exe", "browser_download_url": "https://example.invalid/Vaultline.exe"},
            {"name": "SHA256SUMS.txt", "browser_download_url": "https://example.invalid/SHA256SUMS.txt"},
        ],
    }

    monkeypatch.setattr(updater, "_open_https", lambda url, **kw: io.BytesIO(json.dumps(payload).encode()))
    info = updater.check_latest(current="1.5.0")
    assert info is not None
    assert info.version == "9.9.9"
    assert info.exe_url == "https://example.invalid/Vaultline.exe"

    assert updater.check_latest(current="9.9.9") is None

    payload["prerelease"] = True
    assert updater.check_latest(current="1.5.0") is None


def test_download_and_verify_and_checksum_mismatch(tmp_path, monkeypatch):
    exe_bytes = b"MZ-fake-vaultline-exe"
    cli_bytes = b"MZ-fake-cli-exe"
    exe_hash = hashlib.sha256(exe_bytes).hexdigest()
    cli_hash = hashlib.sha256(cli_bytes).hexdigest()
    sums = f"{exe_hash}  Vaultline.exe\n{cli_hash}  vaultline-cli.exe\n".encode()

    target_dir = tmp_path / "app"
    target_dir.mkdir()
    target_exe = target_dir / "Vaultline.exe"
    target_exe.write_bytes(b"old")
    (target_dir / "vaultline-cli.exe").write_bytes(b"old-cli")

    responses = {
        "https://example.invalid/SHA256SUMS.txt": sums,
        "https://example.invalid/Vaultline.exe": exe_bytes,
        "https://example.invalid/vaultline-cli.exe": cli_bytes,
    }
    monkeypatch.setattr(updater, "_open_https", lambda url, **kw: io.BytesIO(responses[url]))

    info = updater.UpdateInfo(
        version="9.9.9",
        tag="v9.9.9",
        exe_url="https://example.invalid/Vaultline.exe",
        sums_url="https://example.invalid/SHA256SUMS.txt",
        cli_url="https://example.invalid/vaultline-cli.exe",
    )
    stage = tmp_path / "stage"
    staged = updater.download_and_verify(info, staging_dir=stage, target_exe=target_exe)
    assert staged.exe_path.read_bytes() == exe_bytes
    assert staged.cli_path is not None and staged.cli_path.read_bytes() == cli_bytes

    # Tampered executable fails checksum and leaves no .part file behind
    responses["https://example.invalid/Vaultline.exe"] = b"tampered"
    with pytest.raises(updater.UpdateError, match="Checksum mismatch"):
        updater.download_and_verify(info, staging_dir=tmp_path / "stage2", target_exe=target_exe)
    assert not (tmp_path / "stage2" / "Vaultline.exe.part").exists()


def test_apply_on_restart_and_cleanup(tmp_path, monkeypatch):
    stage = tmp_path / "stage"
    stage.mkdir()
    staged_exe = stage / "Vaultline.exe"
    staged_exe.write_bytes(b"new")
    target_exe = tmp_path / "Vaultline.exe"
    target_exe.write_bytes(b"old")

    spawned = []
    monkeypatch.setattr(updater.subprocess, "Popen", lambda cmd, **kw: spawned.append((cmd, kw)))
    updater.apply_on_restart(updater.StagedUpdate("9.9.9", staged_exe), target_exe=target_exe, pid=4242)
    assert len(spawned) == 1
    cmd, _kw = spawned[0]
    assert cmd[0] == "cmd.exe"
    assert "4242" in cmd
    assert (stage / "apply_update.cmd").is_file()

    old = tmp_path / "Vaultline.exe.old"
    old.write_bytes(b"stale")
    updater.cleanup_old_files(target_exe)
    assert not old.exists()
