"""Vaultline: a minimal dark KeePass (.kdbx) client for Windows."""
import getpass
import os
import sys
import tempfile

APP_NAME = "Vaultline"
__version__ = "1.8.1"


def pipe_name(kind: str) -> str:
    """Local pipe names, per Windows user. VAULTLINE_INSTANCE gives tests their own private names,
    so a test can never talk to the real running app."""
    instance = os.environ.get("VAULTLINE_INSTANCE", "").strip()
    return "-".join(p for p in (APP_NAME, instance, kind, getpass.getuser()) if p)


def pipe_address(kind: str) -> str:
    """Where the app listens and a client connects: the pipe's name on Windows; elsewhere the full path of
    a socket in the user's private runtime folder (the temp folder, as Qt does, when there is none)."""
    name = pipe_name(kind)
    if sys.platform == "win32":
        return name
    folder = os.environ.get("XDG_RUNTIME_DIR", "")
    if not (os.path.isabs(folder) and os.path.isdir(folder) and os.stat(folder).st_uid == os.getuid()):
        folder = tempfile.gettempdir()
    return os.path.join(folder, name)
