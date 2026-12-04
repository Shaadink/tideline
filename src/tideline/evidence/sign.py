"""Signing an evidence pack, and the keys that do it (feature M9).

An evidence pack is a claim about what TIDELINE knew, made to somebody who was not there: a
regulator, a court, an insurer's counsel. The signature is the only part of the pack that makes
the rest of it worth anything, so this module is deliberately small and deliberately strict.

**Ed25519, detached, over the manifest digest.** The manifest already covers every file's
sha256, so signing the manifest signs the pack; a detached signature means the signed bytes are
never rewritten to insert the signature into themselves, which is the usual way a "signed"
document turns out not to verify.

**A key is configuration, never code, and is never generated behind anybody's back.** The path
comes from settings. In a production-like environment a missing key is a refusal, not an
invitation to mint one: a pack signed by a key that appeared at runtime and was never recorded
anywhere proves nothing, and the first anybody would know is when a verifier reported an unknown
key id. Locally - which is where the tests and the demo run - a key is created on first use and
the fact that it was created is logged.

**The private key never leaves this module.** What a pack carries is the signature, the key id
and the public key in PEM, so a verifier needs nothing from us but the file in their hands.
"""

from __future__ import annotations

import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import structlog
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from tideline.common.config import Settings, get_settings
from tideline.common.errors import ConfigError, TidelineError
from tideline.common.hashing import sha256_hex

#: The signature scheme. Written into every pack, so a verifier never has to guess, and so a
#: future scheme change is visible in the artefact rather than inferred from its length.
ALGORITHM: Final[str] = "ed25519"

#: How the signed material is built, named in the pack for the same reason.
SIGNING_PROFILE: Final[str] = "tideline-evidence/1"

#: Length of a key id: the first 32 hex characters of the public key's digest.
KEY_ID_LENGTH: Final[int] = 32

LOG = structlog.get_logger(__name__)


class SigningError(TidelineError):
    """A pack could not be signed, or a signature could not be checked."""

    code = "signing_error"


def key_id_for(public_key: Ed25519PublicKey) -> str:
    """Return the key id: a digest of the public key's raw bytes.

    Derived rather than assigned, so two deployments cannot pick the same name for different keys
    and a verifier holding a public key can work out which id it is without being told.
    """
    raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    return f"ed25519:{sha256_hex(raw)[:KEY_ID_LENGTH]}"


def public_key_pem(public_key: Ed25519PublicKey) -> str:
    """Return the public key in PEM, which is what goes in the pack."""
    return public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")


def load_public_key(pem: str) -> Ed25519PublicKey:
    """Read a public key from PEM.

    Raises:
        SigningError: if the PEM is not an Ed25519 public key.
    """
    try:
        loaded = serialization.load_pem_public_key(pem.encode("ascii"))
    except Exception as exc:
        raise SigningError("this is not a readable public key", detail=str(exc)) from exc
    if not isinstance(loaded, Ed25519PublicKey):
        raise SigningError("evidence packs are verified with Ed25519 keys only")
    return loaded


@dataclass(frozen=True, slots=True)
class Signature:
    """A detached signature over a manifest digest."""

    key_id: str
    algorithm: str
    profile: str
    #: The hex digest that was signed. Carried so a verifier can see what was covered without
    #: having to recompute it first, and then check that it matches what they did compute.
    signed_digest: str
    signature_hex: str
    public_key_pem: str

    def to_row(self) -> dict[str, Any]:
        """Return the row form written into the pack as ``signature.json``."""
        return {
            "key_id": self.key_id,
            "algorithm": self.algorithm,
            "profile": self.profile,
            "signed_digest": self.signed_digest,
            "signature": self.signature_hex,
            "public_key_pem": self.public_key_pem,
        }

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> Signature:
        """Rebuild a signature from the row form.

        Raises:
            SigningError: if a field a verifier needs is absent.
        """
        missing = [
            name
            for name in ("key_id", "algorithm", "signed_digest", "signature", "public_key_pem")
            if not str(row.get(name) or "").strip()
        ]
        if missing:
            raise SigningError("this signature is incomplete", missing=missing)
        return cls(
            key_id=str(row["key_id"]),
            algorithm=str(row["algorithm"]),
            profile=str(row.get("profile") or SIGNING_PROFILE),
            signed_digest=str(row["signed_digest"]),
            signature_hex=str(row["signature"]),
            public_key_pem=str(row["public_key_pem"]),
        )


