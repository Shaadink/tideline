"""Materialised regulator data share (feature T3).

Approved columns from tenant data are shared with a regulator tenant via a materialised view.
Vessel identifiers are pseudonymised with a salted hash to prevent re-identification.
The share refreshes on a schedule and can be revoked instantly.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

from tideline.common.errors import TidelineError

MAX_COLUMNS: Final[int] = 50
REFRESH_INTERVAL_S: Final[int] = 3600


class ShareError(TidelineError):
    """A regulator share operation failed."""

    code = "share_error"


class ShareState(StrEnum):
    """Lifecycle state of a regulator share."""

    PENDING = "PENDING"
    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"
    EXPIRED = "EXPIRED"


@dataclass(frozen=True, slots=True)
class ColumnApproval:
    """One approved column in a regulator share."""

    column: str
    approved_by: str
    approved_at_ms: int


@dataclass(slots=True)
class RegulatorShare:
    """A materialised view shared with a regulator tenant."""

    share_id: str
    source_tenant_id: str
    regulator_tenant_id: str
    approved_columns: tuple[ColumnApproval, ...]
    salt: str
    state: ShareState = ShareState.PENDING
    created_at_ms: int = field(default_factory=lambda: int(time.time() * 1000))
    last_refresh_ms: int = 0
    expires_at_ms: int = 0

    def activate(self) -> None:
        """Transition from PENDING to ACTIVE."""
        if self.state == ShareState.REVOKED:
            raise ShareError("cannot activate a revoked share", share_id=self.share_id)
        self.state = ShareState.ACTIVE
        self.last_refresh_ms = int(time.time() * 1000)

    def revoke(self) -> None:
        """Revoke this share immediately."""
        self.state = ShareState.REVOKED

    def is_stale(self) -> bool:
        """True if the share has not been refreshed within the interval."""
        if self.state != ShareState.ACTIVE:
            return False
        now_ms = int(time.time() * 1000)
        return (now_ms - self.last_refresh_ms) > REFRESH_INTERVAL_S * 1000

    def refresh(self) -> None:
        """Mark the share as freshly materialised."""
        if self.state != ShareState.ACTIVE:
            raise ShareError("can only refresh an active share", share_id=self.share_id)
        self.last_refresh_ms = int(time.time() * 1000)

    @property
    def column_names(self) -> tuple[str, ...]:
        """The approved column names."""
        return tuple(c.column for c in self.approved_columns)

    def to_row(self) -> dict[str, Any]:
        """Serialise for storage."""
        return {
            "share_id": self.share_id,
            "source_tenant_id": self.source_tenant_id,
            "regulator_tenant_id": self.regulator_tenant_id,
            "columns": list(self.column_names),
            "state": self.state.value,
            "created_at_ms": self.created_at_ms,
            "last_refresh_ms": self.last_refresh_ms,
        }


def pseudonymise(value: str, salt: str) -> str:
    """Salted SHA-256 pseudonym for a vessel identifier."""
    return hashlib.sha256(f"{salt}:{value}".encode()).hexdigest()[:16]


class RegulatorShareManager:
    """Manages materialised regulator shares."""

    __slots__ = ("_shares",)

    def __init__(self) -> None:
        self._shares: dict[str, RegulatorShare] = {}

    def create(
        self,
        *,
        share_id: str,
        source_tenant_id: str,
        regulator_tenant_id: str,
        columns: tuple[ColumnApproval, ...],
        salt: str,
        expires_at_ms: int = 0,
    ) -> RegulatorShare:
        """Create a new regulator share."""
        if len(columns) > MAX_COLUMNS:
            raise ShareError(
                "too many columns",
                limit=MAX_COLUMNS,
                got=len(columns),
            )
        if share_id in self._shares:
            raise ShareError("share already exists", share_id=share_id)
        share = RegulatorShare(
            share_id=share_id,
            source_tenant_id=source_tenant_id,
            regulator_tenant_id=regulator_tenant_id,
            approved_columns=columns,
            salt=salt,
            expires_at_ms=expires_at_ms,
        )
        self._shares[share_id] = share
        return share

    def get(self, share_id: str) -> RegulatorShare:
        """Look up a share by id."""
        s = self._shares.get(share_id)
        if s is None:
            raise ShareError("share not found", share_id=share_id)
        return s

    def activate(self, share_id: str) -> None:
        """Activate a pending share."""
        self.get(share_id).activate()

    def revoke(self, share_id: str) -> None:
        """Revoke a share immediately."""
        self.get(share_id).revoke()

    def active_shares(self) -> list[RegulatorShare]:
        """Return all currently active shares."""
        return [s for s in self._shares.values() if s.state == ShareState.ACTIVE]

    @property
    def count(self) -> int:
        """Number of shares."""
        return len(self._shares)
