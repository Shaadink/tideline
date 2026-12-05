"""Brief generation tests for the analyst copilot (feature M12).

Tests verify:
1. The stub generator returns deterministic briefs.
2. The real generator handles unreachable Ollama gracefully.
3. BriefRequest validation rejects empty tenant/vessel.
4. The prompt builder includes all context with citations.
5. BriefResponse carries error state correctly.
"""

from __future__ import annotations

import pytest

from tideline.copilot.briefs import (
    BriefGenerator,
    BriefRequest,
    BriefResponse,
    StubBriefGenerator,
    build_prompt,
)
from tideline.copilot.retrieval import Citation, RetrievedContext


def _context(n: int = 2) -> list[RetrievedContext]:
    return [
        RetrievedContext(
            text=f"Alert {i}: DARK_GAP on vessel",
            citation=Citation(
                source_type="alert", source_id=f"a-{i}", title=f"Alert {i}",
            ),
        )
        for i in range(n)
    ]


class TestBriefRequest:
    def test_requires_tenant_id(self) -> None:
        with pytest.raises(ValueError, match="tenant_id"):
            BriefRequest(tenant_id="", vessel_key="imo:1", context=[])

    def test_requires_vessel_key(self) -> None:
        with pytest.raises(ValueError, match="vessel_key"):
            BriefRequest(tenant_id="t1", vessel_key="", context=[])

    def test_valid_request(self) -> None:
        req = BriefRequest(
            tenant_id="alpha-bank", vessel_key="imo:1234567", context=_context(),
        )
        assert req.tenant_id == "alpha-bank"
        assert req.vessel_key == "imo:1234567"


class TestBriefResponse:
    def test_ok_when_no_error(self) -> None:
        resp = BriefResponse(
            text="brief", citations=(), model="stub",
            tenant_id="t1", vessel_key="v1",
        )
        assert resp.ok is True

    def test_not_ok_when_error(self) -> None:
        resp = BriefResponse(
            text="", citations=(), model="stub",
            tenant_id="t1", vessel_key="v1",
            error="Ollama unavailable",
        )
        assert resp.ok is False

    def test_to_row(self) -> None:
        c = Citation(source_type="alert", source_id="a-1", title="t")
        resp = BriefResponse(
            text="brief text", citations=(c,), model="stub",
            tenant_id="t1", vessel_key="v1",
        )
        row = resp.to_row()
        assert row["text"] == "brief text"
        assert len(row["citations"]) == 1
        assert row["model"] == "stub"


class TestBuildPrompt:
    def test_includes_vessel_key(self) -> None:
        req = BriefRequest(
            tenant_id="t1", vessel_key="imo:1234567", context=_context(),
        )
        prompt = build_prompt(req)
        assert "imo:1234567" in prompt

    def test_includes_context_with_citations(self) -> None:
        req = BriefRequest(
            tenant_id="t1", vessel_key="imo:1234567", context=_context(3),
        )
        prompt = build_prompt(req)
        assert "(alert:a-0)" in prompt
        assert "(alert:a-1)" in prompt
        assert "(alert:a-2)" in prompt

    def test_includes_question(self) -> None:
        req = BriefRequest(
            tenant_id="t1", vessel_key="imo:1234567",
            context=_context(), question="Is this vessel sanctioned?",
        )
        prompt = build_prompt(req)
        assert "Is this vessel sanctioned?" in prompt

    def test_no_question(self) -> None:
        req = BriefRequest(
            tenant_id="t1", vessel_key="imo:1234567", context=_context(),
        )
        prompt = build_prompt(req)
        assert "investigator asks" not in prompt


class TestStubBriefGenerator:
    def test_returns_deterministic_brief(self) -> None:
        gen = StubBriefGenerator()
        req = BriefRequest(
            tenant_id="alpha-bank", vessel_key="imo:1234567", context=_context(3),
        )
        resp = gen.generate(req)
        assert resp.ok is True
        assert "imo:1234567" in resp.text
        assert "3 alert(s)" in resp.text
        assert resp.model == "stub"
        assert len(resp.citations) == 3

    def test_healthy(self) -> None:
        gen = StubBriefGenerator()
        assert gen.healthy() is True


class TestBriefGeneratorUnreachable:
    def test_unreachable_returns_error(self) -> None:
        gen = BriefGenerator(base_url="http://127.0.0.1:1", timeout=0.1)
        req = BriefRequest(
            tenant_id="alpha-bank", vessel_key="imo:1234567", context=_context(),
        )
        resp = gen.generate(req)
        assert resp.ok is False
        assert "Ollama unavailable" in resp.error
        assert len(resp.citations) == 2

    def test_unhealthy(self) -> None:
        gen = BriefGenerator(base_url="http://127.0.0.1:1", timeout=0.1)
        assert gen.healthy() is False


class TestBriefGeneratorModel:
    def test_model_property(self) -> None:
        gen = BriefGenerator(model="llama3.2:3b")
        assert gen.model == "llama3.2:3b"
