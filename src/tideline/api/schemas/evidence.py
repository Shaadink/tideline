"""Request shapes for the evidence endpoints (feature M9).

Short, because a pack is assembled from what the product already knows rather than from what a
caller sends. What a caller chooses is the subject, the moment, and who the pack is for - and the
last of those is the only field here that changes what ends up in the file, so it is explicit
rather than inferred from the caller's role.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tideline.common.timeutil import SENTINEL_END_MS


class Strict(BaseModel):
    """Base model: unknown fields are an error, not a silent no-op."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class PackIn(Strict):
    """Build a pack about a hull or a case."""

    subject_kind: Literal["vessel", "voyage", "case"] = "vessel"
    subject_key: Annotated[str, Field(min_length=3, max_length=128)]
    #: Who the pack is for. A customer pack withholds internal notes and actor ids, and falls
    #: under a stricter licence export class, so the same evidence can produce two different
    #: files - which is why this is stated rather than guessed.
    audience: Literal["INTERNAL", "REGULATOR", "CUSTOMER"] = "REGULATOR"
    as_of_ms: Annotated[int | None, Field(ge=0, le=SENTINEL_END_MS)] = None
    known_at_ms: Annotated[int | None, Field(ge=0, le=SENTINEL_END_MS)] = None
    #: The feeds the detections were derived from, when the caller knows better than the
    #: deployment's default. Licence terms are enforced against these.
    derived_from: Annotated[list[str], Field(max_length=16)] = Field(default_factory=list)
    title: Annotated[str, Field(max_length=200)] = ""
    #: A voyage's window. ``subject_key`` is then the hull.
    window_start_ms: Annotated[int | None, Field(ge=0, le=SENTINEL_END_MS)] = None
    window_end_ms: Annotated[int | None, Field(ge=0, le=SENTINEL_END_MS)] = None

    @model_validator(mode="after")
    def _window_matches_kind(self) -> PackIn:
        """Check a voyage has a whole window, in order, and nothing else has one.

        Raises:
            ValueError: if the window is missing, partial, reversed or not wanted.
        """
        given = (self.window_start_ms, self.window_end_ms)
        if self.subject_kind != "voyage":
            if given != (None, None):
                raise ValueError("only a voyage pack takes window_start_ms and window_end_ms")
            return self
        start, end = given
        if start is None or end is None:
            raise ValueError("a voyage pack needs window_start_ms and window_end_ms")
        if end < start:
            raise ValueError("window_end_ms is before window_start_ms")
        if self.as_of_ms is not None:
            raise ValueError("a voyage is as at the end of its window; do not send as_of_ms")
        return self
