"""Windows drive-letter AutoOpen paths resolve to the mounted drive on Linux."""
import os

import pytest

from vaultline.multivault import resolve_path

pytestmark = pytest.mark.skipif(os.name == "nt", reason="drive letters are native on Windows")


def test_g_drive_maps_to_google_drive():
    got = resolve_path(r"G:\Vaults\Shared\Sam\Sam.kdbx", "/x/main.kdbx")
    assert got == os.path.expanduser("~/Google Drive/Vaults/Shared/Sam/Sam.kdbx")


def test_unmapped_drive_and_relative_paths_unchanged():
    assert resolve_path("sub/a.kdbx", "/x/main.kdbx") == "/x/sub/a.kdbx"
    assert resolve_path("Z:/a.kdbx", "/x/main.kdbx") == "/x/Z:/a.kdbx"