class EvidenceSigner:
    """Signs manifest digests with one Ed25519 key."""

    __slots__ = ("_private",)

    def __init__(self, private_key: Ed25519PrivateKey) -> None:
        """Build a signer over a key already in memory."""
        self._private = private_key

    @property
    def public_key(self) -> Ed25519PublicKey:
        """The public half, which is what goes in the pack."""
        return self._private.public_key()

    @property
    def key_id(self) -> str:
        """This key's derived id."""
        return key_id_for(self.public_key)

    def sign(self, digest_hex: str) -> Signature:
        """Sign a manifest digest.

        The digest is signed as its lowercase hex text rather than as raw bytes, so that what a
        verifier reconstructs is exactly what they can read in the manifest - no step where a
        verifier has to guess an encoding, which is where cross-language verification usually
        fails.

        Raises:
            SigningError: if the digest is not a sha256 hex string.
        """
        material = _signed_material(digest_hex)
        return Signature(
            key_id=self.key_id,
            algorithm=ALGORITHM,
            profile=SIGNING_PROFILE,
            signed_digest=digest_hex.lower(),
            signature_hex=self._private.sign(material).hex(),
            public_key_pem=public_key_pem(self.public_key),
        )

    def to_row(self) -> dict[str, Any]:
        """Return what an operator may be told about the signer. No private material."""
        return {
            "key_id": self.key_id,
            "algorithm": ALGORITHM,
            "profile": SIGNING_PROFILE,
            "public_key_pem": public_key_pem(self.public_key),
        }


def _signed_material(digest_hex: str) -> bytes:
    """Return the exact bytes a signature covers.

    Raises:
        SigningError: if the digest is not 64 hex characters.
    """
    cleaned = digest_hex.strip().lower()
    if len(cleaned) != 64 or any(char not in "0123456789abcdef" for char in cleaned):
        raise SigningError("a manifest digest must be a sha256 hex string", digest=digest_hex[:80])
    return f"{SIGNING_PROFILE}\n{cleaned}".encode("ascii")


def verify(signature: Signature, *, digest_hex: str) -> bool:
    """Check a signature against a digest the verifier computed themselves.

    Raises:
        SigningError: if the algorithm is not one we sign with, if the signature does not verify,
            or if the digest the verifier computed is not the one that was signed. The last case
            is reported separately because it means something quite different: the signature is
            genuine and the files are not the files it was made over.
    """
    if signature.algorithm != ALGORITHM:
        raise SigningError(
            "this signature uses a scheme TIDELINE does not verify",
            algorithm=signature.algorithm,
            expected=ALGORITHM,
        )
    computed = digest_hex.strip().lower()
    if computed != signature.signed_digest:
        raise SigningError(
            "the signature is over a different manifest than the one in this pack",
            signed=signature.signed_digest,
            computed=computed,
        )
    public = load_public_key(signature.public_key_pem)
    if key_id_for(public) != signature.key_id:
        raise SigningError(
            "the key id does not match the public key beside it",
            claimed=signature.key_id,
            derived=key_id_for(public),
        )
    try:
        public.verify(bytes.fromhex(signature.signature_hex), _signed_material(computed))
    except (InvalidSignature, ValueError) as exc:
        raise SigningError("this signature does not verify", key_id=signature.key_id) from exc
    return True


def generate_key() -> Ed25519PrivateKey:
    """Return a new Ed25519 private key."""
    return Ed25519PrivateKey.generate()


def write_key(key: Ed25519PrivateKey, path: Path) -> None:
    """Write a private key to *path* in PEM, readable only by its owner.

    Unencrypted on disk, because the alternative - a passphrase in the environment beside it - is
    not a real improvement and the real answer is Key Vault, which arrives with M11. What is done
    here is to narrow the file's permissions and to say plainly, in LIMITATIONS, that the local
    key is protected by the filesystem and nothing else.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    path.write_bytes(pem)
    try:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:  # pragma: no cover - Windows ignores POSIX modes
        LOG.info("evidence_key_permissions_not_applied", path=str(path))


def read_key(path: Path) -> Ed25519PrivateKey:
    """Read a private key from *path*.

    Raises:
        SigningError: if the file is not a readable Ed25519 private key.
    """
    try:
        loaded = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except Exception as exc:
        raise SigningError(
            "the evidence signing key could not be read", path=str(path), detail=str(exc)
        ) from exc
    if not isinstance(loaded, Ed25519PrivateKey):
        raise SigningError("the evidence signing key must be Ed25519", path=str(path))
    return loaded


def signer_from_settings(
    settings: Settings | None = None, *, allow_create: bool | None = None
) -> EvidenceSigner:
    """Build the signer this deployment signs with.

    Args:
        settings: configuration to read the key path from.
        allow_create: create the key if it is absent. Defaults to true only outside
            production-like environments.

    Raises:
        ConfigError: if there is no key and this environment will not mint one. A pack signed by
            a key nobody recorded proves nothing, and discovering that at verification time is
            far worse than failing here.
    """
    active = get_settings() if settings is None else settings
    path = Path(active.evidence_signing_key_path)
    may_create = (not active.is_production_like) if allow_create is None else allow_create
    if path.exists():
        return EvidenceSigner(read_key(path))
    if not may_create:
        raise ConfigError(
            "no evidence signing key is configured",
            path=str(path),
            env=active.env,
            hint="provision the key and mount it, or set the path to one that exists",
        )
    key = generate_key()
    write_key(key, path)
    signer = EvidenceSigner(key)
    LOG.warning(
        "evidence_signing_key_created",
        path=str(path),
        key_id=signer.key_id,
        env=active.env,
        note="a key created at runtime is a development key; record its id",
    )
    return signer
