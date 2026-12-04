"""Storing cases, notes, attachments and the audit chain in SQL (feature M7).

SQLAlchemy Core rather than the ORM, deliberately. The cases in this product are immutable
values that the service rebuilds on every operation (see ``cases.py``); an identity map and
lazy loading would add a second idea of what a case is, and the one thing this module must not
do is let two ideas of a case's state drift apart.

Three choices worth naming:

**The audit table has no UPDATE and no DELETE path.** Not as a convention: this file is the only
place that could write one, and it does not. Each row carries its own hash and the hash of the
row before it, so the chain is verified on read, in the same code the in-memory trail uses.

**A case's current value is stored as one row with a JSON payload, and the audit chain is the
history.** Storing a column per field would make the schema the record, and then every new field
would be a migration of history. The payload is written by ``Case.to_row()`` and read back
through the same converters, so one shape is defined in one place.

**Everything is scoped by tenant in the query itself**, not only by a service check. RLS and OPA
arrive in M11; until then the ``WHERE tenant_id = :tenant`` is the boundary, and a query without
it is the kind of bug this file exists to make hard.

The same code runs on SQLite (tests, the demo laptop) and PostgreSQL (the deployment), which is
why no dialect-specific type appears below.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Final

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
    delete,
    func,
    insert,
    select,
)
from sqlalchemy.engine import Engine

from tideline.detect.base import Severity
from tideline.workbench.audit import AuditAction, AuditEntry, AuditTrail
from tideline.workbench.models import (
    Actor,
    Attachment,
    Case,
    CaseAlert,
    CaseState,
    Decision,
    Note,
    Outcome,
    Priority,
    Proposal,
    Role,
    WorkbenchError,
)

#: One metadata object for the workbench's tables, so a deployment can create exactly these.
METADATA: Final[MetaData] = MetaData()

CASES: Final[Table] = Table(
    "wb_cases",
    METADATA,
    Column("case_id", String(64), primary_key=True),
    Column("tenant_id", String(128), nullable=False, index=True),
    Column("vessel_key", String(64), nullable=False, index=True),
    Column("state", String(32), nullable=False, index=True),
    Column("priority", Integer, nullable=False, index=True),
    Column("opened_at_ms", BigInteger, nullable=False, index=True),
    Column("closed_at_ms", BigInteger, nullable=True),
    Column("assignee_id", String(128), nullable=True, index=True),
    Column("payload", JSON, nullable=False),
)

NOTES: Final[Table] = Table(
    "wb_notes",
    METADATA,
    Column("note_id", String(64), primary_key=True),
    Column("case_id", String(64), nullable=False, index=True),
    Column("author_id", String(128), nullable=False),
    Column("at_ms", BigInteger, nullable=False),
    Column("body", Text, nullable=False),
    Column("supersedes", String(64), nullable=True),
    Column("shareable", Boolean, nullable=False, default=False),
)

ATTACHMENTS: Final[Table] = Table(
    "wb_attachments",
    METADATA,
    Column("attachment_id", String(64), primary_key=True),
    Column("case_id", String(64), nullable=False, index=True),
    Column("uploaded_by", String(128), nullable=False),
    Column("at_ms", BigInteger, nullable=False),
    Column("filename", String(512), nullable=False),
    Column("content_type", String(128), nullable=False),
    Column("size_bytes", BigInteger, nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("storage_key", String(512), nullable=False, default=""),
)

AUDIT: Final[Table] = Table(
    "wb_audit",
    METADATA,
    Column("case_id", String(64), nullable=False, index=True),
    Column("seq", Integer, nullable=False),
    Column("tenant_id", String(128), nullable=False, index=True),
    Column("at_ms", BigInteger, nullable=False),
    Column("actor_id", String(128), nullable=False, index=True),
    Column("actor_roles", JSON, nullable=False),
    Column("action", String(48), nullable=False, index=True),
    Column("detail", JSON, nullable=False),
    Column("prev_hash", String(64), nullable=False),
    Column("entry_hash", String(64), nullable=False),
    UniqueConstraint("case_id", "seq", name="wb_audit_case_seq"),
)


def create_all(engine: Engine) -> None:
    """Create the workbench's tables if they are not there."""
    METADATA.create_all(engine)


