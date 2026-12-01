"""A Start menu shortcut, so Windows Search finds Vaultline after it's been quit.

Vaultline ships as one portable exe with no installer, so the exe makes its own shortcut
(per user, no admin needed) when it starts, and remakes it if the exe has moved. Only the
packaged exe does this, like autostart. The shortcut is written by PowerShell's WScript.Shell
with the paths passed as environment variables, never pasted into the command.
"""
from __future__ import annotations

import os
import subprocess
import sys

from . import APP_NAME

_PS = ("$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:VL_LNK); "
       "$s.TargetPath = $env:VL_EXE; $s.WorkingDirectory = $env:VL_DIR; "
       "$s.IconLocation = $env:VL_EXE + ',0'; $s.Description = $env:VL_NAME; $s.Save()")


def supported() -> bool:
    # Its own check, not autostart.supported(): tests fake that one, and a source run once pointed
    # the real Start menu shortcut at python.exe (2026-11-30).
    return sys.platform == "win32" and bool(getattr(sys, "frozen", False))


def shortcut_path() -> str:
    return os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs",
                        f"{APP_NAME}.lnk")


def exe_path() -> str:
    return os.path.abspath(sys.executable)


def needed(config) -> bool:
    """Quick check (UI thread): wanted, and missing or made for an exe somewhere else."""
    if not (supported() and config.start_menu):
        return False
    return not (os.path.exists(shortcut_path())
                and os.path.normcase(config.start_menu_target) == os.path.normcase(exe_path()))


def start(config) -> None:
    """At startup: if needed, note the exe in config (saved here, on the UI thread) and write the
    shortcut on a background thread, since PowerShell is slow to start. A failed write is retried
    on the next start while the shortcut is missing."""
    if not needed(config):
        return
    import threading
    config.start_menu_target = exe_path()
    config.save()
    threading.Thread(target=write, daemon=True).start()


def write(lnk: str | None = None, exe: str | None = None) -> bool:
    lnk, exe = lnk or shortcut_path(), exe or exe_path()
    env = dict(os.environ, VL_LNK=lnk, VL_EXE=exe, VL_DIR=os.path.dirname(exe), VL_NAME=APP_NAME)
    try:
        done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS],
                              env=env, capture_output=True, timeout=30,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and os.path.exists(lnk)


def remove(config) -> None:
    """Take the shortcut out (the user unticked it in Settings)."""
    try:
        os.remove(shortcut_path())
    except OSError:
        pass
    config.start_menu_target = ""
