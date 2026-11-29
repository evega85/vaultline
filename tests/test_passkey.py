"""Passkeys in the form KeePassium and KeePassXC read (passkey.py): check, repair, Bitwarden import.
Keys are made-up bytes shaped like a DER SEQUENCE; nothing here is a real credential."""
from __future__ import annotations

import base64

from pykeepass import PyKeePass

from vaultline import bitwarden as bw, passkey as pk
from vaultline.cli_server import entry_meta
from vaultline.vault import ImportEntries, NormalizePasskeys, Vault, create_vault

from test_gui import PW  # noqa: F401

DER = b"\x30\x81\x87" + bytes(range(0x87))  # 138 bytes -> 184 base64 characters, three PEM lines
ONE_LINE = pk.PEM_HEADER + base64.b64encode(DER).decode() + pk.PEM_FOOTER  # how imports used to write it
CRED_RAW = b"made-up credential id"
CRED = base64.urlsafe_b64encode(CRED_RAW).decode().rstrip("=")
HANDLE = base64.urlsafe_b64encode(b"made-up user").decode().rstrip("=")


def strict_pem(text: str) -> bytes:
    """Read a PEM the way swift-crypto/CryptoKit does: header and footer on their own lines, base64 body in
    lines of 64 characters (the last may be shorter). Raises on anything else."""
    lines = [ln for ln in text.split("\n") if ln]
    assert lines[0] == pk.PEM_HEADER and lines[-1] == pk.PEM_FOOTER, "header/footer not on their own lines"
    body = lines[1:-1]
    assert body and all(len(ln) == 64 for ln in body[:-1]) and 0 < len(body[-1]) <= 64, "body not in 64-char lines"
    return base64.b64decode("".join(body), validate=True)


def good_fields(**over) -> dict[str, str]:
    f = {"UserName": "alex", pk.CREDENTIAL_ID: CRED, pk.PRIVATE_KEY: pk.pem_from_der(DER),
         pk.RELYING_PARTY: "passkey.example", pk.USERNAME: "alex", pk.USER_HANDLE: HANDLE}
    f.update(over)
    return {k: v for k, v in f.items() if v is not None}


def test_standard_pem_reads_strictly():
    assert strict_pem(pk.pem_from_der(DER)) == DER
    try:
        strict_pem(ONE_LINE)
    except AssertionError:
        pass
    else:
        raise AssertionError("a one-line PEM must fail the strict reader")
    assert pk.standard_pem(ONE_LINE) == pk.pem_from_der(DER)
    assert pk.standard_pem("-----BEGIN") is None and pk.standard_pem(pk.PEM_HEADER + "AAAA" + pk.PEM_FOOTER) is None


def test_credential_ids():
    assert pk.credential_id("a3e15f8b-27c1-42ae-90cf-a615ad87854f") == "o-FfiyfBQq6Qz6YVrYeFTw"
    assert pk.credential_id("b64." + CRED) == CRED
    assert pk.is_b64url(CRED) and not pk.is_b64url("b64." + CRED)


def test_problems_and_repair_without_values():
    assert pk.problems({"UserName": "alex", "Password": "x"}) == [] and not pk.repaired({"UserName": "a"})
    assert pk.problems(good_fields()) == [] and pk.repaired(good_fields()) == {}
    bad = good_fields(**{pk.PRIVATE_KEY: ONE_LINE, pk.CREDENTIAL_ID: "b64." + CRED, pk.USERNAME: ""})
    probs = pk.problems(bad)
    assert "private key not in standard PEM lines" in probs and "credential id isn't base64url" in probs
    assert "no passkey username" in probs
    fix = pk.repaired(bad)
    assert strict_pem(fix[pk.PRIVATE_KEY]) == DER and fix[pk.CREDENTIAL_ID] == CRED and fix[pk.USERNAME] == "alex"
    assert pk.problems({**bad, **fix}) == []
    text = repr(probs) + repr(pk.fix_descriptions(bad))
    assert CRED not in text and base64.b64encode(DER).decode()[:20] not in text
    # Not guessable: a missing user handle is reported, never made up
    assert pk.problems(good_fields(**{pk.USER_HANDLE: None})) == ["no user handle"]
    assert pk.USER_HANDLE not in pk.repaired(good_fields(**{pk.USER_HANDLE: None}))


def test_bitwarden_import_writes_what_keepassium_reads():
    item = {"type": 1, "name": "Passkey site", "login": {
        "username": "alex", "uris": [{"uri": "https://passkey.example"}],
        "fido2Credentials": [{"credentialId": "b64." + CRED,
                              "keyValue": base64.urlsafe_b64encode(DER).decode().rstrip("="),
                              "userName": None, "rpId": "passkey.example", "userHandle": HANDLE}]}}
    it = bw.items({"encrypted": False, "items": [item]})[0]
    f = {k: v for k, v, _p in it.fields}
    assert strict_pem(f[pk.PRIVATE_KEY]) == DER and f[pk.CREDENTIAL_ID] == CRED
    assert f[pk.USERNAME] == "alex" and pk.problems({"UserName": "alex", **f}) == []
    prot = {k: p for k, _v, p in it.fields}
    assert prot[pk.PRIVATE_KEY] and prot[pk.CREDENTIAL_ID] and prot[pk.USER_HANDLE] and not prot[pk.USERNAME]


def test_repair_in_a_database(tmp_path):
    db = tmp_path / "pk.kdbx"
    create_vault(str(db), PW)
    kp = PyKeePass(str(db), password=PW)
    e = kp.add_entry(kp.root_group, "Passkey site", "alex", "pw", url="https://passkey.example")
    for key, value in good_fields(**{pk.PRIVATE_KEY: ONE_LINE, pk.CREDENTIAL_ID: "b64." + CRED,
                                     pk.USERNAME: ""}).items():
        if key != "UserName" and value:
            e._set_string_field(key, value, pk.PROTECTED[key])
    ok = kp.add_entry(kp.root_group, "Fine", "bo", "pw")
    for key, value in good_fields().items():
        if key != "UserName":
            ok._set_string_field(key, value, pk.PROTECTED[key])
    kp.save()

    v = Vault(str(db), PW, None, tmp_path / "bk")
    snap = v.open()
    views = {x.title: x for x in snap.entries}
    assert views["Passkey site"].has_passkey and views["Passkey site"].passkey_fixes
    assert views["Fine"].has_passkey and not views["Fine"].passkey_problems
    meta = entry_meta(views["Passkey site"])
    assert meta["passkey"]["problems"] and CRED not in repr(meta) and "BEGIN" not in repr(meta)

    snap, _ = v.save([NormalizePasskeys([views["Passkey site"].uuid, views["Fine"].uuid])])
    views = {x.title: x for x in snap.entries}
    assert not views["Passkey site"].passkey_problems and not views["Passkey site"].passkey_fixes
    e = PyKeePass(str(db), password=PW).find_entries(title="Passkey site", first=True)
    assert strict_pem(e.get_custom_property(pk.PRIVATE_KEY)) == DER  # same key, new lines
    assert e.get_custom_property(pk.CREDENTIAL_ID) == CRED and e.get_custom_property(pk.USERNAME) == "alex"
    assert e.is_custom_property_protected(pk.PRIVATE_KEY) and e.is_custom_property_protected(pk.CREDENTIAL_ID)
    assert len(e.history) == 1  # the old version is kept
    fine = PyKeePass(str(db), password=PW).find_entries(title="Fine", first=True)
    assert len(fine.history) == 0  # nothing to repair, not touched
