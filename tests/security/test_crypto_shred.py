"""Crypto-shred security tests (feature S3).

Tests verify that after a tenant's key is destroyed:
1. Previously encrypted data cannot be decrypted.
2. New encryption for that tenant is refused.
3. Other tenants are unaffected.
4. The shred is irreversible.
"""

from __future__ import annotations

import pytest

from tideline.tenancy.crypto import (
    CryptoError,
    TenantKeyStore,
    decrypt,
    encrypt,
)


@pytest.fixture()
def store() -> TenantKeyStore:
    s = TenantKeyStore()
    s.provision("t1")
    s.provision("t2")
    return s


class TestCryptoShred:
    def test_shred_prevents_decrypt(self, store: TenantKeyStore) -> None:
        dek = store.get_dek("t1")
        blob = encrypt(b"secret", dek, "t1")
        store.shred("t1")
        with pytest.raises(CryptoError):
            decrypt(blob, store.get_dek("t1"))

    def test_shred_prevents_new_encrypt(self, store: TenantKeyStore) -> None:
        store.shred("t1")
        with pytest.raises(CryptoError):
            store.get_dek("t1")

    def test_other_tenant_unaffected(self, store: TenantKeyStore) -> None:
        store.shred("t1")
        dek2 = store.get_dek("t2")
        blob = encrypt(b"safe", dek2, "t2")
        assert decrypt(blob, dek2) == b"safe"

    def test_shred_irreversible(self, store: TenantKeyStore) -> None:
        store.shred("t1")
        with pytest.raises(CryptoError):
            store.provision("t1")

    def test_double_shred_safe(self, store: TenantKeyStore) -> None:
        store.shred("t1")
        assert store.shred("t1") is False
