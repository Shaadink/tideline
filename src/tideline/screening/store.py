"""Storing portfolios, subscriptions and the answers already given (feature M8).

Monitoring needs memory. "Tell me when something changes" can only be answered by a system that
remembers what it said last time, so the last answer per hull is stored and the next run is a
comparison rather than a fresh screening.

SQLAlchemy Core on the same two engines as the workbench store (SQLite for tests and the laptop
demo, PostgreSQL in the deployment), and the same discipline: the tenant predicate is in the
query, a portfolio's entries travel as one JSON payload written by its own ``to_row``, and
nothing is updated in place except the one row that is by definition current - the latest answer
for a hull.

**On secrets.** A subscription's signing secret has to be recoverable, because the dispatcher
signs with it; it is therefore stored, and that is a real exposure worth naming rather than
hiding: anybody with the database has every customer's webhook secret. Envelope encryption
through Key Vault arrives with M11, the column is sized for a wrapped secret, and the limitation
is written down in LIMITATIONS.md. What this module does do is keep the secret out of every
``to_row``, every log line and every API response, so the only way to see one is to read the
database directly.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, Final

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    delete,
    insert,
    select,
)
from sqlalchemy.engine import Engine

from tideline.api.webhooks_dispatcher import EventType, Subscription
from tideline.screening.models import Decision, ScreeningError
from tideline.screening.portfolio import Portfolio, PortfolioEntry
from tideline.screening.screen import subject_from_row

#: Metadata for the screening tables, kept apart from the workbench's so a deployment can create
#: either set alone.
METADATA: Final[MetaData] = MetaData()

PORTFOLIOS: Final[Table] = Table(
    "sc_portfolios",
    METADATA,
    Column("portfolio_id", String(64), primary_key=True),
    Column("tenant_id", String(128), nullable=False, index=True),
    Column("name", String(256), nullable=False),
    Column("created_at_ms", BigInteger, nullable=False),
    Column("created_by", String(128), nullable=False),
    Column("webhook_url", Text, nullable=False, default=""),
    Column("payload", JSON, nullable=False),
    UniqueConstraint("tenant_id", "name", name="sc_portfolio_name"),
)

SUBSCRIPTIONS: Final[Table] = Table(
    "sc_subscriptions",
    METADATA,
    Column("subscription_id", String(64), primary_key=True),
    Column("tenant_id", String(128), nullable=False, index=True),
    Column("url", Text, nullable=False),
    # Sized for a wrapped secret, not only a raw one: see the module docstring.
    Column("secret", String(1024), nullable=False),
    Column("events", JSON, nullable=False),
    Column("active", Boolean, nullable=False, default=True),
    Column("created_at_ms", BigInteger, nullable=False),
)

LAST_ANSWER: Final[Table] = Table(
    "sc_last_answer",
    METADATA,
    Column("tenant_id", String(128), nullable=False, index=True),
    Column("vessel_key", String(64), nullable=False),
    Column("decision", String(32), nullable=False),
    Column("result_id", String(64), nullable=False),
    Column("as_of_ms", BigInteger, nullable=False),
    Column("known_at_ms", BigInteger, nullable=False),
    Column("hit_digest", String(64), nullable=False),
    UniqueConstraint("tenant_id", "vessel_key", name="sc_last_answer_key"),
)


def create_all(engine: Engine) -> None:
    """Create the screening tables if they are not there."""
    METADATA.create_all(engine)


def _payload(row: Any) -> dict[str, Any]:
    """Return a JSON column as a dict, whichever way the driver handed it over."""
    return dict(row) if isinstance(row, dict) else dict(json.loads(row))


class ScreeningStore:
    """Portfolios, subscriptions and last answers, on any SQLAlchemy engine."""

    __slots__ = ("_engine",)

    def __init__(self, engine: Engine, *, create: bool = True) -> None:
        """Build a store over *engine*, creating the tables unless told not to."""
        self._engine = engine
        if create:
            create_all(engine)

    @property
    def engine(self) -> Engine:
        """The engine this store writes to."""
        return self._engine

    # --- portfolios ---------------------------------------------------------------------

    def save_portfolio(self, portfolio: Portfolio) -> None:
        """Insert or replace a portfolio."""
        with self._engine.begin() as connection:
            connection.execute(
                delete(PORTFOLIOS).where(PORTFOLIOS.c.portfolio_id == portfolio.portfolio_id)
            )
            connection.execute(
                insert(PORTFOLIOS).values(
                    portfolio_id=portfolio.portfolio_id,
                    tenant_id=portfolio.tenant_id,
                    name=portfolio.name,
                    created_at_ms=portfolio.created_at_ms,
                    created_by=portfolio.created_by,
                    webhook_url=portfolio.webhook_url,
                    payload={
                        **portfolio.to_row(include_entries=True),
                        # Carried in the payload as well as in its own column: ``to_row`` is the
                        # published shape and does not expose a customer's endpoint, and a
                        # restored portfolio still has to know where its events go.
                        "webhook_url": portfolio.webhook_url,
                        "labels": list(portfolio.labels),
                    },
                )
            )

    def portfolio(self, portfolio_id: str, *, tenant_id: str) -> Portfolio | None:
        """Return one portfolio, or None. The tenant predicate is in the query."""
        with self._engine.connect() as connection:
            row = connection.execute(
                select(PORTFOLIOS.c.payload).where(
                    PORTFOLIOS.c.portfolio_id == portfolio_id,
                    PORTFOLIOS.c.tenant_id == tenant_id,
                )
            ).first()
        if row is None:
            return None
        return _portfolio_from_payload(_payload(row[0]))

    def portfolios(self, tenant_id: str) -> Sequence[Portfolio]:
        """Return a tenant's portfolios, newest first."""
        with self._engine.connect() as connection:
            rows = connection.execute(
                select(PORTFOLIOS.c.payload)
                .where(PORTFOLIOS.c.tenant_id == tenant_id)
                .order_by(PORTFOLIOS.c.created_at_ms.desc(), PORTFOLIOS.c.portfolio_id)
            ).all()
        return [_portfolio_from_payload(_payload(row[0])) for row in rows]

    def delete_portfolio(self, portfolio_id: str, *, tenant_id: str) -> bool:
        """Delete a portfolio. Returns whether anything was deleted."""
        with self._engine.begin() as connection:
            result = connection.execute(
                delete(PORTFOLIOS).where(
                    PORTFOLIOS.c.portfolio_id == portfolio_id,
                    PORTFOLIOS.c.tenant_id == tenant_id,
                )
            )
        return bool(result.rowcount)

    # --- subscriptions ------------------------------------------------------------------

    def save_subscription(self, subscription: Subscription, *, at_ms: int) -> None:
        """Insert or replace a subscription."""
        with self._engine.begin() as connection:
            connection.execute(
                delete(SUBSCRIPTIONS).where(
                    SUBSCRIPTIONS.c.subscription_id == subscription.subscription_id
                )
            )
            connection.execute(
                insert(SUBSCRIPTIONS).values(
                    subscription_id=subscription.subscription_id,
                    tenant_id=subscription.tenant_id,
                    url=subscription.url,
                    secret=subscription.secret,
                    events=sorted(item.value for item in subscription.events),
                    active=subscription.active,
                    created_at_ms=at_ms,
                )
            )

    def subscriptions(self, tenant_id: str) -> Sequence[Subscription]:
        """Return a tenant's subscriptions, secrets included - this is the signing path."""
        with self._engine.connect() as connection:
            rows = connection.execute(
                select(SUBSCRIPTIONS)
                .where(SUBSCRIPTIONS.c.tenant_id == tenant_id)
                .order_by(SUBSCRIPTIONS.c.created_at_ms, SUBSCRIPTIONS.c.subscription_id)
            ).all()
        out: list[Subscription] = []
        for row in rows:
            names = row.events if isinstance(row.events, list) else json.loads(row.events)
            out.append(
                Subscription(
                    subscription_id=row.subscription_id,
                    tenant_id=row.tenant_id,
                    url=row.url,
                    secret=row.secret,
                    events=frozenset(EventType(name) for name in names),
                    active=bool(row.active),
                )
            )
        return out

    def delete_subscription(self, subscription_id: str, *, tenant_id: str) -> bool:
        """Delete a subscription. Returns whether anything was deleted."""
        with self._engine.begin() as connection:
            result = connection.execute(
                delete(SUBSCRIPTIONS).where(
                    SUBSCRIPTIONS.c.subscription_id == subscription_id,
                    SUBSCRIPTIONS.c.tenant_id == tenant_id,
                )
            )
        return bool(result.rowcount)

    # --- last answers -------------------------------------------------------------------

    def remember(
        self,
        *,
        tenant_id: str,
        vessel_key: str,
        decision: Decision,
        result_id: str,
        as_of_ms: int,
        known_at_ms: int,
        hit_digest: str,
    ) -> None:
        """Record the current answer for a hull, replacing the previous one.

        The one row in this schema that is genuinely current rather than historical. The history
        is not lost: every answer was published as an event and every event is in the delivery
        log and, for a case, in the audit trail.
        """
        with self._engine.begin() as connection:
            connection.execute(
                delete(LAST_ANSWER).where(
                    LAST_ANSWER.c.tenant_id == tenant_id,
                    LAST_ANSWER.c.vessel_key == vessel_key,
                )
            )
            connection.execute(
                insert(LAST_ANSWER).values(
                    tenant_id=tenant_id,
                    vessel_key=vessel_key,
                    decision=decision.value,
                    result_id=result_id,
                    as_of_ms=as_of_ms,
                    known_at_ms=known_at_ms,
                    hit_digest=hit_digest,
                )
            )

    def last_answer(self, *, tenant_id: str, vessel_key: str) -> dict[str, Any] | None:
        """Return what was last said about a hull, or None if it has never been screened."""
        with self._engine.connect() as connection:
            row = connection.execute(
                select(LAST_ANSWER).where(
                    LAST_ANSWER.c.tenant_id == tenant_id,
                    LAST_ANSWER.c.vessel_key == vessel_key,
                )
            ).first()
        if row is None:
            return None
        return {
            "vessel_key": row.vessel_key,
            "decision": row.decision,
            "result_id": row.result_id,
            "as_of_ms": row.as_of_ms,
            "known_at_ms": row.known_at_ms,
            "hit_digest": row.hit_digest,
        }


