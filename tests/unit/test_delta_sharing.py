"""Delta Sharing and revocation tests (feature A4).

Tests verify:
1. Share grant creates an active share with deterministic id.
2. Duplicate active grant is rejected.
3. Revoke marks share REVOKED and measures exposure window.
4. Revoking a non-existent or already-revoked share raises.
5. Crypto-shred marks all tenant shares SHREDDED.
6. Tenant isolation: one tenant cannot see another's shares.
7. Share limit per tenant is enforced.
8. Grant listing and active count are correct.
9. CryptoShredEvent records affected share count.
10. Diagnostic to_row is well-formed.
"""

from __future__ import annotations

import pytest

from tideline.common.timeutil import Clock
from tideline.tenancy.sharing import (
    MAX_SHARES_PER_TENANT,
    ShareError,
    ShareManager,
    ShareStatus,
    share_id,
)


class FakeClock(Clock):
    """Clock for tests."""

    def __init__(self, start_ms: int = 1_000_000) -> None:
        self._now = start_ms

    def now_ms(self) -> int:
        return self._now

    def advance(self, ms: int) -> None:
        self._now += ms


@pytest.fixture()
def mgr() -> ShareManager:
    return ShareManager(clock=FakeClock(1_000_000))


class TestShareId:
    def test_deterministic(self) -> None:
        a = share_id("t1", "reg-a", "alerts")
        b = share_id("t1", "reg-a", "alerts")
        assert a == b

    def test_different_inputs(self) -> None:
        a = share_id("t1", "reg-a", "alerts")
        b = share_id("t1", "reg-b", "alerts")
        assert a != b


class TestGrant:
    def test_creates_active(self, mgr: ShareManager) -> None:
        g = mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        assert g.status is ShareStatus.ACTIVE
        assert g.tenant_id == "t1"
        assert g.recipient == "reg-a"

    def test_deterministic_id(self, mgr: ShareManager) -> None:
        g = mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        assert g.share_id == share_id("t1", "reg-a", "alerts")

    def test_duplicate_rejected(self, mgr: ShareManager) -> None:
        mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        with pytest.raises(ShareError):
            mgr.grant(
                tenant_id="t1", recipient="reg-a", table="alerts", granted_by="bob",
            )

    def test_re_grant_after_revoke(self, mgr: ShareManager) -> None:
        g = mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        mgr.revoke(g.share_id, tenant_id="t1", revoked_by="alice")
        g2 = mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="bob",
        )
        assert g2.status is ShareStatus.ACTIVE


class TestRevoke:
    def test_revokes(self, mgr: ShareManager) -> None:
        g = mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        revoked = mgr.revoke(g.share_id, tenant_id="t1", revoked_by="bob")
        assert revoked.status is ShareStatus.REVOKED
        assert revoked.revoked_by == "bob"

    def test_measures_exposure(self, mgr: ShareManager) -> None:
        g = mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        revoked = mgr.revoke(
            g.share_id, tenant_id="t1", revoked_by="bob", last_read_ms=999_000,
        )
        assert revoked.exposure_window_ms is not None
        assert revoked.exposure_window_ms == 1_000

    def test_not_found(self, mgr: ShareManager) -> None:
        with pytest.raises(ShareError):
            mgr.revoke("nonexistent", tenant_id="t1", revoked_by="alice")

    def test_already_revoked(self, mgr: ShareManager) -> None:
        g = mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        mgr.revoke(g.share_id, tenant_id="t1", revoked_by="bob")
        with pytest.raises(ShareError):
            mgr.revoke(g.share_id, tenant_id="t1", revoked_by="bob")

    def test_wrong_tenant(self, mgr: ShareManager) -> None:
        g = mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        with pytest.raises(ShareError):
            mgr.revoke(g.share_id, tenant_id="t2", revoked_by="eve")


class TestCryptoShred:
    def test_shreds_active(self, mgr: ShareManager) -> None:
        mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        mgr.grant(
            tenant_id="t1", recipient="reg-b", table="cases", granted_by="alice",
        )
        event = mgr.crypto_shred(tenant_id="t1", shredded_by="admin", key_id="k1")
        assert event.affected_shares == 2
        assert mgr.active_count("t1") == 0

    def test_shreds_revoked(self, mgr: ShareManager) -> None:
        g = mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        mgr.revoke(g.share_id, tenant_id="t1", revoked_by="bob")
        event = mgr.crypto_shred(tenant_id="t1", shredded_by="admin", key_id="k1")
        assert event.affected_shares == 1
        got = mgr.get(g.share_id, tenant_id="t1")
        assert got is not None
        assert got.status is ShareStatus.SHREDDED

    def test_other_tenant_untouched(self, mgr: ShareManager) -> None:
        mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        mgr.grant(
            tenant_id="t2", recipient="reg-b", table="alerts", granted_by="bob",
        )
        mgr.crypto_shred(tenant_id="t1", shredded_by="admin", key_id="k1")
        assert mgr.active_count("t2") == 1

    def test_event_recorded(self, mgr: ShareManager) -> None:
        mgr.crypto_shred(tenant_id="t1", shredded_by="admin", key_id="k1")
        events = mgr.shred_events("t1")
        assert len(events) == 1
        assert events[0].key_id == "k1"


class TestTenantIsolation:
    def test_get_isolation(self, mgr: ShareManager) -> None:
        g = mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        assert mgr.get(g.share_id, tenant_id="t2") is None

    def test_list_isolation(self, mgr: ShareManager) -> None:
        mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        mgr.grant(
            tenant_id="t2", recipient="reg-b", table="alerts", granted_by="bob",
        )
        assert len(mgr.list_grants("t1")) == 1
        assert len(mgr.list_grants("t2")) == 1


class TestLimits:
    def test_share_limit(self) -> None:
        mgr = ShareManager(clock=FakeClock())
        for i in range(MAX_SHARES_PER_TENANT):
            mgr.grant(
                tenant_id="t1",
                recipient=f"reg-{i}",
                table="alerts",
                granted_by="alice",
            )
        with pytest.raises(ShareError):
            mgr.grant(
                tenant_id="t1",
                recipient="reg-overflow",
                table="alerts",
                granted_by="alice",
            )


class TestDiagnostics:
    def test_to_row(self, mgr: ShareManager) -> None:
        g = mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        mgr.grant(
            tenant_id="t1", recipient="reg-b", table="cases", granted_by="alice",
        )
        mgr.revoke(g.share_id, tenant_id="t1", revoked_by="bob")
        row = mgr.to_row()
        assert row["total_grants"] == 2
        assert row["active"] == 1
        assert row["revoked"] == 1

    def test_grant_to_row(self, mgr: ShareManager) -> None:
        g = mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        row = g.to_row()
        assert row["share_id"] == g.share_id
        assert row["status"] == "ACTIVE"
        assert "revoked_at_ms" not in row

    def test_revoked_to_row(self, mgr: ShareManager) -> None:
        g = mgr.grant(
            tenant_id="t1", recipient="reg-a", table="alerts", granted_by="alice",
        )
        revoked = mgr.revoke(
            g.share_id, tenant_id="t1", revoked_by="bob", last_read_ms=999_000,
        )
        row = revoked.to_row()
        assert row["status"] == "REVOKED"
        assert "revoked_at_ms" in row
        assert "exposure_window_ms" in row

    def test_shred_event_to_row(self, mgr: ShareManager) -> None:
        event = mgr.crypto_shred(tenant_id="t1", shredded_by="admin", key_id="k1")
        row = event.to_row()
        assert row["key_id"] == "k1"
        assert row["affected_shares"] == 0
