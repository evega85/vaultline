"""Lightweight self-updater using GitHub Releases + SHA256SUMS.txt."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import APP_NAME, __version__
from .config import DATA_DIR

GITHUB_REPO = "evega85/vaultline"
_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
_EXE_NAME = "Vaultline.exe"
_CLI_NAME = "vaultline-cli.exe"
_SUMS_NAME = "SHA256SUMS.txt"
_CHUNK = 65536
_TIMEOUT = 15.0


class UpdateError(RuntimeError):
    """Raised when checking, downloading, or verifying an update fails."""


@dataclass(frozen=True)
class UpdateInfo:
    version: str
    tag: str
    exe_url: str
    sums_url: str
    cli_url: str = ""
    release_url: str = ""


@dataclass(frozen=True)
class StagedUpdate:
    version: str
    exe_path: Path
    cli_path: Path | None = None


def parse_version(text: str) -> tuple[int, ...]:
    """Parse 'v1.5.0' or '1.5.0' into a comparable int tuple; () if prerelease or invalid."""
    s = (text or "").strip().lstrip("vV")
    if not s or "-" in s or "+" in s:
        return ()
    parts: list[int] = []
    for tok in s.split("."):
        if not tok.isdigit():
            return ()
        parts.append(int(tok))
    return tuple(parts)


def is_newer(remote_tag: str, current: str = __version__) -> bool:
    """True when remote_tag is strictly newer than current."""
    r = parse_version(remote_tag)
    c = parse_version(current)
    return bool(r and c and r > c)


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse 'sha256sum' lines ('<hex>  <filename>') into {filename: lower_hex}."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts[0].lower(), parts[1].strip().lstrip("*")
        if len(digest) == 64 and all(ch in "0123456789abcdef" for ch in digest):
            out[Path(name).name] = digest
    return out


def _open_https(url: str, accept: str = "*/*", timeout: float = _TIMEOUT):
    if not url.startswith("https://"):
        raise UpdateError(f"Refusing non-HTTPS update URL: {url}")
    req = urllib.request.Request(
        url,
        headers={"Accept": accept, "User-Agent": f"{APP_NAME}/{__version__}"},
    )
    return urllib.request.urlopen(req, timeout=timeout)


def check_latest(repo: str = GITHUB_REPO, current: str = __version__,
                 timeout: float = _TIMEOUT) -> UpdateInfo | None:
    """Return UpdateInfo if a newer release with Vaultline.exe + SHA256SUMS.txt exists, else None."""
    api = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        with _open_https(api, accept="application/vnd.github+json", timeout=timeout) as resp:
            data = json.loads(resp.read(262144).decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise UpdateError(f"Could not check for updates: {exc}") from exc

    if data.get("draft") or data.get("prerelease"):
        return None
    tag = str(data.get("tag_name") or "")
    if not is_newer(tag, current):
        return None

    assets = {str(a.get("name") or ""): str(a.get("browser_download_url") or "")
              for a in (data.get("assets") or []) if isinstance(a, dict)}
    exe_url = assets.get(_EXE_NAME, "")
    sums_url = assets.get(_SUMS_NAME, "")
    if not exe_url or not sums_url:
        return None
    return UpdateInfo(
        version=tag.lstrip("vV"),
        tag=tag,
        exe_url=exe_url,
        sums_url=sums_url,
        cli_url=assets.get(_CLI_NAME, ""),
        release_url=str(data.get("html_url") or ""),
    )


def _download_verified(url: str, dest: Path, expected_sha256: str, timeout: float = 60.0) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    h = hashlib.sha256()
    try:
        with _open_https(url, timeout=timeout) as resp, open(part, "wb") as fh:
            while True:
                chunk = resp.read(_CHUNK)
                if not chunk:
                    break
                h.update(chunk)
                fh.write(chunk)
        actual = h.hexdigest().lower()
        if actual != expected_sha256.lower():
            raise UpdateError(f"Checksum mismatch for {dest.name}")
        os.replace(part, dest)
        return dest
    except Exception as exc:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(exc, UpdateError):
            raise
        raise UpdateError(f"Download failed for {dest.name}: {exc}") from exc


def download_and_verify(info: UpdateInfo, staging_dir: Path | None = None,
                        target_exe: Path | None = None) -> StagedUpdate:
    """Download SHA256SUMS.txt and the new exe(s) into staging_dir and verify their SHA-256."""
    stage = staging_dir or (DATA_DIR / "updates")
    stage.mkdir(parents=True, exist_ok=True)
    try:
        with _open_https(info.sums_url, timeout=_TIMEOUT) as resp:
            sums_text = resp.read(65536).decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError) as exc:
        raise UpdateError(f"Could not download checksums: {exc}") from exc

    sums = parse_sha256sums(sums_text)
    exe_hash = sums.get(_EXE_NAME)
    if not exe_hash:
        raise UpdateError(f"{_EXE_NAME} missing from {_SUMS_NAME}")

    exe_path = _download_verified(info.exe_url, stage / _EXE_NAME, exe_hash)

    cli_path: Path | None = None
    exe_dir = (target_exe or Path(sys.executable)).parent
    cli_hash = sums.get(_CLI_NAME)
    if info.cli_url and cli_hash and (exe_dir / _CLI_NAME).is_file():
        cli_path = _download_verified(info.cli_url, stage / _CLI_NAME, cli_hash)

    return StagedUpdate(version=info.version, exe_path=exe_path, cli_path=cli_path)


_SWAP_CMD = """@echo off
setlocal
set "PID=%~1"
set "SRC=%~2"
set "DST=%~3"
set "CLI_SRC=%~4"
set "CLI_DST=%~5"
:wait
tasklist /FI "PID eq %PID%" 2>NUL | find /I "%PID%" >NUL
if not errorlevel 1 (
    timeout /t 1 /nobreak >NUL
    goto wait
)
move /Y "%DST%" "%DST%.old" >NUL 2>&1
move /Y "%SRC%" "%DST%" >NUL 2>&1
if errorlevel 1 (
    move /Y "%DST%.old" "%DST%" >NUL 2>&1
    exit /b 1
)
if not "%CLI_SRC%"=="" if exist "%CLI_SRC%" (
    move /Y "%CLI_DST%" "%CLI_DST%.old" >NUL 2>&1
    move /Y "%CLI_SRC%" "%CLI_DST%" >NUL 2>&1
)
start "" "%DST%"
del "%~f0" >NUL 2>&1
"""


def can_self_update() -> bool:
    """True when running as a packaged Windows executable."""
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def apply_on_restart(staged: StagedUpdate, target_exe: Path | None = None,
                     pid: int | None = None) -> None:
    """Spawn a detached helper that waits for this process to exit, swaps the exe, and relaunches."""
    dst = target_exe or Path(sys.executable)
    if not can_self_update() and target_exe is None:
        raise UpdateError("Self-update is only available in the packaged Vaultline.exe.")
    script = staged.exe_path.parent / "apply_update.cmd"
    script.write_text(_SWAP_CMD, encoding="ascii")
    cli_src = str(staged.cli_path) if staged.cli_path else ""
    cli_dst = str(dst.parent / _CLI_NAME) if staged.cli_path else ""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(
        ["cmd.exe", "/c", str(script), str(pid or os.getpid()),
         str(staged.exe_path), str(dst), cli_src, cli_dst],
        creationflags=flags,
        close_fds=True,
    )


def cleanup_old_files(exe_path: Path | None = None) -> None:
    """Best-effort removal of .old backup left by a previous self-update."""
    if not can_self_update() and exe_path is None:
        return
    dst = exe_path or Path(sys.executable)
    for p in (dst.with_name(dst.name + ".old"), dst.parent / (_CLI_NAME + ".old")):
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
