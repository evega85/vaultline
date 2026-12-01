"""Start menu shortcut: made once, remade when the exe moves, removed when unticked."""
import os
import sys

import pytest

from vaultline import startmenu
from vaultline.config import Config


@pytest.fixture
def menu(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(startmenu, "supported", lambda: True)
    monkeypatch.setattr(startmenu, "exe_path", lambda: r"C:\Apps\Vaultline.exe")
    monkeypatch.setattr(Config, "save", lambda self: None)
    writes = []

    def fake_write(lnk=None, exe=None):
        lnk = lnk or startmenu.shortcut_path()
        writes.append(startmenu.exe_path())
        os.makedirs(os.path.dirname(lnk), exist_ok=True)
        open(lnk, "w").close()
        return True

    monkeypatch.setattr(startmenu, "write", fake_write)

    class _Now:  # run the background write straight away
        def __init__(self, target, daemon=None):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr("threading.Thread", _Now)
    return writes


def test_made_once_then_left_alone(menu):
    c = Config()
    startmenu.start(c)
    startmenu.start(c)
    assert menu == [r"C:\Apps\Vaultline.exe"]
    assert c.start_menu_target == r"C:\Apps\Vaultline.exe"


def test_remade_when_exe_moves_or_shortcut_deleted(menu, monkeypatch):
    c = Config()
    startmenu.start(c)
    monkeypatch.setattr(startmenu, "exe_path", lambda: r"D:\Elsewhere\Vaultline.exe")
    startmenu.start(c)
    startmenu.remove(c)  # deleted by hand / unticked
    c.start_menu = True
    startmenu.start(c)
    assert len(menu) == 3


def test_unticked_means_no_shortcut(menu):
    c = Config(start_menu=False)
    startmenu.start(c)
    assert menu == []


def test_source_run_never_makes_one(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert startmenu.supported() is False  # not the packaged exe
    assert startmenu.needed(Config()) is False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows shortcut")
def test_real_shortcut_points_at_exe(tmp_path):
    lnk = tmp_path / "Odd 'name' $x.lnk"
    assert startmenu.write(str(lnk), sys.executable)
    assert lnk.stat().st_size > 0
