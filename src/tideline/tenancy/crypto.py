"""Per-tenant envelope encryption and crypto-shred (feature S3).

Each tenant gets a data encryption key (DEK) wrapped by a master key (KEK). The KEK lives in
Key Vault (Azure) or OpenBao (local). On tenant exit, destroying the DEK renders all encrypted
data unreadable without touching the ciphertext — crypto-shred.

Envelope encryption:
1. Generate a random 256-bit DEK per tenant.
2. Encrypt data with the DEK (AES-256-GCM).
3. Wrap the DEK with the KEK.
4. Store wrapped DEK + nonce + ciphertext.
5. On read: unwrap DEK, decrypt data.
6. On tenant exit: delete the DEK entry. Data is now unreadable.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
from dataclasses import dataclass
from typing import Any, Final

from tideline.common.errors import TidelineError

DEK_SIZE_BYTES: Final[int] = 32
NONCE_SIZE_BYTES: Final[int] = 12
TAG_SIZE_BYTES: Final[int] = 16


class CryptoError(TidelineError):
    """An encryption or decryption operation failed."""

    code = "crypto_error"


@dataclass(frozen=True, slots=True)
class EncryptedBlob:
    """A piece of data encrypted with a tenant's DEK."""

    tenant_id: str
    key_id: str
    nonce: bytes
    ciphertext: bytes
    tag: bytes

    def to_row(self) -> dict[str, Any]:
        """Serialise for storage."""
        return {
            "tenant_id": self.tenant_id,
            "key_id": self.key_id,
            "nonce": base64.b64encode(self.nonce).decode(),
            "ciphertext": base64.b64encode(self.ciphertext).decode(),
            "tag": base64.b64encode(self.tag).decode(),
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> EncryptedBlob:
        """Deserialise from storage."""
        return cls(
            tenant_id=row["tenant_id"],
            key_id=row["key_id"],
            nonce=base64.b64decode(row["nonce"]),
            ciphertext=base64.b64decode(row["ciphertext"]),
            tag=base64.b64decode(row["tag"]),
        )


def generate_dek() -> bytes:
    """Generate a random 256-bit data encryption key."""
    return secrets.token_bytes(DEK_SIZE_BYTES)


def key_id_for(dek: bytes) -> str:
    """Deterministic key identifier from DEK bytes."""
    return hashlib.sha256(dek).hexdigest()[:16]


class TenantKeyStore:
    """In-memory per-tenant key store. Production uses Key Vault or OpenBao.

    Keys are stored unwrapped in memory for the local/test path. The production path wraps
    them with a KEK before storage and unwraps on use.
    """

    __slots__ = ("_keys", "_shredded")

    def __init__(self) -> None:
        self._keys: dict[str, bytes] = {}
        self._shredded: set[str] = set()

    def provision(self, tenant_id: str) -> str:
        """Create a DEK for a tenant. Returns the key_id."""
        if tenant_id in self._shredded:
            raise CryptoError("tenant has been shredded", tenant_id=tenant_id)
        if tenant_id in self._keys:
            return key_id_for(self._keys[tenant_id])
        dek = generate_dek()
        self._keys[tenant_id] = dek
        return key_id_for(dek)

    def get_dek(self, tenant_id: str) -> bytes:
        """Return the DEK for a tenant."""
        if tenant_id in self._shredded:
            raise CryptoError("tenant key has been destroyed", tenant_id=tenant_id)
        dek = self._keys.get(tenant_id)
        if dek is None:
            raise CryptoError("no key for tenant", tenant_id=tenant_id)
        return dek

    def shred(self, tenant_id: str) -> bool:
        """Destroy a tenant's DEK. Returns True if a key was destroyed."""
        had_key = tenant_id in self._keys
        self._keys.pop(tenant_id, None)
        self._shredded.add(tenant_id)
        return had_key

    def is_shredded(self, tenant_id: str) -> bool:
        """Check if a tenant has been crypto-shredded."""
        return tenant_id in self._shredded

    def has_key(self, tenant_id: str) -> bool:
        """Check if a tenant has an active key."""
        return tenant_id in self._keys and tenant_id not in self._shredded

    @property
    def active_count(self) -> int:
        """Number of active tenant keys."""
        return len(self._keys)

    @property
    def shredded_count(self) -> int:
        """Number of shredded tenants."""
        return len(self._shredded)

    def to_row(self) -> dict[str, Any]:
        """Diagnostic row."""
        return {
            "active_keys": self.active_count,
            "shredded_tenants": self.shredded_count,
        }


def encrypt(plaintext: bytes, dek: bytes, tenant_id: str) -> EncryptedBlob:
    """Encrypt plaintext with AES-256-GCM using the tenant's DEK."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(dek) != DEK_SIZE_BYTES:
        raise CryptoError("invalid DEK size", expected=DEK_SIZE_BYTES, got=len(dek))
    nonce = os.urandom(NONCE_SIZE_BYTES)
    aead = AESGCM(dek)
    ct_and_tag = aead.encrypt(nonce, plaintext, tenant_id.encode())
    ciphertext = ct_and_tag[:-TAG_SIZE_BYTES]
    tag = ct_and_tag[-TAG_SIZE_BYTES:]
    return EncryptedBlob(
        tenant_id=tenant_id,
        key_id=key_id_for(dek),
        nonce=nonce,
        ciphertext=ciphertext,
        tag=tag,
    )


def decrypt(blob: EncryptedBlob, dek: bytes) -> bytes:
    """Decrypt an encrypted blob with the tenant's DEK."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if len(dek) != DEK_SIZE_BYTES:
        raise CryptoError("invalid DEK size", expected=DEK_SIZE_BYTES, got=len(dek))
    aead = AESGCM(dek)
    try:
        return aead.decrypt(blob.nonce, blob.ciphertext + blob.tag, blob.tenant_id.encode())
    except Exception as exc:
        raise CryptoError("decryption failed", detail=str(exc)) from exc
