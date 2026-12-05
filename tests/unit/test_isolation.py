"""Physical isolation tests (feature T4).

Tests verify:
1. Tenant provisioning creates correct manifest.
2. Schema naming follows convention.
3. Storage prefix isolation.
4. Key assignment.
5. Deprovisioning removes tenant.
6. Tenant limit enforced.
7. Duplicate provisioning rejected.
"""

from __future__ import annotations

import pytest

from tideline.tenancy.isolation import (
    MAX_TENANTS,
    IsolationError,
    IsolationLevel,
    IsolationManifest,
    IsolationProvisioner,
)


@pytest.fixture()
def prov() -> IsolationProvisioner:
    return IsolationProvisioner()


class TestIsolationManifest:
    def test_to_row(self) -> None:
        m = IsolationManifest(
            tenant_id="t1", level=IsolationLevel.SCHEMA,
            db_schema="tenant_t1", storage_prefix="tenants/t1/",
            key_id="dek-t1",
        )
        row = m.to_row()
        assert row["tenant_id"] == "t1"
        assert row["level"] == "SCHEMA"
        assert row["db_schema"] == "tenant_t1"


class TestProvisioner:
    def test_provision_schema(self, prov: IsolationProvisioner) -> None:
        m = prov.provision("alpha-bank")
        assert m.level == IsolationLevel.SCHEMA
        assert m.db_schema == "tenant_alpha_bank"
        assert m.storage_prefix == "tenants/alpha-bank/"

    def test_provision_physical(self, prov: IsolationProvisioner) -> None:
        m = prov.provision("vip-tenant", level=IsolationLevel.PHYSICAL)
        assert m.level == IsolationLevel.PHYSICAL

    def test_provision_custom_key(self, prov: IsolationProvisioner) -> None:
        m = prov.provision("t1", key_id="custom-key-123")
        assert m.key_id == "custom-key-123"

    def test_provision_default_key(self, prov: IsolationProvisioner) -> None:
        m = prov.provision("alpha-bank")
        assert m.key_id == "dek-alpha-ba"

    def test_duplicate(self, prov: IsolationProvisioner) -> None:
        prov.provision("t1")
        with pytest.raises(IsolationError):
            prov.provision("t1")

    def test_get(self, prov: IsolationProvisioner) -> None:
        prov.provision("t1")
        m = prov.get("t1")
        assert m.tenant_id == "t1"

    def test_get_missing(self, prov: IsolationProvisioner) -> None:
        with pytest.raises(IsolationError):
            prov.get("missing")

    def test_deprovision(self, prov: IsolationProvisioner) -> None:
        prov.provision("t1")
        assert prov.deprovision("t1") is True
        assert prov.count == 0

    def test_deprovision_missing(self, prov: IsolationProvisioner) -> None:
        assert prov.deprovision("missing") is False

    def test_tenant_limit(self, prov: IsolationProvisioner) -> None:
        for i in range(MAX_TENANTS):
            prov.provision(f"t-{i}")
        with pytest.raises(IsolationError):
            prov.provision("overflow")

    def test_count(self, prov: IsolationProvisioner) -> None:
        assert prov.count == 0
        prov.provision("t1")
        prov.provision("t2")
        assert prov.count == 2

    def test_all_manifests(self, prov: IsolationProvisioner) -> None:
        prov.provision("t1")
        prov.provision("t2")
        manifests = prov.all_manifests()
        ids = {m.tenant_id for m in manifests}
        assert ids == {"t1", "t2"}
