"""Synthetic tenants and their portfolios for chaos scenarios.

Architecture rule 7 says public facts are computed **once** and tenants are bound only by
governance. So a tenant here is not a partition of the data: it is a *portfolio*, a declared list
of hulls a customer cares about. The chaos runs produce one set of facts, and the tenancy module
(Postgres RLS, OPA, Unity Catalog) decides who may read which of them.

Keeping the portfolios in the truth ledger matters for a later scenario: when a hull appears in
two customers' portfolios, the proof must show that one detection produced one alert that both
can see through their own governance path - not two alerts, and not one alert the second customer
silently cannot see.

Every assignment is deterministic. A hull named in a portfolio belongs to it; a hull named nowhere
is assigned by a hash of its MMSI, so the same scenario always lands the same hulls with the same
customers.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from tideline.common.errors import TenancyError
from tideline.common.hashing import sha256_text


class TenantKind(StrEnum):
    """What sort of customer a tenant is, which decides what it is allowed to see."""

    #: Trade-finance or correspondent bank screening counterparties.
    BANK = "BANK"
    #: Marine insurer or P&I club underwriting voyages.
    INSURER = "INSURER"
    #: Port authority watching arrivals in its own waters.
    PORT = "PORT"
    #: Regulator or enforcement body, served through revocable shares rather than a portfolio.
    REGULATOR = "REGULATOR"

    @property
    def holds_portfolio(self) -> bool:
        """True when this kind of tenant subscribes to a list of hulls of its own."""
        return self is not TenantKind.REGULATOR


@dataclass(frozen=True, slots=True)
class ChaosTenant:
    """One synthetic customer and the hulls it watches."""

    tenant_id: str
    display_name: str
    kind: TenantKind
    mmsis: frozenset[int] = frozenset()

    def __post_init__(self) -> None:
        if not self.tenant_id:
            raise ValueError("a tenant needs an id")
        if self.mmsis and not self.kind.holds_portfolio:
            raise ValueError(
                f"tenant {self.tenant_id} is a {self.kind} and cannot hold a portfolio; "
                "regulators are served by revocable shares"
            )

    def covers(self, mmsi: int) -> bool:
        """True when this hull is in the tenant's portfolio."""
        return mmsi in self.mmsis

    def with_mmsis(self, mmsis: Iterable[int]) -> ChaosTenant:
        """Return a copy whose portfolio also contains *mmsis*."""
        return ChaosTenant(
            tenant_id=self.tenant_id,
            display_name=self.display_name,
            kind=self.kind,
            mmsis=frozenset(self.mmsis | frozenset(mmsis)),
        )

    def to_row(self) -> dict[str, Any]:
        """Return the receipt row form."""
        return {
            "tenant_id": self.tenant_id,
            "display_name": self.display_name,
            "kind": str(self.kind),
            "mmsis": sorted(self.mmsis),
        }


#: The standing cast of synthetic customers. SYNTHETIC: none of these is a real organisation.
DEFAULT_TENANTS: Final[tuple[ChaosTenant, ...]] = (
    ChaosTenant(
        tenant_id="alpha-bank",
        display_name="Alpha Trade Bank (SYNTHETIC)",
        kind=TenantKind.BANK,
    ),
    ChaosTenant(
        tenant_id="northsea-mutual",
        display_name="North Sea Mutual P&I (SYNTHETIC)",
        kind=TenantKind.INSURER,
    ),
    ChaosTenant(
        tenant_id="port-authority",
        display_name="Oresund Port Authority (SYNTHETIC)",
        kind=TenantKind.PORT,
    ),
    ChaosTenant(
        tenant_id="supervisor",
        display_name="National Maritime Supervisor (SYNTHETIC)",
        kind=TenantKind.REGULATOR,
    ),
)


