"""Per-tenant encryption tests (feature S3).

Tests verify:
1. DEK generation produces 256-bit keys.
2. Encrypt/decrypt round-trip succeeds.
3. Wrong DEK fails decryption.
4. Tenant isolation: one tenant's DEK cannot decrypt another's data.
5. EncryptedBlob serialises and deserialises.
6. Key store provisions, retrieves, and shreds keys.
7. Shredded tenant cannot encrypt or decrypt.
"""

from __future__ import annotations

import pytest

from tideline.tenancy.crypto import (
    DEK_SIZE_BYTES,
    CryptoError,
    EncryptedBlob,
    TenantKeyStore,
    decrypt,
    encrypt,
    generate_dek,
    key_id_for,
)


class TestDekGeneration:
    def test_size(self) -> None:
        dek = generate_dek()
        assert len(dek) == DEK_SIZE_BYTES

    def test_unique(self) -> None:
        a = generate_dek()
        b = generate_dek()
        assert a != b

    def test_key_id_deterministic(self) -> None:
        dek = generate_dek()
        assert key_id_for(dek) == key_id_for(dek)

    def test_key_id_different(self) -> None:
        assert key_id_for(generate_dek()) != key_id_for(generate_dek())


class TestEncryptDecrypt:
    def test_round_trip(self) -> None:
        dek = generate_dek()
        plaintext = b"sanctions list payload"
        blob = encrypt(plaintext, dek, "tenant-a")
        result = decrypt(blob, dek)
        assert result == plaintext

    def test_wrong_dek_fails(self) -> None:
        dek1 = generate_dek()
        dek2 = generate_dek()
        blob = encrypt(b"secret", dek1, "tenant-a")
        with pytest.raises(CryptoError):
            decrypt(blob, dek2)

    def test_tenant_isolation(self) -> None:
        dek = generate_dek()
        blob = encrypt(b"data", dek, "tenant-a")
        tampered = EncryptedBlob(
            tenant_id="tenant-b",
            key_id=blob.key_id,
            nonce=blob.nonce,
            ciphertext=blob.ciphertext,
            tag=blob.tag,
        )
        with pytest.raises(CryptoError):
            decrypt(tampered, dek)

    def test_empty_plaintext(self) -> None:
        dek = generate_dek()
        blob = encrypt(b"", dek, "tenant-a")
        assert decrypt(blob, dek) == b""

    def test_large_plaintext(self) -> None:
        dek = generate_dek()
        plaintext = b"x" * 1_000_000
        blob = encrypt(plaintext, dek, "tenant-a")
        assert decrypt(blob, dek) == plaintext

    def test_invalid_dek_size(self) -> None:
        with pytest.raises(CryptoError):
            encrypt(b"data", b"short", "tenant-a")


class TestEncryptedBlob:
    def test_serialise_round_trip(self) -> None:
        dek = generate_dek()
        blob = encrypt(b"payload", dek, "tenant-a")
        row = blob.to_row()
        restored = EncryptedBlob.from_row(row)
        assert decrypt(restored, dek) == b"payload"

    def test_row_keys(self) -> None:
        dek = generate_dek()
        blob = encrypt(b"x", dek, "t1")
        row = blob.to_row()
        assert set(row.keys()) == {"tenant_id", "key_id", "nonce", "ciphertext", "tag"}


class TestTenantKeyStore:
    def test_provision(self) -> None:
        store = TenantKeyStore()
        kid = store.provision("t1")
        assert len(kid) == 16

    def test_provision_idempotent(self) -> None:
        store = TenantKeyStore()
        k1 = store.provision("t1")
        k2 = store.provision("t1")
        assert k1 == k2

    def test_get_dek(self) -> None:
        store = TenantKeyStore()
        store.provision("t1")
        dek = store.get_dek("t1")
        assert len(dek) == DEK_SIZE_BYTES

    def test_get_missing(self) -> None:
        store = TenantKeyStore()
        with pytest.raises(CryptoError):
            store.get_dek("missing")

    def test_shred(self) -> None:
        store = TenantKeyStore()
        store.provision("t1")
        assert store.shred("t1") is True
        assert store.is_shredded("t1") is True

    def test_shred_blocks_get(self) -> None:
        store = TenantKeyStore()
        store.provision("t1")
        store.shred("t1")
        with pytest.raises(CryptoError):
            store.get_dek("t1")

    def test_shred_blocks_provision(self) -> None:
        store = TenantKeyStore()
        store.provision("t1")
        store.shred("t1")
        with pytest.raises(CryptoError):
            store.provision("t1")

    def test_has_key(self) -> None:
        store = TenantKeyStore()
        assert store.has_key("t1") is False
        store.provision("t1")
        assert store.has_key("t1") is True
        store.shred("t1")
        assert store.has_key("t1") is False

    def test_counts(self) -> None:
        store = TenantKeyStore()
        store.provision("t1")
        store.provision("t2")
        store.shred("t1")
        assert store.active_count == 1
        assert store.shredded_count == 1

    def test_to_row(self) -> None:
        store = TenantKeyStore()
        store.provision("t1")
        row = store.to_row()
        assert row["active_keys"] == 1
        assert row["shredded_tenants"] == 0