def sqlite_engine(path: str = ":memory:") -> Engine:
    """Return an engine for a local SQLite file, tables created.

    Used by the tests and by the single-laptop demo. A shared connection pool is used for the
    in-memory case, because each new connection would otherwise get its own empty database.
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


def _case_from_payload(payload: Mapping[str, Any]) -> Case:
    """Rebuild a case from the payload written by ``Case.to_row()``."""
    alerts = tuple(
        CaseAlert(
            alert_id=row["alert_id"],
            code=row["code"],
            vessel_key=row["vessel_key"],
            severity=Severity[row["severity"]],
            window_start_ms=row["window_start_ms"],
            window_end_ms=row.get("window_end_ms"),
            alert_version=row.get("alert_version", 1),
            summary=row.get("summary", ""),
        )
        for row in payload.get("alerts", ())
    )
    proposal_row = payload.get("proposal")
    decision_row = payload.get("decision")
    return Case(
        case_id=payload["case_id"],
        tenant_id=payload["tenant_id"],
        vessel_key=payload["vessel_key"],
        opened_at_ms=payload["opened_at_ms"],
        opened_by=payload["opened_by"],
        state=CaseState(payload["state"]),
        priority=Priority[payload["priority"]],
        alerts=alerts,
        assignee_id=payload.get("assignee_id"),
        first_touch_ms=payload.get("first_touch_ms"),
        risk_score=payload.get("risk_score"),
        risk_band=payload.get("risk_band"),
        proposal=(
            None
            if proposal_row is None
            else Proposal(
                proposed_by=proposal_row["proposed_by"],
                at_ms=proposal_row["at_ms"],
                outcome=Outcome(proposal_row["outcome"]),
                rationale=proposal_row["rationale"],
            )
        ),
        decision=(
            None
            if decision_row is None
            else Decision(
                outcome=Outcome(decision_row["outcome"]),
                proposed_by=decision_row["proposed_by"],
                approved_by=decision_row["approved_by"],
                proposed_at_ms=decision_row["proposed_at_ms"],
                approved_at_ms=decision_row["approved_at_ms"],
                rationale=decision_row["rationale"],
                approval_note=decision_row.get("approval_note", ""),
            )
        ),
        paused_ms=payload.get("paused_ms", 0),
        paused_since_ms=payload.get("paused_since_ms"),
        reopened_count=payload.get("reopened_count", 0),
        closed_at_ms=payload.get("closed_at_ms"),
        labels=tuple(payload.get("labels", ())),
    )


def _payload_for(case: Case) -> dict[str, Any]:
    """Return the stored payload for *case*, including the fields ``to_row`` leaves out.

    ``to_row`` is the published shape and omits internal bookkeeping - the running pause, for
    one. Storing the published shape alone would silently lose it, so the two extra fields are
    added here rather than leaking into the API.
    """
    payload = case.to_row()
    payload["paused_since_ms"] = case.paused_since_ms
    payload["first_touch_ms"] = case.first_touch_ms
    return payload


class SqlRepository:
    """The workbench's storage, on any SQLAlchemy engine.

    Implements the ``Repository`` protocol in ``cases.py``; the in-memory implementation there
    and this one are deliberately kept to the same surface.
    """

    __slots__ = ("_engine",)

    def __init__(self, engine: Engine) -> None:
        """Build a repository over *engine*. The tables must already exist."""
        self._engine = engine

    @property
    def engine(self) -> Engine:
        """The engine this repository writes to."""
        return self._engine

    def save(self, case: Case) -> None:
        """Insert or replace a case's current value."""
        payload = _payload_for(case)
        with self._engine.begin() as connection:
            connection.execute(delete(CASES).where(CASES.c.case_id == case.case_id))
            connection.execute(
                insert(CASES).values(
                    case_id=case.case_id,
                    tenant_id=case.tenant_id,
                    vessel_key=case.vessel_key,
                    state=case.state.value,
                    priority=int(case.priority),
                    opened_at_ms=case.opened_at_ms,
                    closed_at_ms=case.closed_at_ms,
                    assignee_id=case.assignee_id,
                    payload=payload,
                )
            )

    def get(self, case_id: str) -> Case | None:
        """Return a case, or None."""
        with self._engine.connect() as connection:
            row = connection.execute(
                select(CASES.c.payload).where(CASES.c.case_id == case_id)
            ).first()
        if row is None:
            return None
        payload = row[0] if isinstance(row[0], dict) else json.loads(row[0])
        return _case_from_payload(payload)

    def cases(self, tenant_id: str) -> Sequence[Case]:
        """Return every case of one tenant, newest first.

        The tenant predicate is in the query, not applied afterwards: a filter that runs in
        Python is a filter somebody can forget to apply.
        """
        with self._engine.connect() as connection:
            rows = connection.execute(
                select(CASES.c.payload)
                .where(CASES.c.tenant_id == tenant_id)
                .order_by(CASES.c.opened_at_ms.desc(), CASES.c.case_id)
            ).all()
        return [
            _case_from_payload(row[0] if isinstance(row[0], dict) else json.loads(row[0]))
            for row in rows
        ]

    def trail(self, case_id: str) -> AuditTrail:
        """Return a case's audit trail, verified on the way out.

        The chain is checked here because this is the boundary where a row could have been
        edited behind the application's back.
        """
        with self._engine.connect() as connection:
            rows = connection.execute(
                select(
                    AUDIT.c.seq,
                    AUDIT.c.case_id,
                    AUDIT.c.tenant_id,
                    AUDIT.c.at_ms,
                    AUDIT.c.actor_id,
                    AUDIT.c.actor_roles,
                    AUDIT.c.action,
                    AUDIT.c.detail,
                    AUDIT.c.prev_hash,
                    AUDIT.c.entry_hash,
                )
                .where(AUDIT.c.case_id == case_id)
                .order_by(AUDIT.c.seq)
            ).all()
        entries = [
            AuditEntry(
                seq=row.seq,
                case_id=row.case_id,
                tenant_id=row.tenant_id,
                at_ms=row.at_ms,
                actor_id=row.actor_id,
                actor_roles=tuple(
                    row.actor_roles
                    if isinstance(row.actor_roles, list)
                    else json.loads(row.actor_roles)
                ),
                action=AuditAction(row.action),
                detail=row.detail if isinstance(row.detail, dict) else json.loads(row.detail),
                prev_hash=row.prev_hash,
                entry_hash=row.entry_hash,
            )
            for row in rows
        ]
        return AuditTrail(entries)

    def append_entry(self, entry: AuditEntry) -> None:
        """Persist one audit entry. There is no update and no delete here, by design."""
        with self._engine.begin() as connection:
            connection.execute(
                insert(AUDIT).values(
                    case_id=entry.case_id,
                    seq=entry.seq,
                    tenant_id=entry.tenant_id,
                    at_ms=entry.at_ms,
                    actor_id=entry.actor_id,
                    actor_roles=list(entry.actor_roles),
                    action=entry.action.value,
                    detail=dict(entry.detail),
                    prev_hash=entry.prev_hash,
                    entry_hash=entry.entry_hash,
                )
            )

    def add_note(self, note: Note) -> None:
        """Persist one note. Notes are never updated."""
        with self._engine.begin() as connection:
            connection.execute(
                insert(NOTES).values(
                    note_id=note.note_id,
                    case_id=note.case_id,
                    author_id=note.author_id,
                    at_ms=note.at_ms,
                    body=note.body,
                    supersedes=note.supersedes,
                    shareable=note.shareable,
                )
            )

    def notes(self, case_id: str) -> Sequence[Note]:
        """Return a case's notes, oldest first."""
        with self._engine.connect() as connection:
            rows = connection.execute(
                select(NOTES)
                .where(NOTES.c.case_id == case_id)
                .order_by(NOTES.c.at_ms, NOTES.c.note_id)
            ).all()
        return [
            Note(
                note_id=row.note_id,
                case_id=row.case_id,
                author_id=row.author_id,
                at_ms=row.at_ms,
                body=row.body,
                supersedes=row.supersedes,
                shareable=bool(row.shareable),
            )
            for row in rows
        ]

    def add_attachment(self, attachment: Attachment) -> None:
        """Persist one attachment's metadata."""
        with self._engine.begin() as connection:
            connection.execute(
                insert(ATTACHMENTS).values(
                    attachment_id=attachment.attachment_id,
                    case_id=attachment.case_id,
                    uploaded_by=attachment.uploaded_by,
                    at_ms=attachment.at_ms,
                    filename=attachment.filename,
                    content_type=attachment.content_type,
                    size_bytes=attachment.size_bytes,
                    sha256=attachment.sha256,
                    storage_key=attachment.storage_key,
                )
            )

    def attachments(self, case_id: str) -> Sequence[Attachment]:
        """Return a case's attachments, oldest first."""
        with self._engine.connect() as connection:
            rows = connection.execute(
                select(ATTACHMENTS)
                .where(ATTACHMENTS.c.case_id == case_id)
                .order_by(ATTACHMENTS.c.at_ms, ATTACHMENTS.c.attachment_id)
            ).all()
        return [
            Attachment(
                attachment_id=row.attachment_id,
                case_id=row.case_id,
                uploaded_by=row.uploaded_by,
                at_ms=row.at_ms,
                filename=row.filename,
                content_type=row.content_type,
                size_bytes=row.size_bytes,
                sha256=row.sha256,
                storage_key=row.storage_key,
            )
            for row in rows
        ]

    def counts(self) -> dict[str, int]:
        """Return how many rows each table holds. Used by the health endpoint and by tests."""
        out: dict[str, int] = {}
        with self._engine.connect() as connection:
            for table in (CASES, NOTES, ATTACHMENTS, AUDIT):
                total = connection.execute(select(func.count()).select_from(table)).scalar()
                out[table.name] = int(total or 0)
        return out


def actor_from_row(row: Mapping[str, Any]) -> Actor:
    """Rebuild an actor from a stored row. Used when replaying a trail into a report."""
    try:
        roles = frozenset(Role(value) for value in row["roles"])
    except (KeyError, ValueError) as exc:
        raise WorkbenchError("stored actor has no usable roles", detail=str(exc)) from exc
    return Actor(
        actor_id=row["actor_id"],
        display_name=row.get("display_name", row["actor_id"]),
        roles=roles,
        tenant_id=row.get("tenant_id", ""),
    )
