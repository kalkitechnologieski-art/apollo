"""The sealed-secret round trip: envelope -> VARBINARY columns -> shape -> open -> a live code verifies.

These helpers are the whole of MFA and most of Connect. Every functional suite injects dict-backed
users and credentials that already carry `totp_sealed`, so nothing proved that the row a real
`SELECT` returns can be turned back into a secret. It could not, in four independent ways: `_parts`
decoded with a base64 dialect the envelope never emits, returned a positional triple for two tables
that disagree on column order, `_envelope` re-encoded with padded standard base64 that `b64d`
refuses outright and looked for `_iv` on the bare `org_credentials` columns, and `_shape_user`
emitted neither `totp_sealed` nor `totp_verified_at`. Every correct code answered `mfa_invalid`, a
founder's `mfa_pending` never cleared, and no credential could ever be read back.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.core.security import (
    Envelope,
    SealedSecretInvalid,
    b64d,
    b64e,
    new_totp_secret,
    recovery_codes,
    totp_valid,
)
from app.services.credentials import CredentialVault
from app.services.control_store import _envelope, _hydrate_credential, _parts, _shape_user

USER_ID = "11111111-0000-4000-8000-000000000a01"
OTHER_ID = "22222222-0000-4000-8000-000000000b02"
CRED_ID = "33333333-0000-4000-8000-000000000c03"
ORG8 = "t201s5bu"
NOW = 1_797_000_000


def _vault() -> CredentialVault:
    return CredentialVault(Envelope("ab" * 32))


def _row(*, state: str, secret: str | None = None, user_id: str = USER_ID) -> dict[str, Any]:
    """A row shaped exactly like the control store's SELECT: envelope split across byte columns."""
    if secret is None:
        return {"id": user_id, "email": "owner@kalki.in", "status": "active", "totp_state": "none",
                "totp_ct": None, "totp_iv": None, "totp_tag": None, "updated_at": NOW}
    parts = _parts(_vault().seal_totp(user_id=user_id, secret=secret))
    assert parts is not None, "a freshly sealed secret must be storable"
    return {"id": user_id, "email": "owner@kalki.in", "status": "active", "totp_state": state,
            "totp_ct": parts["ct"], "totp_iv": parts["iv"], "totp_tag": parts["tag"], "updated_at": NOW}


def test_parts_decodes_the_dialect_the_envelope_actually_emits() -> None:
    """`b64e` is urlsafe and padding-free, so 12/16/32 raw bytes arrive as 16/22/43 characters."""
    sealed = _vault().seal_totp(user_id=USER_ID, secret=new_totp_secret())
    parts = _parts(sealed)
    assert parts is not None
    assert (len(parts["iv"]), len(parts["tag"])) == (12, 16) and len(parts["ct"]) >= 16
    assert parts["ct"] == b64d(sealed["data"]) and parts["iv"] == b64d(sealed["iv"]) \
        and parts["tag"] == b64d(sealed["tag"])
    assert _envelope({"totp_ct": parts["ct"], "totp_iv": parts["iv"], "totp_tag": parts["tag"]},
                     "totp")["data"] == sealed["data"]


@pytest.mark.parametrize("mangled", [
    pytest.param({"iv": b64e(b"i" * 11), "data": b64e(b"c" * 32), "tag": b64e(b"t" * 16)},
                 id="iv-not-12-bytes"),
    pytest.param({"iv": b64e(b"i" * 12), "data": b64e(b"c" * 8), "tag": b64e(b"t" * 16)},
                 id="ct-below-floor"),
    pytest.param({"iv": b64e(b"i" * 12), "data": b64e(b"c" * 32), "tag": b64e(b"t" * 8)},
                 id="tag-not-16-bytes"),
    pytest.param({"iv": "////", "data": b64e(b"c" * 32), "tag": b64e(b"t" * 16)}, id="standard-alphabet"),
    pytest.param({"iv": b64e(b"i" * 12) + "==", "data": b64e(b"c" * 32), "tag": b64e(b"t" * 16)},
                 id="padded"),
    pytest.param({"data": b64e(b"c" * 32), "tag": b64e(b"t" * 16)}, id="missing-iv"),
])
def test_parts_refutes_a_paste(mangled: dict[str, str]) -> None:
    """A shape that cannot satisfy the column-length checks is refused, never written as-is."""
    assert _parts(mangled) is None


