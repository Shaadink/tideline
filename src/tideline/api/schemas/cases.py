"""Request and response shapes for the workbench API (feature M7).

Pydantic at the boundary, as the standards require, and the models do real work rather than
restating the domain: they reject an empty rationale before a service call, bound a page size so
a client cannot ask for the whole table, and refuse an alert whose window ends before it starts.

Responses are deliberately **not** Pydantic models mirroring the domain. Every domain object
already has a ``to_row()`` that defines its published shape once, and a second description of the
same fields in this file would drift from it. What the routers return is those rows; what this
file defines is the input contract and the small envelopes around a list.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from tideline.common.timeutil import SENTINEL_END_MS
from tideline.detect.base import Severity
from tideline.workbench.four_eyes import MIN_RATIONALE_CHARS
from tideline.workbench.models import MAX_NOTE_CHARS, Outcome, Priority

#: The largest page the inbox will return. A client that wants everything can page.
MAX_PAGE: int = 200


class Strict(BaseModel):
    """Base model: unknown fields are an error, not a silent no-op."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class AlertIn(Strict):
    """One alert a case is opened from."""

    alert_id: Annotated[str, Field(min_length=1, max_length=128)]
    code: Annotated[str, Field(min_length=1, max_length=48)]
    vessel_key: Annotated[str, Field(min_length=3, max_length=64)]
    severity: Literal["INFO", "LOW", "MEDIUM", "HIGH"] = "MEDIUM"
    window_start_ms: Annotated[int, Field(ge=0, le=SENTINEL_END_MS)]
    window_end_ms: Annotated[int | None, Field(ge=0, le=SENTINEL_END_MS)] = None
    alert_version: Annotated[int, Field(ge=1)] = 1
    summary: Annotated[str, Field(max_length=2000)] = ""

    @field_validator("window_end_ms")
    @classmethod
    def _window_is_a_window(cls, value: int | None, info: Any) -> int | None:
        """Check the window does not end before it starts."""
        start = info.data.get("window_start_ms")
        if value is not None and start is not None and value < start:
            raise ValueError("window_end_ms is before window_start_ms")
        return value

    @property
    def severity_value(self) -> Severity:
        """The severity as the domain's enum."""
        return Severity[self.severity]


class OpenCaseIn(Strict):
    """Open a case on a hull from one or more alerts."""

    vessel_key: Annotated[str, Field(min_length=3, max_length=64)]
    alerts: Annotated[list[AlertIn], Field(min_length=1, max_length=50)]
    risk_score: Annotated[float | None, Field(ge=0, le=100)] = None
    risk_band: Annotated[str | None, Field(max_length=32)] = None
    labels: Annotated[list[str], Field(max_length=20)] = []


class AssignIn(Strict):
    """Assign a case to somebody."""

    assignee_id: Annotated[str, Field(min_length=1, max_length=128)]


class NoteIn(Strict):
    """Write a note. Notes are never edited; a correction names the note it supersedes."""

    body: Annotated[str, Field(min_length=1, max_length=MAX_NOTE_CHARS)]
    supersedes: Annotated[str | None, Field(max_length=64)] = None
    shareable: bool = False


class ReasonIn(Strict):
    """A reason, long enough to be one."""

    reason: Annotated[str, Field(min_length=MIN_RATIONALE_CHARS, max_length=4000)]


class ProposeIn(Strict):
    """Propose an outcome. It is not a decision until somebody else approves it."""

    outcome: Outcome
    rationale: Annotated[str, Field(min_length=MIN_RATIONALE_CHARS, max_length=4000)]


class ApproveIn(Strict):
    """Approve a waiting proposal."""

    note: Annotated[str, Field(max_length=4000)] = ""


class PriorityIn(Strict):
    """Override a case's priority by hand, with a reason."""

    priority: Priority
    reason: Annotated[str, Field(min_length=MIN_RATIONALE_CHARS, max_length=4000)]


class ResumeIn(Strict):
    """Restart a paused case."""

    note: Annotated[str, Field(max_length=4000)] = ""


class InboxQuery(Strict):
    """The inbox filter, as query parameters.

    Every dimension is named. There is no free-text search parameter: a query path that accepts
    arbitrary text is a query path somebody eventually interpolates.
    """

    state: Annotated[list[str], Field(max_length=8)] = []
    priority: Annotated[list[str], Field(max_length=4)] = []
    code: Annotated[list[str], Field(max_length=16)] = []
    band: Annotated[list[str], Field(max_length=8)] = []
    assignee_id: Annotated[str | None, Field(max_length=128)] = None
    unassigned: bool = False
    breached: bool = False
    at_risk: bool = False
    vessel_key: Annotated[str | None, Field(max_length=64)] = None
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=MAX_PAGE)] = 50
