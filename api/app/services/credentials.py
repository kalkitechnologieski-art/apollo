"""Secret storage: org credentials, TOTP secrets, recovery codes.

AES-256-GCM with a per-row IV and AAD bound to the row identity — the in-house mail-layer
pattern. Copying a ciphertext to another org, another label or another version fails the tag
check rather than decrypting to something plausible, which is the property that makes a
mis-joined row *safe* instead of *confusing*.
"""

from __future__ import annotations

import json
from typing import Any

from app.core.security import Envelope, SealedSecretInvalid, sha256_hex

KIND_EMAIL = "credential"
KIND_TOTP = "totp"
KIND_RECOVERY = "recovery"


class CredentialVault:
    def __init__(self, envelope: Envelope) -> None:
        self._env = envelope

    # -- org credentials -----------------------------------------------------------

    def seal_credential(self, *, org8: str, credential_id: str, kind: str, label: str, secret: str) -> dict[str, str]:
        _reject_shape(secret)
        return self._env.seal(secret, purpose=KIND_EMAIL, aad=self._cred_aad(org8, credential_id, kind, label, 1))

    def open_credential(self, row: dict[str, Any]) -> str:
        aad = self._cred_aad(str(row["org8"]), str(row["id"]), str(row["kind"]), str(row["label"]),
                            int(row.get("version") or 1))
        return self._env.open(dict(row.get("sealed") or {}), purpose=KIND_EMAIL, aad=aad)

    @staticmethod
    def _cred_aad(org8: str, credential_id: str, kind: str, label: str, version: int) -> str:
        return f"{org8}|{kind}|{credential_id}|{label}|v{version}"

    # -- TOTP ------------------------------------------------------------------------

    def seal_totp(self, *, user_id: str, secret: str) -> dict[str, str]:
        return self._env.seal(secret, purpose=KIND_TOTP, aad=f"totp|{user_id}")

    def open_totp(self, user_row: dict[str, Any]) -> str:
        sealed = user_row.get("totp_sealed")
        if not sealed:
            raise SealedSecretInvalid("absent")
        return self._env.open(dict(sealed), purpose=KIND_TOTP, aad=f"totp|{user_row['id']}")

    # -- recovery codes: store a hash of the code, seal nothing reversible --------------
    # A recovery code is already a high-entropy secret; the row keeps only its SHA-256 so a
    # stolen table cannot be used, while the AAD still binds the bundle to the user. `users`
    # has a single `recovery_ct`, so the whole set lives in one envelope and burning a code
    # rewrites that envelope with the remaining hashes instead of dropping the other nine.

    def code_hash(self, *, user_id: str, code: str) -> str:
        return sha256_hex(f"{user_id}|{code.strip().upper().replace('-', '')}")

    def seal_recovery_bundle(self, *, user_id: str, codes: list[str]) -> dict[str, str]:
        return self.seal_recovery_hashes(
            user_id=user_id, hashes=[self.code_hash(user_id=user_id, code=c) for c in codes])

    def seal_recovery_hashes(self, *, user_id: str, hashes: list[str]) -> dict[str, str]:
        payload = json.dumps(sorted(str(h) for h in hashes), separators=(",", ":"))
        return self._env.seal(payload, purpose=KIND_RECOVERY, aad=f"recovery|{user_id}")

    def open_recovery_bundle(self, sealed: dict[str, Any], *, user_id: str) -> list[str]:
        payload = self._env.open(dict(sealed or {}), purpose=KIND_RECOVERY, aad=f"recovery|{user_id}")
        try:
            values = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise SealedSecretInvalid("bundle") from exc
        if not isinstance(values, list):
            raise SealedSecretInvalid("bundle")
        return sorted(str(v) for v in values)

    def preview(self, secret: str) -> str:
        """Four characters, for a list UI. Never more."""
        head = secret[:2] if len(secret) >= 6 else ""
        return f"{head}{'*' * max(0, min(8, len(secret) - 2))}"


def _reject_shape(secret: str) -> None:
    if not secret or len(secret) > 4096:
        raise ValueError("credential length")
    if any(ord(ch) < 9 for ch in secret):
        raise ValueError("credential control characters")
