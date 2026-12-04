"""Request shapes for the screening and monitoring API (feature M8).

The same rule as the workbench schemas: Pydantic on the way in, the domain's own ``to_row()`` on
the way out. What is worth saying about these particular models is what they refuse.

A screening subject may be given by IMO, by MMSI or by name, and **at least one must be there**:
an empty row is a data error to report, never a hull to report as clear. A name on its own is
accepted, because a customer screening a charter party often has nothing else, but the answer it
produces is a lead and says so.

A batch is bounded, a portfolio upload is bounded, and a webhook secret has a minimum length,
all checked here so a caller gets a 422 naming the field rather than a 500 from somewhere inside
the domain. The bounds themselves are the domain's constants, imported rather than restated:
two numbers that must agree should not be written twice.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tideline.api.webhooks_dispatcher import MIN_SECRET_BYTES, EventType
from tideline.common.timeutil import SENTINEL_END_MS
from tideline.screening.models import MAX_BATCH
from tideline.screening.portfolio import MAX_ENTRIES

#: The largest list of portfolios or subscriptions returned in one page.
MAX_PAGE: int = 200


class Strict(BaseModel):
    """Base model: unknown fields are an error, not a silent no-op."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class SubjectIn(Strict):
    """One hull to screen."""

    client_ref: Annotated[str, Field(max_length=128)] = ""
    imo: Annotated[int | None, Field(ge=1_000_000, le=9_999_999)] = None
    mmsi: Annotated[int | None, Field(ge=1, le=999_999_999)] = None
    name: Annotated[str | None, Field(max_length=200)] = None
    flag: Annotated[str | None, Field(max_length=64)] = None

    @model_validator(mode="after")
    def _identifies_something(self) -> SubjectIn:
        """Check the subject identifies a hull in some way.

        Raises:
            ValueError: if nothing identifying was supplied. Returning CLEAR for an empty row
                would be the single most dangerous answer this API could give.
        """
        if self.imo is None and self.mmsi is None and not (self.name or "").strip():
            raise ValueError("a subject needs an imo, an mmsi or a name")
        return self

    def as_row(self) -> dict[str, object]:
        """Return the mapping ``subject_from_row`` reads."""
        return {
            "client_ref": self.client_ref,
            "imo": self.imo,
            "mmsi": self.mmsi,
            "name": self.name,
            "flag": self.flag,
        }


class TimeTravel(Strict):
    """The two time axes every screening answer is given at.

    Both default to the request's own moment. Supplying them is how a customer reproduces an
    answer they were given last quarter, which is the question an auditor actually asks.
    """

    as_of_ms: Annotated[int | None, Field(ge=0, le=SENTINEL_END_MS)] = None
    known_at_ms: Annotated[int | None, Field(ge=0, le=SENTINEL_END_MS)] = None
    include_ownership: bool = True


class ScreenIn(TimeTravel):
    """Screen one hull."""

    subject: SubjectIn


class ScreenBatchIn(TimeTravel):
    """Screen up to :data:`MAX_BATCH` hulls in one request."""

    subjects: Annotated[list[SubjectIn], Field(min_length=1, max_length=MAX_BATCH)]


class PortfolioIn(Strict):
    """Create a watched fleet from hulls given inline."""

    name: Annotated[str, Field(min_length=1, max_length=200)]
    vessels: Annotated[list[SubjectIn], Field(min_length=1, max_length=MAX_ENTRIES)]
    webhook_url: Annotated[str, Field(max_length=2048)] = ""
    labels: Annotated[list[str], Field(max_length=32)] = Field(default_factory=list)


class UploadIn(Strict):
    """The fields that accompany an uploaded portfolio file."""

    name: Annotated[str, Field(min_length=1, max_length=200)]
    webhook_url: Annotated[str, Field(max_length=2048)] = ""


class RescreenIn(TimeTravel):
    """Rescreen a portfolio and report what changed."""

    #: Compute the answers without storing them, so a policy change can be tried against a real
    #: fleet before it starts consuming the changes it would report.
    dry_run: bool = False
    #: Deliver the resulting events to this tenant's active subscriptions.
    deliver: bool = False


class SubscriptionIn(Strict):
    """Where a customer's events go."""

    url: Annotated[str, Field(min_length=12, max_length=2048)]
    secret: Annotated[str, Field(min_length=MIN_SECRET_BYTES, max_length=512)]
    events: Annotated[list[EventType], Field(max_length=32)] = Field(default_factory=list)
    active: bool = True


class SiemExportIn(ScreenBatchIn):
    """Screen a batch and render the answers for a SIEM."""

    siem_format: Literal["ecs", "cef", "leef"] = "ecs"
    #: Wrap each line in RFC 5424 syslog framing, which is what a syslog listener expects.
    syslog: bool = False