def _portfolio_from_payload(payload: dict[str, Any]) -> Portfolio:
    """Rebuild a portfolio from its stored payload.

    Raises:
        ScreeningError: if the payload has no vessels, which would mean a stored portfolio that
            monitors nothing and would look healthy doing it.
    """
    vessels = payload.get("vessels")
    if not vessels:
        raise ScreeningError(
            "a stored portfolio has no vessels", portfolio_id=payload.get("portfolio_id")
        )
    entries = tuple(
        PortfolioEntry(
            subject=subject_from_row(row),
            added_at_ms=int(row.get("added_at_ms", payload["created_at_ms"])),
            line=int(row.get("line", 0)),
        )
        for row in vessels
    )
    return Portfolio(
        portfolio_id=payload["portfolio_id"],
        tenant_id=payload["tenant_id"],
        name=payload["name"],
        created_at_ms=int(payload["created_at_ms"]),
        created_by=payload["created_by"],
        entries=entries,
        webhook_url=payload.get("webhook_url", "") or "",
        labels=tuple(payload.get("labels", ())),
    )


def sqlite_engine(path: str = ":memory:") -> Engine:
    """Return an engine for a local SQLite database, screening tables created.

    Used by the tests and by the single-laptop demo. The in-memory case shares one connection,
    because each new connection would otherwise get its own empty database and a portfolio saved
    on one request would be missing on the next.
    """
    if path == ":memory:":
        from sqlalchemy.pool import StaticPool

        engine = create_engine(
            "sqlite+pysqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            future=True,
        )
    else:
        engine = create_engine(f"sqlite+pysqlite:///{path}", future=True)
    create_all(engine)
    return engine
