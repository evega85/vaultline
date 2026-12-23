"""Off Windows the command line reaches the app through a socket in the user's private runtime folder."""
import os
import socket
import sys

import pytest

from vaultline import cli, pipe_address

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Windows uses a named pipe")


def test_address_is_in_the_private_runtime_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert os.path.dirname(pipe_address("cli")) == str(tmp_path)
    for bad in ("", "relative", str(tmp_path / "missing")):
        monkeypatch.setenv("XDG_RUNTIME_DIR", bad)
        assert os.path.isabs(pipe_address("cli")) and os.path.isdir(os.path.dirname(pipe_address("cli")))


def test_app_not_running(tmp_path, monkeypatch):
    path = str(tmp_path / "s")
    monkeypatch.setattr(cli, "PIPE", path)
    with pytest.raises(cli.CliFailure, match="isn't running"):
        cli.call("status")
    with socket.socket(socket.AF_UNIX) as s:  # a socket file left behind by a crash
        s.bind(path)
    with pytest.raises(cli.CliFailure, match="isn't running"):
        cli.call("status")


def test_silent_app_and_another_users_socket(tmp_path, monkeypatch):
    path = str(tmp_path / "s")
    monkeypatch.setattr(cli, "PIPE", path)
    with socket.socket(socket.AF_UNIX) as s:
        s.bind(path)
        s.listen()
        with pytest.raises(cli.CliFailure, match="Timed out"):
            cli.call("status", timeout=0.2)
        if hasattr(socket, "SO_PEERCRED"):
            real = os.getuid()
            monkeypatch.setattr(cli.os, "getuid", lambda: real + 1)
            with pytest.raises(cli.CliFailure, match="Another user"):
                cli.call("status")


def test_only_the_user_can_open_the_socket(qapp, monkeypatch, tmp_path):
    from PySide6.QtCore import QObject, Signal
    from vaultline import cli_server

    class Controller(QObject):
        locked, pin_locked, applied = Signal(), Signal(), Signal()
    path = tmp_path / "s"
    monkeypatch.setattr(cli_server, "PIPE_NAME", str(path))
    ctl = Controller()
    server = cli_server.CliServer(ctl)
    assert server.server.isListening() and path.stat().st_mode & 0o077 == 0
    server.server.close()
