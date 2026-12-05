"""Retrieval tests for the analyst copilot (feature M12).

Tests verify:
1. Context is scoped to a single tenant (retriever requires tenant_id).
2. Alerts are sorted by severity then recency.
3. Citations carry source type, id, and title.
4. Entity data and notes are included with lower relevance.
5. Context is capped at MAX_CONTEXT_CHUNKS.
"""

from __future__ import annotations

import pytest

from tideline.copilot.retrieval import (
    MAX_CONTEXT_CHUNKS,
    Citation,
    RetrievedContext,
    TenantRetriever,
)


class TestCitation:
    def test_to_row(self) -> None:
        c = Citation(source_type="alert", source_id="a-1", title="Dark gap", ts_ms=1000)
        row = c.to_row()
        assert row["source_type"] == "alert"
        assert row["source_id"] == "a-1"
        assert row["ts_ms"] == 1000


class TestRetrievedContext:
    def test_to_row(self) -> None:
        c = Citation(source_type="alert", source_id="a-1", title="t")
        ctx = RetrievedContext(text="some text", citation=c, relevance=0.9)
        row = ctx.to_row()
        assert row["text"] == "some text"
        assert row["relevance"] == 0.9
        assert row["citation"]["source_type"] == "alert"


class TestTenantRetriever:
    def test_requires_tenant_id(self) -> None:
        with pytest.raises(ValueError, match="tenant_id"):
            TenantRetriever("")

    def test_tenant_id_property(self) -> None:
        r = TenantRetriever("alpha-bank")
        assert r.tenant_id == "alpha-bank"


class TestRetrieveForVessel:
    def setup_method(self) -> None:
        self.retriever = TenantRetriever("alpha-bank")
        self.alerts = [
            {"alert_id": "a-1", "code": "DARK_GAP", "severity": "HIGH", "event_ts_ms": 2000},
            {"alert_id": "a-2", "code": "SPOOF_JUMP", "severity": "CRITICAL", "event_ts_ms": 1000},
            {"alert_id": "a-3", "code": "LOITER", "severity": "LOW", "event_ts_ms": 3000},
        ]

    def test_returns_contexts_for_alerts(self) -> None:
        chunks = self.retriever.retrieve_for_vessel("imo:1234567", alerts=self.alerts)
        assert len(chunks) == 3

    def test_sorted_by_severity(self) -> None:
        chunks = self.retriever.retrieve_for_vessel("imo:1234567", alerts=self.alerts)
        types = [c.citation.source_id for c in chunks]
        assert types[0] == "a-2"  # CRITICAL first
        assert types[1] == "a-1"  # HIGH second
        assert types[2] == "a-3"  # LOW last

    def test_citations_carry_metadata(self) -> None:
        chunks = self.retriever.retrieve_for_vessel("imo:1234567", alerts=self.alerts)
        c = chunks[0].citation
        assert c.source_type == "alert"
        assert "SPOOF_JUMP" in c.title

    def test_includes_entity_data(self) -> None:
        entity = {"name": "NORDIC EMBER", "imo": 1234567, "flag": "PA"}
        chunks = self.retriever.retrieve_for_vessel(
            "imo:1234567", alerts=self.alerts, entity_data=entity,
        )
        entity_chunks = [c for c in chunks if c.citation.source_type == "entity"]
        assert len(entity_chunks) == 1
        assert entity_chunks[0].relevance == 0.8
        assert "NORDIC EMBER" in entity_chunks[0].text

    def test_includes_cases(self) -> None:
        cases = [{"case_id": "c-1", "state": "NEW", "created_at": 1000}]
        chunks = self.retriever.retrieve_for_vessel(
            "imo:1234567", alerts=self.alerts, cases=cases,
        )
        case_chunks = [c for c in chunks if c.citation.source_type == "case"]
        assert len(case_chunks) == 1
        assert case_chunks[0].relevance == 0.9

    def test_capped_at_max_chunks(self) -> None:
        many_alerts = [
            {"alert_id": f"a-{i}", "code": "DARK_GAP", "severity": "HIGH", "event_ts_ms": i}
            for i in range(30)
        ]
        chunks = self.retriever.retrieve_for_vessel("imo:1234567", alerts=many_alerts)
        assert len(chunks) == MAX_CONTEXT_CHUNKS

    def test_empty_alerts(self) -> None:
        chunks = self.retriever.retrieve_for_vessel("imo:1234567", alerts=[])
        assert chunks == []


class TestRetrieveForCase:
    def setup_method(self) -> None:
        self.retriever = TenantRetriever("alpha-bank")

    def test_case_comes_first(self) -> None:
        case = {"case_id": "c-1", "state": "IN_REVIEW", "created_at": 1000}
        alerts = [{"alert_id": "a-1", "code": "DARK_GAP", "severity": "HIGH", "event_ts_ms": 1000}]
        chunks = self.retriever.retrieve_for_case("c-1", case=case, alerts=alerts)
        assert chunks[0].citation.source_type == "case"
        assert chunks[0].citation.source_id == "c-1"

    def test_includes_notes(self) -> None:
        case = {"case_id": "c-1", "state": "NEW", "created_at": 1000}
        notes = [{"note_id": "n-1", "author": "alice", "text": "Suspicious", "ts_ms": 2000}]
        chunks = self.retriever.retrieve_for_case("c-1", case=case, alerts=[], notes=notes)
        note_chunks = [c for c in chunks if c.citation.source_type == "note"]
        assert len(note_chunks) == 1
        assert note_chunks[0].text == "Suspicious"
        assert note_chunks[0].relevance == 0.85

    def test_alert_detail_formatted(self) -> None:
        case = {"case_id": "c-1", "state": "NEW", "created_at": 1000}
        alerts = [
            {
                "alert_id": "a-1", "code": "DARK_GAP", "severity": "HIGH",
                "event_ts_ms": 1000, "detail": {"gap_hours": 6},
            }
        ]
        chunks = self.retriever.retrieve_for_case("c-1", case=case, alerts=alerts)
        alert_chunks = [c for c in chunks if c.citation.source_type == "alert"]
        assert "gap_hours" in alert_chunks[0].text