class TenantBook:
    """The tenants in a scenario and the hulls each one watches."""

    __slots__ = ("_order", "_tenants")

    def __init__(self, tenants: Sequence[ChaosTenant] = DEFAULT_TENANTS) -> None:
        """Create a book from a list of tenants.

        Raises:
            TenancyError: if two tenants share an id, or if no tenant can hold a portfolio.
        """
        self._tenants: dict[str, ChaosTenant] = {}
        for tenant in tenants:
            if tenant.tenant_id in self._tenants:
                raise TenancyError("duplicate tenant id", tenant_id=tenant.tenant_id)
            self._tenants[tenant.tenant_id] = tenant
        self._order = tuple(
            tenant.tenant_id for tenant in self._tenants.values() if tenant.kind.holds_portfolio
        )
        if not self._order:
            raise TenancyError("a scenario needs at least one tenant that holds a portfolio")

    def __len__(self) -> int:
        return len(self._tenants)

    def __contains__(self, tenant_id: object) -> bool:
        return tenant_id in self._tenants

    @property
    def tenants(self) -> tuple[ChaosTenant, ...]:
        """Every tenant, in declaration order."""
        return tuple(self._tenants.values())

    def get(self, tenant_id: str) -> ChaosTenant | None:
        """Return a tenant by id, or None."""
        return self._tenants.get(tenant_id)

    def require(self, tenant_id: str) -> ChaosTenant:
        """Return a tenant by id.

        Raises:
            TenancyError: if no such tenant is declared. A scenario naming an unknown tenant would
                otherwise produce facts nobody can see.
        """
        tenant = self._tenants.get(tenant_id)
        if tenant is None:
            raise TenancyError("unknown tenant", tenant_id=tenant_id, known=sorted(self._tenants))
        return tenant

    def assign(self, mmsi: int, *, declared: str | None = None) -> ChaosTenant:
        """Return the tenant that watches *mmsi*, adding it to that portfolio.

        A declared tenant wins. Otherwise the hull is placed by a hash of its MMSI across the
        portfolio-holding tenants, which spreads hulls without ever depending on iteration order
        or on when the hull happened to be created.
        """
        if declared is not None:
            tenant = self.require(declared)
            if not tenant.kind.holds_portfolio:
                raise TenancyError(
                    "this tenant cannot hold a portfolio",
                    tenant_id=tenant.tenant_id,
                    tenant_kind=str(tenant.kind),
                )
        else:
            index = int(sha256_text(f"tenant|{mmsi}")[:8], 16) % len(self._order)
            tenant = self._tenants[self._order[index]]
        updated = tenant.with_mmsis([mmsi])
        self._tenants[tenant.tenant_id] = updated
        return updated

    def tenant_for(self, mmsi: int) -> ChaosTenant | None:
        """Return the tenant already watching *mmsi*, or None."""
        for tenant in self._tenants.values():
            if tenant.covers(mmsi):
                return tenant
        return None

    def portfolios(self) -> dict[str, tuple[int, ...]]:
        """Return each tenant's portfolio, sorted."""
        return {tenant.tenant_id: tuple(sorted(tenant.mmsis)) for tenant in self._tenants.values()}

    def shared_hulls(self) -> tuple[int, ...]:
        """Hulls that appear in more than one portfolio.

        These are the interesting ones for the tenancy proof: one fact, two customers, two
        independent governance decisions.
        """
        counts: dict[int, int] = {}
        for tenant in self._tenants.values():
            for mmsi in tenant.mmsis:
                counts[mmsi] = counts.get(mmsi, 0) + 1
        return tuple(sorted(mmsi for mmsi, count in counts.items() if count > 1))

    def to_rows(self) -> list[dict[str, Any]]:
        """Return the book as receipt rows."""
        return [tenant.to_row() for tenant in self._tenants.values()]

    @classmethod
    def from_mappings(cls, raw: Sequence[Mapping[str, Any]]) -> TenantBook:
        """Build a book from a scenario file's ``tenants`` list, defaulting when it is absent."""
        if not raw:
            return cls()
        return cls(
            [
                ChaosTenant(
                    tenant_id=str(entry["tenant_id"]),
                    display_name=str(entry.get("display_name", entry["tenant_id"])),
                    kind=TenantKind(str(entry.get("kind", "BANK")).upper()),
                    mmsis=frozenset(int(mmsi) for mmsi in entry.get("mmsis", ())),
                )
                for entry in raw
            ]
        )
