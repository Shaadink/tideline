"""Async incident brief generation via Ollama (feature M12).

The copilot generates incident briefs from retrieved context. It uses a local model
through Ollama's HTTP API so no data leaves the deployment. If Ollama is unreachable,
the brief fails gracefully with an explanation rather than blocking the analyst.

Architecture rule 8: this is async, never in the streaming hot path.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Final

import httpx

from tideline.copilot.retrieval import Citation, RetrievedContext

logger = logging.getLogger(__name__)

#: Default Ollama endpoint.
DEFAULT_OLLAMA_URL: Final[str] = "http://localhost:11434"

#: Default model for briefs. Small enough to run on a laptop, good enough for summaries.
DEFAULT_MODEL: Final[str] = "llama3.2:3b"

#: Maximum tokens in the generated brief.
MAX_TOKENS: Final[int] = 1024


@dataclass(frozen=True, slots=True)
class BriefRequest:
    """A request for an incident brief."""

    tenant_id: str
    vessel_key: str
    context: list[RetrievedContext]
    question: str = ""

    def __post_init__(self) -> None:
        if not self.tenant_id:
            raise ValueError("brief requires a tenant_id")
        if not self.vessel_key:
            raise ValueError("brief requires a vessel_key")


@dataclass(frozen=True, slots=True)
class BriefResponse:
    """A generated incident brief with citations."""

    text: str
    citations: tuple[Citation, ...]
    model: str
    tenant_id: str
    vessel_key: str
    error: str = ""

    @property
    def ok(self) -> bool:
        """True when the brief was generated without error."""
        return not self.error

    def to_row(self) -> dict[str, Any]:
        """Return the response as a serialisable dict."""
        return {
            "text": self.text,
            "citations": [c.to_row() for c in self.citations],
            "model": self.model,
            "tenant_id": self.tenant_id,
            "vessel_key": self.vessel_key,
            "error": self.error,
        }


SYSTEM_PROMPT: Final[str] = """\
You are a maritime compliance analyst assistant. You help investigators understand \
vessel risk alerts and sanctions screening results. Be factual, concise, and always \
reference the specific alerts and evidence you are summarising. Never speculate beyond \
what the data shows. If information is missing, say so explicitly.

Format your brief with:
1. A one-sentence summary of the situation.
2. Key findings from the alerts, numbered.
3. Any patterns or connections between alerts.
4. Recommended next steps for the investigator.

Cite sources using [source_type:source_id] notation."""


def build_prompt(request: BriefRequest) -> str:
    """Build the user prompt from retrieved context and an optional question."""
    parts = [f"Generate an incident brief for vessel {request.vessel_key}.\n"]

    if request.question:
        parts.append(f"The investigator asks: {request.question}\n")

    parts.append("Context (each item has a citation):\n")
    for i, ctx in enumerate(request.context, 1):
        cite = ctx.citation
        parts.append(
            f"[{i}] ({cite.source_type}:{cite.source_id}) {ctx.text}\n"
        )

    return "\n".join(parts)


class BriefGenerator:
    """Generates incident briefs via Ollama."""

    __slots__ = ("_base_url", "_model", "_timeout")

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_OLLAMA_URL,
        model: str = DEFAULT_MODEL,
        timeout: float = 60.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._timeout = timeout

    @property
    def model(self) -> str:
        """The Ollama model name."""
        return self._model

    def generate(self, request: BriefRequest) -> BriefResponse:
        """Generate an incident brief synchronously.

        Returns a BriefResponse with error set if Ollama is unreachable.
        """
        citations = tuple(ctx.citation for ctx in request.context)
        prompt = build_prompt(request)

        try:
            resp = httpx.post(
                f"{self._base_url}/api/generate",
                json={
                    "model": self._model,
                    "system": SYSTEM_PROMPT,
                    "prompt": prompt,
                    "stream": False,
                    "options": {"num_predict": MAX_TOKENS},
                },
                timeout=self._timeout,
            )
            resp.raise_for_status()
            body = resp.json()
            text = str(body.get("response", ""))
            return BriefResponse(
                text=text,
                citations=citations,
                model=self._model,
                tenant_id=request.tenant_id,
                vessel_key=request.vessel_key,
            )
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            logger.warning("Ollama brief generation failed: %s", exc)
            return BriefResponse(
                text="",
                citations=citations,
                model=self._model,
                tenant_id=request.tenant_id,
                vessel_key=request.vessel_key,
                error=f"Ollama unavailable: {type(exc).__name__}",
            )

    def healthy(self) -> bool:
        """Return True if Ollama is reachable."""
        try:
            resp = httpx.get(f"{self._base_url}/api/tags", timeout=2.0)
            return resp.status_code == 200
        except httpx.HTTPError:
            return False


class StubBriefGenerator(BriefGenerator):
    """A brief generator that returns deterministic results for tests."""

    def __init__(self) -> None:
        super().__init__(base_url="http://stub:11434", model="stub")

    def generate(self, request: BriefRequest) -> BriefResponse:
        """Return a deterministic brief from the context."""
        citations = tuple(ctx.citation for ctx in request.context)
        n_alerts = sum(1 for c in citations if c.source_type == "alert")
        text = (
            f"Incident brief for {request.vessel_key}: "
            f"{n_alerts} alert(s) reviewed. "
            f"This is a stub brief for testing."
        )
        return BriefResponse(
            text=text,
            citations=citations,
            model="stub",
            tenant_id=request.tenant_id,
            vessel_key=request.vessel_key,
        )

    def healthy(self) -> bool:
        """Stub is always healthy."""
        return True
