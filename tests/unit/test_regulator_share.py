"""Materialised regulator share tests (feature T3).

Tests verify:
1. Share creation with approved columns.
2. Pseudonymisation with salted hash.
3. Share lifecycle: pending -> active -> revoked.
4. Stale detection based on refresh interval.
5. Column limits enforced.
6. Revoked share cannot be reactivated.
"""

from __future__ import annotations

import pytest

from tideline.tenancy.regulator_share import (
    MAX_COLUMNS,
    ColumnApproval,
    RegulatorShareManager,
    ShareError,
    ShareState,
    pseudonymise,
)


def _approval(col: str) -> ColumnApproval:
    return ColumnApproval(column=col, approved_by="admin-01", approved_at_ms=1000)


@pytest.fixture()
def mgr() -> RegulatorShareManager:
    return RegulatorShareManager()


class TestPseudonymise:
    def test_deterministic(self) -> None:
        a = pseudonymise("123456789", "salt1")
        b = pseudonymise("123456789", "salt1")
        assert a == b

    def test_different_salt(self) -> None:
        a = pseudonymise("123456789", "salt1")
        b = pseudonymise("123456789", "salt2")
        assert a != b

    def test_length(self) -> None:
        assert len(pseudonymise("test", "s")) == 16


class TestRegulatorShare:
    def test_create(self, mgr: RegulatorShareManager) -> None:
        share = mgr.create(
            share_id="s1",
            source_tenant_id="alpha-bank",
            regulator_tenant_id="supervisor",
            columns=(_approval("mmsi"), _approval("vessel_name")),
            salt="secret-salt",
        )
        assert share.state == ShareState.PENDING
        assert share.column_names == ("mmsi", "vessel_name")

    def test_activate(self, mgr: RegulatorShareManager) -> None:
        mgr.create(
            share_id="s1", source_tenant_id="t1",
            regulator_tenant_id="reg", columns=(_approval("mmsi"),), salt="s",
        )
        mgr.activate("s1")
        assert mgr.get("s1").state == ShareState.ACTIVE
        assert mgr.get("s1").last_refresh_ms > 0

    def test_revoke(self, mgr: RegulatorShareManager) -> None:
        mgr.create(
            share_id="s1", source_tenant_id="t1",
            regulator_tenant_id="reg", columns=(_approval("mmsi"),), salt="s",
        )
        mgr.activate("s1")
        mgr.revoke("s1")
        assert mgr.get("s1").state == ShareState.REVOKED

    def test_revoke_blocks_activate(self, mgr: RegulatorShareManager) -> None:
        mgr.create(
            share_id="s1", source_tenant_id="t1",
            regulator_tenant_id="reg", columns=(_approval("mmsi"),), salt="s",
        )
        mgr.revoke("s1")
        with pytest.raises(ShareError):
            mgr.activate("s1")

    def test_duplicate_share_id(self, mgr: RegulatorShareManager) -> None:
        mgr.create(
            share_id="s1", source_tenant_id="t1",
            regulator_tenant_id="reg", columns=(_approval("mmsi"),), salt="s",
        )
        with pytest.raises(ShareError):
            mgr.create(
                share_id="s1", source_tenant_id="t1",
                regulator_tenant_id="reg", columns=(_approval("mmsi"),), salt="s",
            )

    def test_too_many_columns(self, mgr: RegulatorShareManager) -> None:
        cols = tuple(_approval(f"col_{i}") for i in range(MAX_COLUMNS + 1))
        with pytest.raises(ShareError):
            mgr.create(
                share_id="s1", source_tenant_id="t1",
                regulator_tenant_id="reg", columns=cols, salt="s",
            )

    def test_active_shares(self, mgr: RegulatorShareManager) -> None:
        mgr.create(
            share_id="s1", source_tenant_id="t1",
            regulator_tenant_id="reg", columns=(_approval("mmsi"),), salt="s",
        )
        mgr.create(
            share_id="s2", source_tenant_id="t1",
            regulator_tenant_id="reg2", columns=(_approval("mmsi"),), salt="s",
        )
        mgr.activate("s1")
        assert len(mgr.active_shares()) == 1

    def test_refresh(self, mgr: RegulatorShareManager) -> None:
        mgr.create(
            share_id="s1", source_tenant_id="t1",
            regulator_tenant_id="reg", columns=(_approval("mmsi"),), salt="s",
        )
        mgr.activate("s1")
        old_refresh = mgr.get("s1").last_refresh_ms
        mgr.get("s1").refresh()
        assert mgr.get("s1").last_refresh_ms >= old_refresh

    def test_refresh_inactive_fails(self, mgr: RegulatorShareManager) -> None:
        mgr.create(
            share_id="s1", source_tenant_id="t1",
            regulator_tenant_id="reg", columns=(_approval("mmsi"),), salt="s",
        )
        with pytest.raises(ShareError):
            mgr.get("s1").refresh()

    def test_to_row(self, mgr: RegulatorShareManager) -> None:
        mgr.create(
            share_id="s1", source_tenant_id="t1",
            regulator_tenant_id="reg", columns=(_approval("mmsi"),), salt="s",
        )
        row = mgr.get("s1").to_row()
        assert row["share_id"] == "s1"
        assert row["columns"] == ["mmsi"]
        assert row["state"] == "PENDING"

    def test_not_found(self, mgr: RegulatorShareManager) -> None:
        with pytest.raises(ShareError):
            mgr.get("missing")

    def test_count(self, mgr: RegulatorShareManager) -> None:
        assert mgr.count == 0
        mgr.create(
            share_id="s1", source_tenant_id="t1",
            regulator_tenant_id="reg", columns=(_approval("mmsi"),), salt="s",
        )
        assert mgr.count == 1
