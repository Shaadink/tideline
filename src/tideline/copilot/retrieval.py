"""Tenant-scoped retrieval for the analyst copilot (feature M12).

The copilot retrieves alerts, cases, and entity data scoped to the requesting tenant.
Every piece of context carries a citation (source, id, timestamp) so the generated brief
can reference it and the analyst can verify.

Architecture rule 8: no ML or LLM in the streaming hot path. The copilot is async-only,
invoked by the analyst from the workbench, never from the detection pipeline.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final


@dataclass(frozen=True, slots=True)
class Citation:
    """A reference to a source document the copilot used."""

    source_type: str
    source_id: str
    title: str
    ts_ms: int = 0

    def to_row(self) -> dict[str, Any]:
        """Return as a serialisable dict."""
        return {
            "source_type": self.source_type,
            "source_id": self.source_id,
            "title": self.title,
            "ts_ms": self.ts_ms,
        }


@dataclass(frozen=True, slots=True)
class RetrievedContext:
    """A chunk of context with its citation."""

    text: str
    citation: Citation
    relevance: float = 1.0

    def to_row(self) -> dict[str, Any]:
        """Return as a serialisable dict."""
        return {
            "text": self.text,
            "citation": self.citation.to_row(),
            "relevance": self.relevance,
        }


#: Maximum context chunks per brief to stay within model context limits.
MAX_CONTEXT_CHUNKS: Final[int] = 20

#: Severity ordering for retrieval priority.
SEVERITY_PRIORITY: Final[dict[str, int]] = {
    "CRITICAL": 0,
    "HIGH": 1,
    "MEDIUM": 2,
    "LOW": 3,
    "INFO": 4,
}


class TenantRetriever:
    """Retrieves context scoped to a single tenant.

    Takes alerts, cases and entity data from the workbench source and formats them as
    cited context chunks for the copilot prompt.
    """

    __slots__ = ("_tenant_id",)

    def __init__(self, tenant_id: str) -> None:
        if not tenant_id:
            raise ValueError("retrieval requires a tenant_id")
        self._tenant_id = tenant_id

    @property
    def tenant_id(self) -> str:
        """The tenant this retriever is scoped to."""
        return self._tenant_id

    def retrieve_for_vessel(
        self,
        vessel_key: str,
        *,
        alerts: list[dict[str, Any]],
        cases: list[dict[str, Any]] | None = None,
        entity_data: dict[str, Any] | None = None,
    ) -> list[RetrievedContext]:
        """Gather context for a vessel, sorted by severity then recency."""
        chunks: list[RetrievedContext] = []

        for alert in _sort_alerts(alerts):
            citation = Citation(
                source_type="alert",
                source_id=str(alert.get("alert_id", "")),
                title=f"{alert.get('code', 'UNKNOWN')} on {vessel_key}",
                ts_ms=int(alert.get("event_ts_ms", 0)),
            )
            text = _format_alert(alert, vessel_key)
            chunks.append(RetrievedContext(text=text, citation=citation))

        if cases:
            for case in cases:
                citation = Citation(
                    source_type="case",
                    source_id=str(case.get("case_id", "")),
                    title=f"Case {case.get('case_id', '')} ({case.get('state', '')})",
                    ts_ms=int(case.get("created_at", 0)),
                )
                text = _format_case(case)
                chunks.append(RetrievedContext(text=text, citation=citation, relevance=0.9))

        if entity_data:
            citation = Citation(
                source_type="entity",
                source_id=vessel_key,
                title=f"Entity profile for {vessel_key}",
            )
            text = _format_entity(entity_data, vessel_key)
            chunks.append(RetrievedContext(text=text, citation=citation, relevance=0.8))

        return chunks[:MAX_CONTEXT_CHUNKS]

    def retrieve_for_case(
        self,
        case_id: str,
        *,
        case: dict[str, Any],
        alerts: list[dict[str, Any]],
        notes: list[dict[str, Any]] | None = None,
    ) -> list[RetrievedContext]:
        """Gather context for a case investigation."""
        chunks: list[RetrievedContext] = []

        case_citation = Citation(
            source_type="case",
            source_id=case_id,
            title=f"Case {case_id} ({case.get('state', '')})",
            ts_ms=int(case.get("created_at", 0)),
        )
        chunks.append(
            RetrievedContext(
                text=_format_case(case),
                citation=case_citation,
            )
        )

        for alert in _sort_alerts(alerts):
            citation = Citation(
                source_type="alert",
                source_id=str(alert.get("alert_id", "")),
                title=f"{alert.get('code', '')} alert",
                ts_ms=int(alert.get("event_ts_ms", 0)),
            )
            chunks.append(RetrievedContext(text=_format_alert(alert), citation=citation))

        if notes:
            for note in notes:
                citation = Citation(
                    source_type="note",
                    source_id=str(note.get("note_id", "")),
                    title=f"Note by {note.get('author', 'unknown')}",
                    ts_ms=int(note.get("ts_ms", 0)),
                )
                chunks.append(
                    RetrievedContext(
                        text=str(note.get("text", "")),
                        citation=citation,
                        relevance=0.85,
                    )
                )

        return chunks[:MAX_CONTEXT_CHUNKS]


def _sort_alerts(alerts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort alerts by severity (highest first), then by recency."""
    return sorted(
        alerts,
        key=lambda a: (
            SEVERITY_PRIORITY.get(str(a.get("severity", "INFO")), 99),
            -int(a.get("event_ts_ms", 0)),
        ),
    )


def _format_alert(alert: dict[str, Any], vessel_key: str = "") -> str:
    """Format an alert as a readable context string."""
    code = alert.get("code", "UNKNOWN")
    severity = alert.get("severity", "UNKNOWN")
    ts = alert.get("event_ts_ms", 0)
    detail = alert.get("detail", {})
    vessel = vessel_key or alert.get("vessel_key", "unknown")
    parts = [f"Alert {code} (severity: {severity}) on vessel {vessel} at {ts}ms."]
    if isinstance(detail, dict):
        for key, val in detail.items():
            parts.append(f"  {key}: {val}")
    return "\n".join(parts)


def _format_case(case: dict[str, Any]) -> str:
    """Format a case as a readable context string."""
    parts = [
        f"Case {case.get('case_id', '?')} — state: {case.get('state', '?')}, "
        f"created: {case.get('created_at', '?')}ms."
    ]
    payload = case.get("payload", {})
    if isinstance(payload, dict):
        if "vessel_key" in payload:
            parts.append(f"  Vessel: {payload['vessel_key']}")
        if "alert_codes" in payload:
            parts.append(f"  Alert codes: {payload['alert_codes']}")
    return "\n".join(parts)


def _format_entity(data: dict[str, Any], vessel_key: str) -> str:
    """Format entity data as a readable context string."""
    parts = [f"Entity profile for {vessel_key}:"]
    for key in ("name", "imo", "mmsi", "flag", "type", "owner", "operator"):
        if key in data:
            parts.append(f"  {key}: {data[key]}")
    return "\n".join(parts)
