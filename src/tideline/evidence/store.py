"""Where a built pack is kept until somebody downloads it (feature M9).

Deliberately small, and deliberately honest about what it is. A pack is identified by its
manifest digest, so storage has one job: hand back the same bytes somebody was told the digest
of. The in-process store does that for one replica and loses everything on restart; the
object-storage backend behind the same protocol arrives with the cloud deployment, and the
limitation is written down rather than implied away.

The tenant is part of every lookup, in the lookup itself rather than as a filter afterwards. A
pack whose id is known but whose tenant does not match is reported absent, exactly as a case is:
confirming that a pack exists on another tenant is itself a disclosure.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol

from tideline.common.errors import TidelineError
from tideline.evidence.pack import EvidencePack, PackError


class PackNotFound(TidelineError):
    """No such pack on this tenant."""

    code = "pack_not_found"


class PackStore(Protocol):
    """Keeps built packs so they can be downloaded, listed and checked."""

    def put(self, pack: EvidencePack) -> None:
        """Store a pack, replacing any earlier build of the same evidence."""
        ...

    def get(self, pack_id: str, *, tenant_id: str) -> EvidencePack | None:
        """Return a pack, or None when this tenant has no such pack."""
        ...

    def list(self, tenant_id: str) -> Sequence[EvidencePack]:
        """Return this tenant's packs, newest first."""
        ...


class InMemoryPackStore:
    """A pack store in process memory. Used by the tests, the demo and a single replica."""

    __slots__ = ("_packs",)

    def __init__(self) -> None:
        """Start empty."""
        self._packs: dict[tuple[str, str], EvidencePack] = {}

    def put(self, pack: EvidencePack) -> None:
        """Store a pack under its tenant and id.

        An id is addressed by content, so a second put of one id should be the same pack again.
        If it is not, the earlier digest is a promise somebody is holding, and it is kept.

        Raises:
            PackError: if a different manifest is already stored under this id.
        """
        key = (pack.manifest.tenant_id, pack.pack_id)
        held = self._packs.get(key)
        if held is not None and held.digest != pack.digest:
            raise PackError(
                "a different pack is already stored under this id", pack_id=pack.pack_id
            )
        self._packs[key] = pack

    def get(self, pack_id: str, *, tenant_id: str) -> EvidencePack | None:
        """Return a pack, or None."""
        return self._packs.get((tenant_id, pack_id))

    def list(self, tenant_id: str) -> Sequence[EvidencePack]:
        """Return this tenant's packs, newest first."""
        found = [pack for (owner, _), pack in self._packs.items() if owner == tenant_id]
        return sorted(found, key=lambda item: (-item.manifest.generated_at_ms, item.pack_id))

    def to_row(self) -> dict[str, Any]:
        """Return what ``/readyz`` says about pack storage, including its honest limitation."""
        return {
            "backend": type(self).__name__,
            "packs_held": len(self._packs),
            "durable": False,
            "note": "packs are held in process memory and are lost on restart",
        }


def require(store: PackStore, pack_id: str, *, tenant_id: str) -> EvidencePack:
    """Return a pack or refuse.

    Raises:
        PackNotFound: for a pack that does not exist *and* for one on another tenant.
    """
    found = store.get(pack_id, tenant_id=tenant_id)
    if found is None:
        raise PackNotFound("no such evidence pack", pack_id=pack_id)
    return found