def test_a_sealed_secret_survives_the_columns() -> None:
    secret = new_totp_secret()
    principal = _shape_user(_row(state="enrolled", secret=secret), control_role="founder")
    assert principal["totp_sealed"], "the shaper must rebuild the envelope the vault reads"
    assert _vault().open_totp(principal) == secret


def test_a_live_code_verifies_against_the_stored_secret() -> None:
    import pyotp

    secret = new_totp_secret()
    principal = _shape_user(_row(state="enrolled", secret=secret), control_role="founder")
    assert totp_valid(_vault().open_totp(principal), pyotp.TOTP(secret).now())


def test_verified_clears_mfa_pending_and_enrolled_does_not() -> None:
    """tenancy.py derives `mfa_pending` from `totp_verified_at`, so only a verified state may set it."""
    verified = _shape_user(_row(state="verified", secret=new_totp_secret()), control_role=None)
    enrolled = _shape_user(_row(state="enrolled", secret=new_totp_secret()), control_role=None)
    unenrolled = _shape_user(_row(state="none"), control_role=None)
    assert verified["totp_verified_at"] == NOW and verified["mfa_verified"] is True
    assert enrolled["totp_verified_at"] is None and enrolled["totp_sealed"]
    assert unenrolled["totp_sealed"] is None and unenrolled["totp_verified_at"] is None


def test_a_sealed_secret_does_not_open_for_another_user() -> None:
    """AAD binds the secret to its row, so a mis-joined or copied ciphertext fails closed."""
    row = _row(state="verified", secret=new_totp_secret())
    stolen = _shape_user({**row, "id": OTHER_ID}, control_role="founder")
    with pytest.raises(SealedSecretInvalid):
        _vault().open_totp(stolen)


def test_an_org_credential_survives_the_bare_iv_ct_tag_columns() -> None:
    """`org_credentials` names its columns without a prefix and binds them as (iv, ct, tag)."""
    secret = "zernio-bearer-token-abcdef123456"
    parts = _parts(_vault().seal_credential(org8=ORG8, credential_id=CRED_ID, kind="zernio",
                                           label="wa-primary", secret=secret))
    assert parts is not None
    hydrated = _hydrate_credential({"id": CRED_ID, "org_id": ORG8, "org8": ORG8, "provider": "zernio",
                                    "kind": "zernio", "label": "wa-primary", "version": 1,
                                    "iv": parts["iv"], "ct": parts["ct"], "tag": parts["tag"],
                                    "created_at": NOW, "revoked_at": None})
    assert _vault().open_credential(hydrated) == secret


def test_every_recovery_code_survives_the_single_envelope() -> None:
    """Ten codes, one `recovery_ct`: burning one must leave the other nine readable."""
    vault = _vault()
    codes = recovery_codes(10)
    parts = _parts(vault.seal_recovery_bundle(user_id=USER_ID, codes=codes))
    assert parts is not None
    row = {"recovery_ct": parts["ct"], "recovery_iv": parts["iv"], "recovery_tag": parts["tag"]}

    hashes = vault.open_recovery_bundle(_envelope(row, "recovery"), user_id=USER_ID)
    assert hashes == sorted(vault.code_hash(user_id=USER_ID, code=c) for c in codes)

    burned = vault.code_hash(user_id=USER_ID, code=codes[0])
    kept = [h for h in hashes if h != burned]
    again = _parts(vault.seal_recovery_hashes(user_id=USER_ID, hashes=kept))
    assert again is not None
    reopened = vault.open_recovery_bundle(_envelope({"recovery_ct": again["ct"],
                                                     "recovery_iv": again["iv"],
                                                     "recovery_tag": again["tag"]}, "recovery"),
                                          user_id=USER_ID)
    assert reopened == kept and burned not in reopened and len(reopened) == 9
