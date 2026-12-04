"""Module 16: the signature that makes a pack worth anything (feature M9).

Everything else in a pack is a claim. The signature is the only part that lets somebody who was
not there, and who has no reason to trust the customer handing them the file, decide whether to
believe it. So the tests here are the ones a recipient's own security review would run.

The three failures a verifier must be able to tell apart:

* **the signature does not verify** - this did not come from the key it claims;
* **the digest is not the one that was signed** - the signature is genuine and the files are not
  the files it was made over, which is a quite different conversation;
* **the key id does not match the public key beside it** - somebody substituted the key and
  hoped nobody would derive the id from it.

And one property that is easy to get wrong and impossible to notice: the signed material is the
profile and the lowercase hex digest joined by a newline, so a verifier in another language
reconstructs exactly the bytes we signed rather than guessing an encoding.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tideline.common.config import Settings
from tideline.common.errors import ConfigError
from tideline.common.hashing import sha256_hex
from tideline.evidence.sign import (
    ALGORITHM,
    SIGNING_PROFILE,
    EvidenceSigner,
    Signature,
    SigningError,
    generate_key,
    key_id_for,
    load_public_key,
    public_key_pem,
    read_key,
    signer_from_settings,
    verify,
    write_key,
)

pytestmark = [pytest.mark.unit, pytest.mark.security]

DIGEST = sha256_hex(b"a manifest")
OTHER_DIGEST = sha256_hex(b"another manifest")


@pytest.fixture
def signer() -> EvidenceSigner:
    """A signer over a key generated for this test."""
    return EvidenceSigner(generate_key())


class TestTheKey:
    """What a key id is, and why it is derived rather than assigned."""

    def test_a_key_id_is_derived_from_the_public_key(self, signer: EvidenceSigner) -> None:
        assert signer.key_id.startswith("ed25519:")
        assert signer.key_id == key_id_for(signer.public_key)

    def test_two_keys_have_two_ids(self) -> None:
        first = EvidenceSigner(generate_key())
        second = EvidenceSigner(generate_key())
        assert first.key_id != second.key_id

    def test_the_same_key_always_has_the_same_id(self, tmp_path: Path) -> None:
        # So a verifier holding only the public key can work out which id it is.
        key = generate_key()
        write_key(key, tmp_path / "k.pem")
        again = read_key(tmp_path / "k.pem")
        assert key_id_for(key.public_key()) == key_id_for(again.public_key())

    def test_the_public_key_round_trips_through_pem(self, signer: EvidenceSigner) -> None:
        pem = public_key_pem(signer.public_key)
        assert "BEGIN PUBLIC KEY" in pem
        assert key_id_for(load_public_key(pem)) == signer.key_id

    def test_a_private_key_is_never_what_the_signer_reports(self, signer: EvidenceSigner) -> None:
        row = signer.to_row()
        assert "PRIVATE" not in str(row)
        assert set(row) == {"key_id", "algorithm", "profile", "public_key_pem"}

    def test_nonsense_pem_is_refused(self) -> None:
        with pytest.raises(SigningError, match="not a readable public key"):
            load_public_key("-----BEGIN PUBLIC KEY-----\nnope\n-----END PUBLIC KEY-----\n")

    def test_a_key_of_the_wrong_kind_is_refused(self, tmp_path: Path) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        path = tmp_path / "rsa.pem"
        path.write_bytes(
            rsa_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        with pytest.raises(SigningError, match="must be Ed25519"):
            read_key(path)

    def test_an_unreadable_key_file_says_which_file(self, tmp_path: Path) -> None:
        path = tmp_path / "broken.pem"
        path.write_bytes(b"not a key")
        with pytest.raises(SigningError, match="could not be read"):
            read_key(path)


class TestSigning:
    """What is signed, and what a signature carries."""

    def test_a_signature_verifies_against_the_digest_it_covers(
        self, signer: EvidenceSigner
    ) -> None:
        assert verify(signer.sign(DIGEST), digest_hex=DIGEST) is True

    def test_a_signature_carries_everything_a_verifier_needs(self, signer: EvidenceSigner) -> None:
        signature = signer.sign(DIGEST)
        assert signature.algorithm == ALGORITHM
        assert signature.profile == SIGNING_PROFILE
        assert signature.signed_digest == DIGEST
        assert "BEGIN PUBLIC KEY" in signature.public_key_pem

    def test_signing_is_deterministic_for_ed25519(self, signer: EvidenceSigner) -> None:
        # Ed25519 is deterministic by construction, which is why two packs of the same evidence
        # are byte-identical rather than merely equivalent.
        assert signer.sign(DIGEST).signature_hex == signer.sign(DIGEST).signature_hex

    def test_a_different_digest_is_a_different_signature(self, signer: EvidenceSigner) -> None:
        assert signer.sign(DIGEST).signature_hex != signer.sign(OTHER_DIGEST).signature_hex

    def test_the_digest_is_normalised_to_lowercase(self, signer: EvidenceSigner) -> None:
        signature = signer.sign(DIGEST.upper())
        assert signature.signed_digest == DIGEST
        assert verify(signature, digest_hex=DIGEST) is True

    def test_something_that_is_not_a_digest_is_refused(self, signer: EvidenceSigner) -> None:
        with pytest.raises(SigningError, match="sha256 hex"):
            signer.sign("not-a-digest")

    def test_a_truncated_digest_is_refused(self, signer: EvidenceSigner) -> None:
        with pytest.raises(SigningError, match="sha256 hex"):
            signer.sign(DIGEST[:63])

    def test_the_row_form_is_what_goes_in_the_pack(self, signer: EvidenceSigner) -> None:
        row = signer.sign(DIGEST).to_row()
        assert set(row) == {
            "key_id",
            "algorithm",
            "profile",
            "signed_digest",
            "signature",
            "public_key_pem",
        }
        assert Signature.from_row(row) == signer.sign(DIGEST)

    def test_an_incomplete_signature_document_is_refused(self) -> None:
        with pytest.raises(SigningError, match="incomplete"):
            Signature.from_row({"key_id": "ed25519:a", "algorithm": ALGORITHM})


class TestTheThreeWaysVerificationFails:
    """Each reported differently, because each means something different."""

    def test_a_tampered_signature_does_not_verify(self, signer: EvidenceSigner) -> None:
        signature = signer.sign(DIGEST)
        tail = "00" if signature.signature_hex[-2:] != "00" else "01"
        flipped = signature.signature_hex[:-2] + tail
        broken = Signature(
            key_id=signature.key_id,
            algorithm=signature.algorithm,
            profile=signature.profile,
            signed_digest=signature.signed_digest,
            signature_hex=flipped,
            public_key_pem=signature.public_key_pem,
        )
        with pytest.raises(SigningError, match="does not verify"):
            verify(broken, digest_hex=DIGEST)

    def test_a_genuine_signature_over_other_files_is_reported_as_such(
        self, signer: EvidenceSigner
    ) -> None:
        # The signature is ours; the files are not the ones it was made over. Saying only "does
        # not verify" here would send a verifier looking for the wrong problem.
        with pytest.raises(SigningError, match="different manifest"):
            verify(signer.sign(DIGEST), digest_hex=OTHER_DIGEST)

    def test_a_substituted_public_key_is_caught_by_its_own_id(self, signer: EvidenceSigner) -> None:
        signature = signer.sign(DIGEST)
        intruder = EvidenceSigner(generate_key())
        swapped = Signature(
            key_id=signature.key_id,  # still claims to be ours
            algorithm=signature.algorithm,
            profile=signature.profile,
            signed_digest=signature.signed_digest,
            signature_hex=intruder.sign(DIGEST).signature_hex,
            public_key_pem=public_key_pem(intruder.public_key),
        )
        with pytest.raises(SigningError, match="key id does not match"):
            verify(swapped, digest_hex=DIGEST)

    def test_another_key_entirely_does_not_verify(self, signer: EvidenceSigner) -> None:
        intruder = EvidenceSigner(generate_key())
        forged = Signature(
            key_id=intruder.key_id,
            algorithm=ALGORITHM,
            profile=SIGNING_PROFILE,
            signed_digest=DIGEST,
            signature_hex=signer.sign(DIGEST).signature_hex,
            public_key_pem=public_key_pem(intruder.public_key),
        )
        with pytest.raises(SigningError, match="does not verify"):
            verify(forged, digest_hex=DIGEST)

    def test_an_unknown_scheme_is_refused_rather_than_ignored(self, signer: EvidenceSigner) -> None:
        signature = signer.sign(DIGEST)
        downgraded = Signature(
            key_id=signature.key_id,
            algorithm="md5-with-good-intentions",
            profile=signature.profile,
            signed_digest=signature.signed_digest,
            signature_hex=signature.signature_hex,
            public_key_pem=signature.public_key_pem,
        )
        with pytest.raises(SigningError, match="scheme TIDELINE does not verify"):
            verify(downgraded, digest_hex=DIGEST)


class TestTheKeyThisDeploymentUses:
    """Where the key comes from, and when it is refused."""

    def test_a_local_environment_creates_a_key_on_first_use(self, tmp_path: Path) -> None:
        settings = Settings(env="local", evidence_signing_key_path=tmp_path / "keys" / "ed.pem")
        signer = signer_from_settings(settings)
        assert (tmp_path / "keys" / "ed.pem").exists()
        assert signer.key_id.startswith("ed25519:")

    def test_the_second_call_reuses_the_key_it_created(self, tmp_path: Path) -> None:
        settings = Settings(env="local", evidence_signing_key_path=tmp_path / "ed.pem")
        assert signer_from_settings(settings).key_id == signer_from_settings(settings).key_id

    def test_a_production_like_environment_refuses_to_mint_one(self, tmp_path: Path) -> None:
        # A pack signed by a key that appeared at runtime and was recorded nowhere proves
        # nothing, and the first anybody would know is a verifier reporting an unknown key id.
        settings = Settings(env="azure", evidence_signing_key_path=tmp_path / "absent.pem")
        with pytest.raises(ConfigError, match="no evidence signing key"):
            signer_from_settings(settings)
        assert not (tmp_path / "absent.pem").exists()

    def test_a_production_like_environment_uses_a_key_that_is_there(self, tmp_path: Path) -> None:
        path = tmp_path / "provisioned.pem"
        write_key(generate_key(), path)
        settings = Settings(env="azure", evidence_signing_key_path=path)
        assert signer_from_settings(settings).key_id.startswith("ed25519:")

    def test_creation_can_be_refused_explicitly_even_locally(self, tmp_path: Path) -> None:
        settings = Settings(env="local", evidence_signing_key_path=tmp_path / "absent.pem")
        with pytest.raises(ConfigError, match="no evidence signing key"):
            signer_from_settings(settings, allow_create=False)
