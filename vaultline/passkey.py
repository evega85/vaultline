"""Passkeys stored the KeePassXC way (KPEX_PASSKEY_* fields), as KeePassium and KeePassXC read them.

Vaultline never shows, uses or hands out these fields. This module only checks that an entry's passkey is
in the form the other apps accept and, when asked, repairs the layout (never the key itself):
- KeePassium lists a passkey only if all five fields are there and none is empty.
- The private key must be a standard PEM (header line, base64 in 64-character lines, footer line): Apple's
  CryptoKit refuses a PEM written on one line, which is how KeePassXC's Bitwarden importer (and ours
  before 2026-11-28) wrote it.
- The credential id and user handle are base64url. Bitwarden keeps credential ids either as a UUID or as
  "b64." followed by base64url; the second form used to be copied as it was.
Problems and fixes are described without values.
"""
from __future__ import annotations

import base64
import re

CREDENTIAL_ID = "KPEX_PASSKEY_CREDENTIAL_ID"
PRIVATE_KEY = "KPEX_PASSKEY_PRIVATE_KEY_PEM"
RELYING_PARTY = "KPEX_PASSKEY_RELYING_PARTY"
USERNAME = "KPEX_PASSKEY_USERNAME"
USER_HANDLE = "KPEX_PASSKEY_USER_HANDLE"
FIELDS = (CREDENTIAL_ID, PRIVATE_KEY, RELYING_PARTY, USERNAME, USER_HANDLE)
PROTECTED = {CREDENTIAL_ID: True, PRIVATE_KEY: True, RELYING_PARTY: False, USERNAME: False, USER_HANDLE: True}

PEM_HEADER = "-----BEGIN PRIVATE KEY-----"
PEM_FOOTER = "-----END PRIVATE KEY-----"
_B64URL = re.compile(r"^[A-Za-z0-9_-]+$")
_NAMES = {CREDENTIAL_ID: "credential id", PRIVATE_KEY: "private key", RELYING_PARTY: "website (relying party)",
          USERNAME: "passkey username", USER_HANDLE: "user handle"}


def has_passkey(fields: dict[str, str]) -> bool:
    return any(k in fields for k in FIELDS)


def is_b64url(text: str) -> bool:
    return bool(_B64URL.match(text)) and len(text) % 4 != 1


def _unb64(text: str) -> bytes | None:
    s = re.sub(r"\s+", "", text).replace("-", "+").replace("_", "/")
    try:
        return base64.b64decode(s + "=" * (-len(s) % 4), validate=True)
    except ValueError:
        return None


def pem_from_der(der: bytes) -> str:
    body = base64.b64encode(der).decode()
    return "\n".join([PEM_HEADER, *(body[i:i + 64] for i in range(0, len(body), 64)), PEM_FOOTER])


def standard_pem(text: str) -> str | None:
    """The key as a standard PEM, or None when it can't be read as a PKCS#8 private key."""
    t = (text or "").strip()
    if not (t.startswith(PEM_HEADER) and t.endswith(PEM_FOOTER)):
        return None
    der = _unb64(t[len(PEM_HEADER):len(t) - len(PEM_FOOTER)])
    if not der or der[0] != 0x30:  # a DER SEQUENCE
        return None
    return pem_from_der(der)


def credential_id(text: str) -> str:
    """Bitwarden's credentialId as base64url: a UUID (hex) becomes its 16 bytes, "b64.<base64url>" loses
    its prefix. Anything else is returned unchanged."""
    t = (text or "").strip()
    if t.startswith("b64."):
        return t[4:]
    hexed = t.replace("-", "")
    if len(hexed) == 32 and re.fullmatch(r"[0-9A-Fa-f]{32}", hexed):
        return base64.urlsafe_b64encode(bytes.fromhex(hexed)).decode().rstrip("=")
    return t


def repaired(fields: dict[str, str]) -> dict[str, str]:
    """Field -> new value for what can be repaired without guessing; {} when nothing needs it.
    `fields` is the entry's String fields (UserName included)."""
    out = {}
    if not has_passkey(fields):
        return out
    pem = fields.get(PRIVATE_KEY, "")
    good = standard_pem(pem)
    if good and good != pem.strip().replace("\r\n", "\n"):
        out[PRIVATE_KEY] = good
    cid = fields.get(CREDENTIAL_ID, "")
    if cid.startswith("b64.") and is_b64url(cid[4:]):
        out[CREDENTIAL_ID] = cid[4:]
    if not fields.get(USERNAME, "").strip() and fields.get("UserName", "").strip():
        out[USERNAME] = fields["UserName"].strip()
    return out


def problems(fields: dict[str, str]) -> list[str]:
    """What stops KeePassium/KeePassXC from using this entry's passkey, without values. [] = fine."""
    if not has_passkey(fields):
        return []
    out = []
    for key in FIELDS:
        if not fields.get(key, "").strip():
            out.append(f"no {_NAMES[key]}")
    pem = fields.get(PRIVATE_KEY, "")
    if pem.strip():
        good = standard_pem(pem)
        if good is None:
            out.append("private key can't be read")
        elif good != pem.strip().replace("\r\n", "\n"):
            out.append("private key not in standard PEM lines")
    for key in (CREDENTIAL_ID, USER_HANDLE):
        val = fields.get(key, "").strip()
        if val and not is_b64url(val):
            out.append(f"{_NAMES[key]} isn't base64url")
    return out


def fix_descriptions(fields: dict[str, str]) -> list[str]:
    """What `repaired` would change, without values."""
    out = []
    fix = repaired(fields)
    if PRIVATE_KEY in fix:
        out.append("rewrite private key as standard PEM")
    if CREDENTIAL_ID in fix:
        out.append("drop Bitwarden's b64. prefix from credential id")
    if USERNAME in fix:
        out.append("set passkey username from the login's username")
    return out


def from_bitwarden(cred: dict, login_username: str = "") -> list[tuple[str, str, bool]]:
    """KPEX fields for one Bitwarden fido2Credentials item, already in the form the other apps accept."""
    out = []
    if cred.get("credentialId"):
        out.append((CREDENTIAL_ID, credential_id(str(cred["credentialId"])), True))
    if cred.get("keyValue"):
        der = _unb64(str(cred["keyValue"]))
        if der:
            out.append((PRIVATE_KEY, pem_from_der(der), True))
    out.append((USERNAME, str(cred.get("userName") or "").strip() or login_username.strip(), False))
    out.append((RELYING_PARTY, str(cred.get("rpId") or ""), False))
    if cred.get("userHandle"):
        out.append((USER_HANDLE, str(cred["userHandle"]), True))
    return out
