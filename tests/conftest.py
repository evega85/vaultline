import os
import sys

# Private pipe names for this test run, so tests can never reach the real running Vaultline.
os.environ["VAULTLINE_INSTANCE"] = f"test{os.getpid()}"
# No windows on screen while tests run (set QT_QPA_PLATFORM=windows to watch them).
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_user_files(tmp_path, monkeypatch):
    """Tests never touch the user's real files: the Start menu shortcut (one run once pointed it at
    python.exe), config.json, or the backups folder (test vaults' backups landed there, 2026-11-30).
    A test that sets its own paths still overrides these."""
    from vaultline import config as cfgmod, controller as ctlmod, startmenu
    monkeypatch.setattr(startmenu, "shortcut_path", lambda: str(tmp_path / "StartMenu" / "Vaultline.lnk"))
    monkeypatch.setattr(cfgmod, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(cfgmod, "CONFIG_FILE", tmp_path / "cfg" / "config.json")
    monkeypatch.setattr(ctlmod, "BACKUP_DIR", tmp_path / "backups")


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication(sys.argv)


# On CI the test process crashes (access violation) while Qt's DLLs unload, after every test has
# passed, so the step fails. There, once pytest has printed its result, end the process with that
# result straight away. (Linux crashes there now and then too, on CI or not.) TerminateProcess skips DLL unloading; os._exit doesn't.
_exit_status = None


def pytest_sessionfinish(session, exitstatus):
    global _exit_status
    _exit_status = int(exitstatus)


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config):
    if _exit_status is None or not (os.environ.get("CI") or sys.platform.startswith("linux")):
        return
    print(f"pytest session status: {_exit_status}")
    sys.stdout.flush()
    sys.stderr.flush()
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32")  # own copy, so these types don't leak into other ctypes users
        k32.GetCurrentProcess.restype = wintypes.HANDLE  # untyped, the -1 pseudo-handle is cut to 32 bits
        k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateProcess(k32.GetCurrentProcess(), _exit_status)
    os._exit(_exit_status)


def dispose(*objs) -> None:
    """End Qt objects a test made (controllers, windows) now, on this thread. Left to Python's garbage
    collector, one could be destroyed later on a vault worker thread, which Qt doesn't allow (crash)."""
    import gc

    import shiboken6
    from PySide6.QtWidgets import QApplication
    for o in objs:
        if o is not None and shiboken6.isValid(o):
            if hasattr(o, "shutdown"):
                o.shutdown()
            shiboken6.delete(o)
    QApplication.processEvents()
    gc.collect()
