"""The human-readable half of an evidence pack (feature M9).

A pack carries the same evidence twice: once as JSON, for anything that will process it, and once
as a PDF, for the person who has to read it. They are generated from one set of values, in one
pass, so they cannot disagree - a PDF that said something the JSON did not would be the single
most damaging defect this feature could have.

The PDF is **byte-identical for identical evidence**. ReportLab stamps a creation date and a
document id into every file by default, which would make two packs of the same evidence differ
and make "reproducible" a word rather than a property; ``rl_config.invariant`` turns both off,
and the setting is applied around the render rather than globally so nothing else in the process
inherits it.

What the document says is as much a decision as how it is built. It opens with what the pack is
about and what it does **not** cover, names every policy version behind the numbers, labels
anything fitted to generated labels as advisory, and prints the manifest digest and the key id on
the last page so a reader holding a printout can ask for the file and check it.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any, Final

from reportlab import rl_config
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    KeepTogether,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from tideline.common.errors import TidelineError
from tideline.common.timeutil import iso

#: Page geometry. A4 because the readers are European regulators and insurers.
PAGE_SIZE: Final[tuple[float, float]] = A4
MARGIN: Final[float] = 18 * mm

#: The line every pack's report carries about what a clear answer means.
SCOPE_NOTE: Final[str] = (
    "This report states what TIDELINE held at the moment named above, on the lists and feeds "
    "named below. It is not a legal opinion and it is not a statement that no other authority "
    "has designated this subject."
)


class ReportError(TidelineError):
    """The report could not be rendered."""

    code = "report_error"


@dataclass(frozen=True, slots=True)
class ReportSection:
    """One section of the report: a heading, some prose, and an optional table."""

    title: str
    body: str = ""
    #: Column headings, then rows. Empty means prose only.
    columns: Sequence[str] = field(default_factory=tuple)
    rows: Sequence[Sequence[str]] = field(default_factory=tuple)
    #: Printed under the table in smaller type: what the table does not say.
    footnote: str = ""

    def to_row(self) -> dict[str, Any]:
        """Return the row form, so the JSON half of the pack carries the same sections."""
        return {
            "title": self.title,
            "body": self.body,
            "columns": list(self.columns),
            "rows": [list(row) for row in self.rows],
            "footnote": self.footnote,
        }


@contextlib.contextmanager
def _invariant() -> Iterator[None]:
    """Render without a creation date or a random document id, then put the setting back."""
    previous = rl_config.invariant
    rl_config.invariant = 1
    try:
        yield
    finally:
        rl_config.invariant = previous


def _styles() -> Mapping[str, ParagraphStyle]:
    """Return the paragraph styles the report uses."""
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle(
            "TidelineTitle",
            parent=base["Title"],
            fontName="Helvetica-Bold",
            fontSize=18,
            leading=22,
            alignment=TA_LEFT,
            spaceAfter=4,
        ),
        "subtitle": ParagraphStyle(
            "TidelineSubtitle",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=10,
            leading=14,
            textColor=colors.HexColor("#444444"),
            spaceAfter=10,
        ),
        "heading": ParagraphStyle(
            "TidelineHeading",
            parent=base["Heading2"],
            fontName="Helvetica-Bold",
            fontSize=12.5,
            leading=16,
            spaceBefore=12,
            spaceAfter=4,
        ),
        "body": ParagraphStyle(
            "TidelineBody",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=9.5,
            leading=13.5,
            spaceAfter=6,
        ),
        "small": ParagraphStyle(
            "TidelineSmall",
            parent=base["Normal"],
            fontName="Helvetica-Oblique",
            fontSize=8,
            leading=11,
            textColor=colors.HexColor("#555555"),
            spaceAfter=6,
        ),
        "mono": ParagraphStyle(
            "TidelineMono",
            parent=base["Normal"],
            fontName="Courier",
            fontSize=8,
            leading=11,
        ),
    }


def _table(columns: Sequence[str], rows: Sequence[Sequence[str]], styles: Any) -> Table:
    """Return a table with the product's own styling, wrapping long cells.

    Cells are paragraphs rather than strings so a vessel name or an explanation wraps instead of
    running off the page: a report that silently truncates its evidence is worse than one that
    runs to a second page.
    """
    header = [Paragraph(f"<b>{_escape(name)}</b>", styles["body"]) for name in columns]
    body = [[Paragraph(_escape(str(cell)), styles["body"]) for cell in row] for row in rows]
    table = Table([header, *body], repeatRows=1, hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef2f6")),
                ("LINEBELOW", (0, 0), (-1, 0), 0.6, colors.HexColor("#9fb3c8")),
                ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#d4dde5")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    return table


def _escape(text: str) -> str:
    """Escape the three characters ReportLab's mini-markup would otherwise read as tags."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_report(
    *,
    title: str,
    subject_kind: str,
    subject_key: str,
    tenant_id: str,
    as_of_ms: int,
    known_at_ms: int,
    generated_at_ms: int,
    generated_by: str,
    sections: Sequence[ReportSection],
    caveats: Sequence[str] = (),
    provenance: Mapping[str, Any] | None = None,
    manifest_digest: str = "",
    key_id: str = "",
) -> bytes:
    """Render the report PDF.

    Raises:
        ReportError: if there is nothing to report. An empty pack with a confident cover page is
            how a reader is misled by a document that is technically accurate.
    """
    if not sections:
        raise ReportError("a report with no sections would state nothing", subject=subject_key)
    styles = _styles()
    story: list[Any] = [
        Paragraph(_escape(title), styles["title"]),
        Paragraph(
            f"{_escape(subject_kind.title())} {_escape(subject_key)} &mdash; "
            f"as at {iso(as_of_ms)}, as believed at {iso(known_at_ms)}",
            styles["subtitle"],
        ),
        Paragraph(SCOPE_NOTE, styles["small"]),
    ]
    for section in sections:
        block: list[Any] = [Paragraph(_escape(section.title), styles["heading"])]
        if section.body:
            block.append(Paragraph(_escape(section.body), styles["body"]))
        if section.columns and section.rows:
            block.append(_table(section.columns, section.rows, styles))
        elif section.columns:
            block.append(
                Paragraph(
                    "Nothing recorded for this section at the moment asked about. "
                    "Absence of a record is not evidence that nothing happened.",
                    styles["small"],
                )
            )
        if section.footnote:
            block.append(Spacer(1, 3))
            block.append(Paragraph(_escape(section.footnote), styles["small"]))
        story.append(KeepTogether(block) if len(block) <= 3 else block[0])
        if not isinstance(story[-1], KeepTogether):
            story.extend(block[1:])
    story.append(PageBreak())
    story.append(Paragraph("What this pack does not cover", styles["heading"]))
    if caveats:
        for caveat in caveats:
            story.append(Paragraph(f"&bull; {_escape(caveat)}", styles["body"]))
    else:  # pragma: no cover - every pack carries at least the scope caveat
        story.append(Paragraph("No caveats were recorded.", styles["body"]))

    story.append(Paragraph("How this pack was produced", styles["heading"]))
    rows = [
        [key.replace("_", " "), str(value)] for key, value in sorted((provenance or {}).items())
    ]
    story.append(_table(["field", "value"], rows or [["provenance", "not recorded"]], styles))

    story.append(Paragraph("How to check this pack", styles["heading"]))
    story.append(
        Paragraph(
            "Recompute the sha256 of every file and compare it with manifest.json; recompute the "
            "sha256 of manifest.json and compare it with the digest below; then verify "
            "signature.json with the public key it carries. The steps are written out in "
            "HOW_TO_VERIFY.md inside this pack.",
            styles["body"],
        )
    )
    story.append(
        _table(
            ["field", "value"],
            [
                ["manifest sha256", manifest_digest or "not signed"],
                ["signing key id", key_id or "not signed"],
                ["generated by", generated_by],
                ["generated at", iso(generated_at_ms)],
                ["tenant", tenant_id],
            ],
            styles,
        )
    )

    buffer = BytesIO()
    with _invariant():
        document = SimpleDocTemplate(
            buffer,
            pagesize=PAGE_SIZE,
            leftMargin=MARGIN,
            rightMargin=MARGIN,
            topMargin=MARGIN,
            bottomMargin=MARGIN,
            title=title,
            author="TIDELINE",
            subject=f"Evidence pack for {subject_kind} {subject_key}",
            creator="TIDELINE",
        )
        document.build(story)
    return buffer.getvalue()
