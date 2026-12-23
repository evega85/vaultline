"""Offline copy: the last good copy of a database opens read-only when the file can't be read."""
import pytest

from vaultline.vault import EntryEdit, Vault, VaultError, create_vault, offline_copy_path

PW = "a long secret 1"


def _vault(db, tmp_path):
    return Vault(str(db), PW, None, tmp_path / "backups")


def _edit(title):
    return EntryEdit(None, title, "user", "pw", "", "", None)


def test_copy_is_kept_and_opens_read_only_when_the_file_is_gone(tmp_path):
    db = tmp_path / "Drive" / "a.kdbx"
    db.parent.mkdir()
    create_vault(str(db), PW)
    v = _vault(db, tmp_path)
    v.open()
    v.save([_edit("Bank")])
    assert offline_copy_path(db, tmp_path / "backups").exists()

    db.unlink()  # the drive isn't there (no internet at start-up)
    v2 = _vault(db, tmp_path)
    v2._read_disk = lambda: (_ for _ in ()).throw(VaultError("gone"))  # skip the 5 s of retries
    snap = v2.open()
    assert snap.offline and any(e.title == "Bank" for e in snap.entries)
    with pytest.raises(VaultError, match="offline"):
        v2.save([_edit("Other")])


def test_leaves_offline_mode_when_the_file_returns(tmp_path):
    db = tmp_path / "a.kdbx"
    create_vault(str(db), PW)
    v = _vault(db, tmp_path)
    v.open()
    data = db.read_bytes()
    db.unlink()
    v2 = _vault(db, tmp_path)
    v2._read_disk = lambda: (_ for _ in ()).throw(VaultError("gone"))
    v2.open()
    del v2._read_disk  # the real reader again; the file just isn't there yet
    assert v2.reload_if_changed() is None and v2.offline  # still not there
    db.write_bytes(data)
    snap = v2.reload_if_changed()
    assert snap is not None and not snap.offline and not v2.offline
    v2.save([_edit("Works again")])  # saving is back


def test_no_copy_means_the_normal_error(tmp_path):
    v = _vault(tmp_path / "missing.kdbx", tmp_path)
    v._read_disk = lambda: (_ for _ in ()).throw(VaultError("gone"))
    with pytest.raises(VaultError):
        v.open()


def test_wrong_password_is_still_refused_on_the_copy(tmp_path):
    db = tmp_path / "a.kdbx"
    create_vault(str(db), PW)
    _vault(db, tmp_path).open()
    db.unlink()
    bad = Vault(str(db), "wrong password 9", None, tmp_path / "backups")
    bad._read_disk = lambda: (_ for _ in ()).throw(VaultError("gone"))
    with pytest.raises(Exception, match="(?i)password"):
        bad.open()
