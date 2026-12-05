"""Delta Sharing profile and share lifecycle management (feature A4).

Manages the grant/revoke lifecycle for data shares to external parties (regulators, auditors).
Locally this uses Delta Sharing OSS; on Databricks it maps to Unity Catalog managed sharing.

A share is scoped to a tenant and a recipient. Revocation is measured: the time between the
revoke request and the last successful read is recorded, because a regulator share revoked at
14:03 that was last read at 14:01 is a 2-minute exposure window, and the compliance team needs
that number.

Crypto-shred: when a tenant exits, their encryption key is destroyed. Shares backed by encrypted
Delta tables become unreadable without data deletion, satisfying GDPR erasure.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import Enum
from typing import Any, Final

from tideline.common.errors import TidelineError
from tideline.common.timeutil import Clock, SystemClock

MAX_SHARES_PER_TENANT: Final[int] = 100


class ShareStatus(Enum):
    """Lifecycle states for a data share."""

    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"
    EXPIRED = "EXPIRED"
    SHREDDED = "SHREDDED"


class ShareError(TidelineError):
    """A sharing operation failed."""

    code = "share_error"


def share_id(tenant_id: str, recipient: str, table: str) -> str:
    """Deterministic share identifier."""
    raw = f"{tenant_id}|{recipient}|{table}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class ShareGrant:
    """A grant of access to a Delta table or view for an external recipient."""

    share_id: str
    tenant_id: str
    recipient: str
    table: str
    granted_at_ms: int
    granted_by: str
    status: ShareStatus = ShareStatus.ACTIVE
    revoked_at_ms: int | None = None
    revoked_by: str | None = None
    last_read_ms: int | None = None
    exposure_window_ms: int | None = None

    def to_row(self) -> dict[str, Any]:
        """Serialise for API and storage."""
        row: dict[str, Any] = {
            "share_id": self.share_id,
            "tenant_id": self.tenant_id,
            "recipient": self.recipient,
            "table": self.table,
            "granted_at_ms": self.granted_at_ms,
            "granted_by": self.granted_by,
            "status": self.status.value,
        }
        if self.revoked_at_ms is not None:
            row["revoked_at_ms"] = self.revoked_at_ms
            row["revoked_by"] = self.revoked_by
        if self.last_read_ms is not None:
            row["last_read_ms"] = self.last_read_ms
        if self.exposure_window_ms is not None:
            row["exposure_window_ms"] = self.exposure_window_ms
        return row


@dataclass(frozen=True, slots=True)
class CryptoShredEvent:
    """Record of a key destruction for a tenant."""

    tenant_id: str
    shredded_at_ms: int
    shredded_by: str
    key_id: str
    affected_shares: int

    def to_row(self) -> dict[str, Any]:
        """Serialise for audit."""
        return {
            "tenant_id": self.tenant_id,
            "shredded_at_ms": self.shredded_at_ms,
            "shredded_by": self.shredded_by,
            "key_id": self.key_id,
            "affected_shares": self.affected_shares,
        }


class ShareManager:
    """In-memory share lifecycle manager.

    Production replaces this with Databricks Unity Catalog managed sharing. The interface and
    the measured-revocation logic stay the same.
    """

    __slots__ = ("_clock", "_grants", "_shred_events")

    def __init__(self, *, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()
        self._grants: dict[str, ShareGrant] = {}
        self._shred_events: list[CryptoShredEvent] = []

    def grant(
        self,
        *,
        tenant_id: str,
        recipient: str,
        table: str,
        granted_by: str,
    ) -> ShareGrant:
        """Create a new share grant."""
        tenant_shares = [
            g for g in self._grants.values()
            if g.tenant_id == tenant_id and g.status is ShareStatus.ACTIVE
        ]
        if len(tenant_shares) >= MAX_SHARES_PER_TENANT:
            raise ShareError(
                "share limit reached",
                tenant_id=tenant_id,
                limit=MAX_SHARES_PER_TENANT,
            )
        sid = share_id(tenant_id, recipient, table)
        existing = self._grants.get(sid)
        if existing is not None and existing.status is ShareStatus.ACTIVE:
            raise ShareError("share already active", share_id=sid)
        g = ShareGrant(
            share_id=sid,
            tenant_id=tenant_id,
            recipient=recipient,
            table=table,
            granted_at_ms=self._clock.now_ms(),
            granted_by=granted_by,
        )
        self._grants[sid] = g
        return g

    def revoke(
        self,
        sid: str,
        *,
        tenant_id: str,
        revoked_by: str,
        last_read_ms: int | None = None,
    ) -> ShareGrant:
        """Revoke a share and measure the exposure window."""
        g = self._grants.get(sid)
        if g is None or g.tenant_id != tenant_id:
            raise ShareError("share not found", share_id=sid, tenant_id=tenant_id)
        if g.status is not ShareStatus.ACTIVE:
            raise ShareError("share not active", share_id=sid, status=g.status.value)
        now = self._clock.now_ms()
        exposure = None
        if last_read_ms is not None:
            exposure = max(0, now - last_read_ms)
        revoked = ShareGrant(
            share_id=g.share_id,
            tenant_id=g.tenant_id,
            recipient=g.recipient,
            table=g.table,
            granted_at_ms=g.granted_at_ms,
            granted_by=g.granted_by,
            status=ShareStatus.REVOKED,
            revoked_at_ms=now,
            revoked_by=revoked_by,
            last_read_ms=last_read_ms,
            exposure_window_ms=exposure,
        )
        self._grants[sid] = revoked
        return revoked

    def crypto_shred(
        self,
        *,
        tenant_id: str,
        shredded_by: str,
        key_id: str,
    ) -> CryptoShredEvent:
        """Destroy a tenant's encryption key, rendering all their shares unreadable."""
        affected = 0
        for sid, g in list(self._grants.items()):
            if g.tenant_id != tenant_id:
                continue
            if g.status is ShareStatus.ACTIVE:
                self._grants[sid] = ShareGrant(
                    share_id=g.share_id,
                    tenant_id=g.tenant_id,
                    recipient=g.recipient,
                    table=g.table,
                    granted_at_ms=g.granted_at_ms,
                    granted_by=g.granted_by,
                    status=ShareStatus.SHREDDED,
                    revoked_at_ms=self._clock.now_ms(),
                    revoked_by=shredded_by,
                )
                affected += 1
            elif g.status is ShareStatus.REVOKED:
                self._grants[sid] = ShareGrant(
                    share_id=g.share_id,
                    tenant_id=g.tenant_id,
                    recipient=g.recipient,
                    table=g.table,
                    granted_at_ms=g.granted_at_ms,
                    granted_by=g.granted_by,
                    status=ShareStatus.SHREDDED,
                    revoked_at_ms=g.revoked_at_ms,
                    revoked_by=g.revoked_by,
                    last_read_ms=g.last_read_ms,
                    exposure_window_ms=g.exposure_window_ms,
                )
                affected += 1
        event = CryptoShredEvent(
            tenant_id=tenant_id,
            shredded_at_ms=self._clock.now_ms(),
            shredded_by=shredded_by,
            key_id=key_id,
            affected_shares=affected,
        )
        self._shred_events.append(event)
        return event

    def get(self, sid: str, *, tenant_id: str) -> ShareGrant | None:
        """Look up a share by id and tenant."""
        g = self._grants.get(sid)
        if g is None or g.tenant_id != tenant_id:
            return None
        return g

    def list_grants(self, tenant_id: str) -> list[ShareGrant]:
        """Return all shares for a tenant, newest first."""
        return sorted(
            (g for g in self._grants.values() if g.tenant_id == tenant_id),
            key=lambda g: g.granted_at_ms,
            reverse=True,
        )

    def active_count(self, tenant_id: str) -> int:
        """Count active shares for a tenant."""
        return sum(
            1
            for g in self._grants.values()
            if g.tenant_id == tenant_id and g.status is ShareStatus.ACTIVE
        )

    def shred_events(self, tenant_id: str) -> list[CryptoShredEvent]:
        """Return all crypto-shred events for a tenant."""
        return [e for e in self._shred_events if e.tenant_id == tenant_id]

    def to_row(self) -> dict[str, Any]:
        """Diagnostic row."""
        return {
            "total_grants": len(self._grants),
            "active": sum(1 for g in self._grants.values() if g.status is ShareStatus.ACTIVE),
            "revoked": sum(1 for g in self._grants.values() if g.status is ShareStatus.REVOKED),
            "shredded": sum(
                1 for g in self._grants.values() if g.status is ShareStatus.SHREDDED
            ),
            "shred_events": len(self._shred_events),
        }
