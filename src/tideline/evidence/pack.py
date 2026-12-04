"""Building and checking an evidence pack (feature M9).

A pack is a zip a customer can hand to somebody who does not trust them, containing the same
evidence twice - JSON for machines, PDF for people - a manifest listing every file with its
sha256, a detached signature over that manifest's digest, and written instructions for checking
all of it without TIDELINE's help.

Four properties are the feature, and each is a test:

**Reproducible.** The same evidence built twice produces byte-identical zip bytes: fixed entry
timestamps, sorted names, a PDF rendered with ReportLab's invariant mode, canonical JSON
everywhere. Without this, "signed" only means "signed once".

**Licence-enforcing.** Rows go through :func:`filter_for_export` for the pack's export class, and
what was withheld is *counted in the pack* by source. An export that silently drops rows is as
dishonest as one that leaks them (architecture rule 10).

**Honest about absence.** A section with no rows says that nothing was recorded and that absence
of a record is not evidence that nothing happened. A pack that omitted the empty section would
read as though the question had never been asked.

**Self-checking.** :func:`verify_pack` reads a pack back from bytes and reports, separately: files
that do not match the manifest, a manifest whose digest is not the one signed, and a signature
that does not verify. They are different failures and a verifier needs to know which one they
have.

One structural decision worth naming: **nothing inside a pack states the manifest digest**. The
manifest covers the report and the instructions, so a digest printed in either of them could
only be a digest of a manifest over a different file - the circularity that makes so many signed
documents fail to verify. The report prints the pack id and the key id; the instructions tell a
reader to take the digest from ``signature.json`` and recompute it themselves, which is what a
verifier must do anyway.
"""

from __future__ import annotations

import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from io import BytesIO
from typing import Any, Final

import orjson
import structlog

from tideline.common.errors import TidelineError
from tideline.common.hashing import canonical_json, sha256_hex
from tideline.common.licences import (
    ExportClass,
    attribution_for,
    export_rejections,
    filter_for_export,
    may_export,
    share_alike_sources,
)
from tideline.common.timeutil import iso
from tideline.detect.base import Finding
from tideline.evidence.manifest import (
    MANIFEST_NAME,
    SIGNATURE_NAME,
    Manifest,
    Provenance,
    entry_for,
    manifest_for,
    manifest_from_row,
    verify_files,
)
from tideline.evidence.report import ReportSection, render_report
from tideline.evidence.sign import EvidenceSigner, Signature, SigningError, verify
from tideline.reference.sanctions.models import SanctionsAssertion
from tideline.scoring.composite import RiskScore
from tideline.screening.models import ScreeningResult
from tideline.workbench.cases import CaseView

LOG = structlog.get_logger(__name__)

#: Paths inside a pack. Fixed, because the verification instructions name them.
EVIDENCE_NAME: Final[str] = "evidence.json"
REPORT_NAME: Final[str] = "report.pdf"
INSTRUCTIONS_NAME: Final[str] = "HOW_TO_VERIFY.md"

#: The timestamp every zip entry carries. A pack is identified by its manifest digest, not by
#: when its zip was written, and a real clock in the entry headers would make two packs of the
#: same evidence differ byte for byte. 1980 is the earliest a zip can express.
ZIP_EPOCH: Final[tuple[int, int, int, int, int, int]] = (1980, 1, 1, 0, 0, 0)

#: The scope caveat every pack carries, whatever its subject.
SCOPE_CAVEAT: Final[str] = (
    "This pack reflects the lists and feeds TIDELINE held at the system time stated. A subject "
    "not matched here may be designated on a list TIDELINE does not hold, or under a spelling "
    "that was not matched."
)

#: What stands where a person's name or words were withheld.
WITHHELD: Final[str] = "(withheld)"

#: The case fields a customer-facing pack may carry as they are.
CUSTOMER_CASE_FIELDS: Final[tuple[str, ...]] = (
    "case_id",
    "tenant_id",
    "vessel_key",
    "state",
    "priority",
    "opened_at_ms",
    "opened_at",
    "first_touch_ms",
    "risk_score",
    "risk_band",
    "codes",
    "alert_ids",
    "alerts",
    "paused_ms",
    "reopened_count",
    "closed_at_ms",
)

#: What a pack says about anything fitted to generated labels.
SYNTHETIC_CAVEAT: Final[str] = (
    "Parts of this pack are marked SYNTHETIC: they were produced from generated data or from a "
    "model fitted to generated labels. They are advisory and are not observations."
)


class PackError(TidelineError):
    """A pack could not be built."""

    code = "pack_error"


class SubjectKind(StrEnum):
    """What a pack is about."""

    VESSEL = "vessel"
    VOYAGE = "voyage"
    CASE = "case"


class Audience(StrEnum):
    """Who the pack is for, which decides the export class and what is withheld."""

    #: For the tenant's own investigators. Everything the tenant may see.
    INTERNAL = "INTERNAL"
    #: For a regulator or an auditor: the evidence and the full audit trail.
    REGULATOR = "REGULATOR"
    #: For a customer to hold or pass on: no internal case notes, actors by role.
    CUSTOMER = "CUSTOMER"

    @property
    def export_class(self) -> ExportClass:
        """Which licence export class this audience falls under."""
        if self is Audience.CUSTOMER:
            return ExportClass.CUSTOMER_BULK
        return ExportClass.EVIDENCE_PACK

    @property
    def includes_internal_notes(self) -> bool:
        """True when the pack may carry the investigators' own notes.

        A customer-facing pack does not: a note written by one bank's analyst about a client is
        not the sort of thing to put in a file that will be forwarded.
        """
        return self is not Audience.CUSTOMER

    @property
    def names_actors(self) -> bool:
        """True when individual actor ids may appear rather than being withheld."""
        return self is not Audience.CUSTOMER


@dataclass(frozen=True, slots=True)
class VoyageWindow:
    """The stretch of time a voyage pack is about, on one hull."""

    vessel_key: str
    start_ms: int
    end_ms: int

    def __post_init__(self) -> None:
        """Check the window is a window.

        Raises:
            PackError: if it ends before it starts, or names no hull.
        """
        if not self.vessel_key.strip():
            raise PackError("a voyage must name a hull")
        if self.end_ms < self.start_ms:
            raise PackError(
                "a voyage window cannot end before it starts",
                start_ms=self.start_ms,
                end_ms=self.end_ms,
            )

    @property
    def key(self) -> str:
        """The deterministic subject key of this voyage."""
        return f"{self.vessel_key}@{self.start_ms}-{self.end_ms}"


@dataclass(frozen=True, slots=True)
class EvidenceContent:
    """Everything a pack is built from. Domain objects, not pre-rendered rows."""

    subject_kind: SubjectKind
    subject_key: str
    tenant_id: str
    as_of_ms: int
    known_at_ms: int
    findings: Sequence[Finding] = field(default_factory=tuple)
    score: RiskScore | None = None
    screenings: Sequence[ScreeningResult] = field(default_factory=tuple)
    designations: Sequence[SanctionsAssertion] = field(default_factory=tuple)
    case: CaseView | None = None
    #: The feeds the findings were derived from. A detection is computed from many positions,
    #: often from more than one receiver, so it has no single source of its own and cannot be
    #: licence-filtered row by row the way a designation can. What governs it is the feeds behind
    #: it, so the caller names them and the pack enforces their terms as a group.
    derived_from: Sequence[str] = field(default_factory=tuple)
    #: Required for a voyage pack and meaningless for any other.
    window: VoyageWindow | None = None
    #: Extra caveats the caller knows about that the domain does not.
    caveats: Sequence[str] = field(default_factory=tuple)
    provenance: Provenance = field(default_factory=Provenance)

    def __post_init__(self) -> None:
        """Check there is something to put in a pack.

        A score on its own is deliberately not enough. The composite produces a score for any
        hull, including one nobody has ever observed, so a pack carrying only a score would let
        a hull with no record at all look like one that was examined and found unremarkable.
        Evidence means a finding, a designation, a screening answer or a case; the score is a
        summary of evidence, not evidence.

        Raises:
            PackError: if no evidence was supplied. A signed pack containing none is worse than
                no pack: it carries the authority of a signature over nothing.
        """
        if not self.subject_key.strip():
            raise PackError("a pack must say what it is about")
        if (self.subject_kind is SubjectKind.VOYAGE) != (self.window is not None):
            raise PackError(
                "a voyage pack needs a time window, and only a voyage pack has one",
                subject=self.subject_key,
                kind=self.subject_kind.value,
            )
        if not any((self.findings, self.screenings, self.designations, self.case)):
            raise PackError(
                "there is no evidence to pack for this subject",
                subject=self.subject_key,
                hint="a pack needs at least one finding, designation, screening answer or case",
            )


@dataclass(frozen=True, slots=True)
class WithheldRows:
    """What a licence kept out of a pack, by source."""

    counts: Mapping[str, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        """How many rows were withheld in all."""
        return sum(self.counts.values())

    def to_row(self) -> dict[str, Any]:
        """Return the row form carried in the pack."""
        return {"total": self.total, "by_source": dict(sorted(self.counts.items()))}


@dataclass(frozen=True, slots=True)
class EvidencePack:
    """A built pack: its bytes, and everything needed to talk about it."""

    pack_id: str
    manifest: Manifest
    signature: Signature
    zip_bytes: bytes
    files: Mapping[str, bytes]
    withheld: WithheldRows = field(default_factory=WithheldRows)

    @property
    def digest(self) -> str:
        """The manifest digest: what was signed, and how a pack is referred to."""
        return self.manifest.digest()

    @property
    def size_bytes(self) -> int:
        """How large the zip is."""
        return len(self.zip_bytes)

    @property
    def filename(self) -> str:
        """The name the pack downloads as."""
        return f"{self.pack_id}.tideline-evidence.zip"

    def to_row(self) -> dict[str, Any]:
        """Return the row form the API returns beside the download."""
        return {
            "pack_id": self.pack_id,
            "subject": {"kind": self.manifest.subject_kind, "key": self.manifest.subject_key},
            "tenant_id": self.manifest.tenant_id,
            "as_of_ms": self.manifest.as_of_ms,
            "as_of": iso(self.manifest.as_of_ms),
            "known_at_ms": self.manifest.known_at_ms,
            "known_at": iso(self.manifest.known_at_ms),
            "generated_at_ms": self.manifest.generated_at_ms,
            "generated_at": iso(self.manifest.generated_at_ms),
            "generated_by": self.manifest.generated_by,
            "manifest_digest": self.digest,
            "signature": {
                "key_id": self.signature.key_id,
                "algorithm": self.signature.algorithm,
                "profile": self.signature.profile,
            },
            "files": [item.to_row() for item in self.manifest.ordered_files],
            "size_bytes": self.size_bytes,
            "filename": self.filename,
            "withheld": self.withheld.to_row(),
            "caveats": list(self.manifest.caveats),
        }


def pack_id_for(*, evidence: Mapping[str, Any], title: str) -> str:
    """Return a pack id addressed by what is in the pack.

    The id is a digest of the whole evidence document - subject, both time axes, audience, feeds,
    who generated it and when, and every row - plus the report title. Identical inputs give the
    same id and the same bytes; anything that would change the bytes changes the id. An id derived
    from the question alone let a REGULATOR build overwrite a CUSTOMER pack under the id the
    customer had already been given.
    """
    material = canonical_json({"evidence": dict(evidence), "title": title})
    return f"pack_{sha256_hex(material)[:24]}"


def _rows_for_export(
    rows: Sequence[Mapping[str, Any]], export_class: ExportClass
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Return the rows a licence permits in this export, and a count of what it withheld."""
    permitted = [dict(row) for row in filter_for_export(rows, export_class)]
    return permitted, export_rejections(rows, export_class)


def _sources_in(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """Return every source named in these rows."""
    return sorted({str(row["source"]) for row in rows if isinstance(row.get("source"), str)})


def _score_section(score: RiskScore) -> ReportSection:
    """Return the risk-score section."""
    return ReportSection(
        title="Risk score",
        body=(
            f"{score.score:.1f} of 100, band {score.band}, under policy {score.model_version}. "
            "Every contribution below is a weighted, shaped observation; they reconcile to the "
            "score exactly."
        ),
        columns=["factor", "observed", "weight", "contribution"],
        rows=[
            [
                item.feature,
                "unknown" if item.observed is None else f"{item.observed:g}",
                f"{item.weight:g}",
                f"{item.points:.2f}",
            ]
            for item in score.contributions
        ],
        footnote=(
            "Unknown features contribute a neutral share rather than zero: a hull nobody "
            "inspected is not a hull that was inspected and found clean. Unknown here: "
            + (", ".join(score.unknown_features) or "none")
        ),
    )


def _sections(
    content: EvidenceContent,
    *,
    audience: Audience,
    findings: Sequence[Mapping[str, Any]],
    designations: Sequence[Mapping[str, Any]],
) -> list[ReportSection]:
    """Return the report's sections, in the order a reader needs them."""
    sections: list[ReportSection] = []

    if content.score is not None:
        sections.append(_score_section(content.score))

    sections.append(
        ReportSection(
            title="Behavioural findings",
            body=(
                "Detections raised by versioned rules over AIS positions. Each names the rule "
                "version that raised it and the window it covers."
            ),
            columns=["code", "severity", "window", "rule", "why"],
            rows=[
                [
                    str(row.get("code", "")),
                    str(row.get("severity", "")),
                    f"{row.get('window_start', '')} to {row.get('window_end') or 'open'}",
                    str(row.get("rule_version", "")),
                    "; ".join(
                        f"{factor.get('name')}={factor.get('observed')}"
                        for factor in row.get("factors", ())
                    ),
                ]
                for row in findings
            ],
            footnote=(
                "A finding is a behaviour, not a conclusion. Data-quality findings are "
                "deliberately not treated as suspicious behaviour."
            ),
        )
    )

    sections.append(
        ReportSection(
            title="Sanctions designations",
            body=(
                "Designations in force at the valid time stated, as believed at the system time "
                "stated. Intervals are half-open: one that ended at exactly that moment is not "
                "in force."
            ),
            columns=["list", "programme", "measure", "subject", "in force from"],
            rows=[
                [
                    str(row.get("list_id", "")),
                    str(row.get("programme", "")),
                    str(row.get("measure", "")),
                    str(row.get("subject_name", "")),
                    str(row.get("valid_from", "")),
                ]
                for row in designations
            ],
            footnote=(
                "A direct designation names this hull. An inferred link is a lead about an owner "
                "and is reported as such, never counted as a designation."
            ),
        )
    )

    if content.screenings:
        sections.append(
            ReportSection(
                title="Screening answers",
                body=(
                    "What TIDELINE answered about this subject, with the policy version and both "
                    "time axes behind each answer."
                ),
                columns=["decision", "as at", "believed at", "policy", "explanation"],
                rows=[
                    [
                        item.decision.value,
                        iso(item.as_of_ms),
                        iso(item.known_at_ms),
                        item.policy,
                        item.explanation,
                    ]
                    for item in content.screenings
                ],
                footnote=(
                    "INSUFFICIENT_DATA is not CLEAR: it means the subject could not be identified "
                    "well enough to screen."
                ),
            )
        )

    if content.case is not None:
        case = content.case
        sections.append(
            ReportSection(
                title="Case and decision",
                body=(
                    f"Case {case.case.case_id} on {case.case.vessel_key}, state "
                    f"{case.case.state.value}. A disposition needs two different people: one to "
                    "propose it, one to approve it."
                ),
                columns=["when", "action", "actor", "detail"],
                rows=[
                    [
                        iso(entry.at_ms),
                        entry.action.value,
                        entry.actor_id if audience.names_actors else WITHHELD,
                        _detail_line(entry.detail) if audience.names_actors else WITHHELD,
                    ]
                    for entry in case.audit
                ],
                footnote=(
                    f"The audit trail is hash-chained over {len(case.audit)} entries and verified "
                    f"as {'intact' if case.audit_verdict.intact else 'BROKEN'} when this pack was "
                    "built. This is tamper evidence, not tamper proofing."
                ),
            )
        )
        if audience.includes_internal_notes and case.notes:
            sections.append(
                ReportSection(
                    title="Investigator notes",
                    body="Appended, never edited: a superseded note stays in the record.",
                    columns=["when", "author", "note"],
                    rows=[
                        [
                            iso(note.at_ms),
                            note.author_id if audience.names_actors else "(author withheld)",
                            note.body,
                        ]
                        for note in case.notes
                    ],
                )
            )

    return sections


def _detail_line(detail: Mapping[str, Any]) -> str:
    """Return an audit entry's detail as one readable line.

    Rendered rather than dumped as JSON, because this column is read by somebody who has never
    seen the product and a brace-heavy blob reads as though something is being hidden.
    """
    return "; ".join(f"{key}={value}" for key, value in sorted(detail.items()) if value != "")


def instructions_text(*, pack_id: str, signature: Signature, files: Sequence[str]) -> str:
    """Return the written verification instructions carried inside the pack.

    Written out in full, with commands, because a verifier who has to ask us how to check a pack
    is a verifier who is still trusting us. The manifest digest is deliberately **not** quoted
    here: this file is itself covered by the manifest, so any digest printed in it could only be
    the digest of a different manifest. A verifier takes it from ``signature.json`` and
    recomputes it, which is the check itself.
    """
    listed = "\n".join(f"- `{name}`" for name in sorted(files))
    return f"""# How to verify this evidence pack

Pack id: `{pack_id}`
Signing key id: `{signature.key_id}`
Signature algorithm: `{signature.algorithm}`, profile `{signature.profile}`

This pack can be checked without TIDELINE and without network access. Three steps, in order.

Files in this pack:

{listed}

## 1. Every file is the file the manifest describes

`{MANIFEST_NAME}` lists each file with its size and its sha256. Recompute them:

```bash
sha256sum {EVIDENCE_NAME} {REPORT_NAME} {INSTRUCTIONS_NAME}
```

and compare with the `files` array in `{MANIFEST_NAME}`. A mismatch means the contents were
altered after signing.

## 2. The manifest is the manifest that was signed

```bash
sha256sum {MANIFEST_NAME}
```

That digest must equal the `signed_digest` field of `{SIGNATURE_NAME}`. If step 1 passed and this
does not, a file was added to or removed from the pack.

## 3. The signature verifies under the key in the pack

`{SIGNATURE_NAME}` carries the public key in PEM. The signed bytes are the profile and the
digest, joined by one newline:

```
{signature.profile}
<manifest sha256, lowercase hex>
```

With Python:

```python
import hashlib, json
from cryptography.hazmat.primitives.serialization import load_pem_public_key

signature = json.load(open("{SIGNATURE_NAME}"))
manifest = open("{MANIFEST_NAME}", "rb").read()
digest = hashlib.sha256(manifest).hexdigest()
assert digest == signature["signed_digest"], "the manifest is not the one that was signed"

key = load_pem_public_key(signature["public_key_pem"].encode())
key.verify(
    bytes.fromhex(signature["signature"]),
    f"{{signature['profile']}}\\n{{digest}}".encode(),
)
print("signature OK")
```

An exception from `verify` means the signature is not ours, or the digest was altered. Only the
line `signature OK` is a pass.

## What a verified pack does and does not prove

It proves that these exact files were signed by the holder of key `{signature.key_id}`, and that
nothing in them has changed since. It does **not** prove that the underlying lists were complete,
that the subject is not designated on a list TIDELINE does not hold, or that any model output in
the pack is more than advisory. The pack's own `caveats` say what it does not cover; read them.
"""


def zip_bytes_for(files: Mapping[str, bytes]) -> bytes:
    """Return a deterministic zip of *files*.

    Entry order is sorted and every entry carries a fixed timestamp, so two packs built from the
    same evidence are byte-identical. A zip whose bytes changed on every build would make the
    word "reproducible" in the sales material false.
    """
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name in sorted(files):
            info = zipfile.ZipInfo(filename=name, date_time=ZIP_EPOCH)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            info.create_system = 3  # unix, so an entry does not vary by build host
            archive.writestr(info, files[name])
    return buffer.getvalue()


def _caveats_for(
    content: EvidenceContent,
    *,
    withheld: WithheldRows,
    sources: Sequence[str],
    forbidden: Sequence[str] = (),
) -> list[str]:
    """Return everything this pack must say it does not cover."""
    caveats: list[str] = [SCOPE_CAVEAT, *content.caveats]
    if content.score is not None and content.score.unknown_features:
        caveats.append(
            "Some scoring inputs were unknown and contributed a neutral share rather than zero: "
            + ", ".join(content.score.unknown_features)
        )
    if content.provenance.synthetic_components:
        caveats.append(SYNTHETIC_CAVEAT)
    if withheld.total:
        caveats.append(
            f"{withheld.total} row(s) were withheld because their source licence does not permit "
            "this kind of export; the counts by source are in evidence.json under 'withheld'."
        )
    if forbidden:
        caveats.append(
            "Detections derived from these feeds were withheld in full, because a feed that "
            "forbids this kind of export forbids it for everything computed from it: "
            + ", ".join(forbidden)
        )
    share_alike = share_alike_sources(sources)
    if share_alike:
        caveats.append(
            "Some sources impose share-alike terms ("
            + ", ".join(share_alike)
            + "). Onward redistribution of a derived database must be under the same licence."
        )
    if content.case is not None and not content.case.audit_verdict.intact:
        caveats.append(
            "The audit chain for the case in this pack did NOT verify when the pack was built. "
            "Treat the case history as unproven."
        )
    return caveats


def _case_document(case: CaseView, *, audience: Audience) -> dict[str, Any]:
    """Return the case as it goes into the JSON half of the pack, for this audience.

    The customer form is built from a list of what may be said, not by deleting what may not:
    a field added to the case later is withheld until somebody decides otherwise. Names, notes,
    rationales, reasons, labels and attachment names are all investigators' own words.
    """
    full = case.to_row()
    audit_digest = sha256_hex(
        canonical_json(
            {
                "entries": len(case.audit),
                "head": case.audit[-1].entry_hash if case.audit else "",
            }
        )
    )
    if audience is not Audience.CUSTOMER:
        return {**full, "audit_digest": audit_digest}
    row: dict[str, Any] = {key: full.get(key) for key in CUSTOMER_CASE_FIELDS}
    proposal, decision = case.case.proposal, case.case.decision
    row["proposal"] = (
        None if proposal is None else {"outcome": proposal.outcome.value, "at_ms": proposal.at_ms}
    )
    row["decision"] = (
        None
        if decision is None
        else {
            "outcome": decision.outcome.value,
            "adverse": decision.outcome.is_adverse,
            "approved_at_ms": decision.approved_at_ms,
            "approved_at": iso(decision.approved_at_ms),
        }
    )
    row["notes"] = []
    row["notes_withheld"] = len(case.notes)
    row["attachments"] = []
    row["attachments_withheld"] = len(case.attachments)
    row["audit"] = [
        {
            "seq": entry.seq,
            "at_ms": entry.at_ms,
            "at": iso(entry.at_ms),
            "action": entry.action.value,
            "actor_id": WITHHELD,
        }
        for entry in case.audit
    ]
    row["audit_intact"] = case.audit_verdict.intact
    row["audit_digest"] = audit_digest
    return row


def build_pack(
    content: EvidenceContent,
    *,
    signer: EvidenceSigner,
    generated_at_ms: int,
    generated_by: str,
    audience: Audience = Audience.REGULATOR,
    title: str | None = None,
) -> EvidencePack:
    """Build and sign an evidence pack.

    Raises:
        PackError: if the licences leave nothing that may be exported. That is a refusal rather
            than an empty pack, because a pack emptied by a licence filter and signed anyway
            would look identical to a pack about a hull with a clean record.
    """
    export_class = audience.export_class
    forbidden_feeds = [
        feed for feed in sorted(set(content.derived_from)) if not may_export(feed, export_class)
    ]
    findings = [] if forbidden_feeds else [item.to_row() for item in content.findings]
    withheld_findings = (
        {feed: len(content.findings) for feed in forbidden_feeds} if forbidden_feeds else {}
    )
    designations, withheld_designations = _rows_for_export(
        [item.to_row() for item in content.designations], export_class
    )
    withheld = WithheldRows(
        counts={
            source: withheld_findings.get(source, 0) + withheld_designations.get(source, 0)
            for source in set(withheld_findings) | set(withheld_designations)
        }
    )
    offered_rows = bool(content.findings or content.designations)
    nothing_left = not findings and not designations and content.score is None
    if offered_rows and nothing_left and not content.screenings and content.case is None:
        raise PackError(
            "every row for this subject is withheld by its licence",
            subject=content.subject_key,
            audience=audience.value,
            withheld=withheld.to_row(),
        )

    # Parenthesised deliberately: ``-`` binds tighter than ``|``, so without them a forbidden
    # feed would be subtracted from the designations and then unioned straight back in.
    sources = sorted(
        (set(content.derived_from) | set(_sources_in(designations))) - set(forbidden_feeds)
    )
    caveats = _caveats_for(content, withheld=withheld, sources=sources, forbidden=forbidden_feeds)
    sections = _sections(content, audience=audience, findings=findings, designations=designations)
    # A customer pack does not say which person released it, anywhere.
    released_by = generated_by if audience.names_actors else WITHHELD
    heading = (
        title or f"TIDELINE evidence pack - {content.subject_kind.value} {content.subject_key}"
    )

    evidence_document: dict[str, Any] = {
        "audience": audience.value,
        "export_class": export_class.value,
        "subject": {"kind": content.subject_kind.value, "key": content.subject_key},
        "tenant_id": content.tenant_id,
        "as_of_ms": content.as_of_ms,
        "as_of": iso(content.as_of_ms),
        "known_at_ms": content.known_at_ms,
        "known_at": iso(content.known_at_ms),
        "generated_at_ms": generated_at_ms,
        "generated_at": iso(generated_at_ms),
        "generated_by": released_by,
        "window": None
        if content.window is None
        else {
            "vessel_key": content.window.vessel_key,
            "start_ms": content.window.start_ms,
            "start": iso(content.window.start_ms),
            "end_ms": content.window.end_ms,
            "end": iso(content.window.end_ms),
        },
        "provenance": content.provenance.to_row(),
        "caveats": caveats,
        "attributions": attribution_for(sources),
        "sources": sources,
        "derived_from": sorted(set(content.derived_from)),
        "withheld": withheld.to_row(),
        "score": None if content.score is None else content.score.to_row(),
        "findings": findings,
        "designations": designations,
        "screenings": [item.to_row() for item in content.screenings],
        "case": None if content.case is None else _case_document(content.case, audience=audience),
        "sections": [item.to_row() for item in sections],
    }
    pack_id = pack_id_for(evidence=evidence_document, title=heading)
    evidence_document["pack_id"] = pack_id
    evidence_bytes = canonical_json(evidence_document)
    report_bytes = render_report(
        title=heading,
        subject_kind=content.subject_kind.value,
        subject_key=content.subject_key,
        tenant_id=content.tenant_id,
        as_of_ms=content.as_of_ms,
        known_at_ms=content.known_at_ms,
        generated_at_ms=generated_at_ms,
        generated_by=released_by,
        sections=sections,
        caveats=caveats,
        provenance=content.provenance.to_row(),
        manifest_digest=f"see {SIGNATURE_NAME} and recompute from {MANIFEST_NAME}",
        key_id=signer.key_id,
    )

    # The instructions name the key and the file list, neither of which depends on the manifest,
    # so they can be covered by it. Signing happens once, over the manifest of all three files.
    provisional = Signature(
        key_id=signer.key_id,
        algorithm=signer.to_row()["algorithm"],
        profile=signer.to_row()["profile"],
        signed_digest="0" * 64,
        signature_hex="",
        public_key_pem=signer.to_row()["public_key_pem"],
    )
    instructions = instructions_text(
        pack_id=pack_id,
        signature=provisional,
        files=[EVIDENCE_NAME, REPORT_NAME, INSTRUCTIONS_NAME, MANIFEST_NAME, SIGNATURE_NAME],
    ).encode("utf-8")

    entries = [
        entry_for(
            EVIDENCE_NAME,
            evidence_bytes,
            media_type="application/json",
            description="The same evidence as the report, for machines. Canonical JSON.",
        ),
        entry_for(
            REPORT_NAME,
            report_bytes,
            media_type="application/pdf",
            description="The report a person reads, generated from the same values.",
        ),
        entry_for(
            INSTRUCTIONS_NAME,
            instructions,
            media_type="text/markdown",
            description="How to check this pack without TIDELINE.",
        ),
    ]
    manifest = manifest_for(
        pack_id=pack_id,
        subject_kind=content.subject_kind.value,
        subject_key=content.subject_key,
        tenant_id=content.tenant_id,
        as_of_ms=content.as_of_ms,
        known_at_ms=content.known_at_ms,
        generated_at_ms=generated_at_ms,
        generated_by=released_by,
        files=entries,
        provenance=content.provenance,
        caveats=caveats,
    )
    signature = signer.sign(manifest.digest())
    files: dict[str, bytes] = {
        EVIDENCE_NAME: evidence_bytes,
        REPORT_NAME: report_bytes,
        INSTRUCTIONS_NAME: instructions,
        MANIFEST_NAME: manifest.to_bytes(),
        SIGNATURE_NAME: canonical_json(signature.to_row()),
    }

    LOG.info(
        "evidence_pack_built",
        pack_id=pack_id,
        subject=content.subject_key,
        audience=audience.value,
        files=len(files),
        withheld=withheld.total,
        manifest_digest=manifest.digest(),
        key_id=signature.key_id,
    )
    return EvidencePack(
        pack_id=pack_id,
        manifest=manifest,
        signature=signature,
        zip_bytes=zip_bytes_for(files),
        files=files,
        withheld=withheld,
    )


@dataclass(frozen=True, slots=True)
class VerificationReport:
    """What checking a pack found."""

    pack_id: str
    files_ok: bool
    manifest_ok: bool
    signature_ok: bool
    problems: tuple[str, ...] = ()
    manifest_digest: str = ""
    key_id: str = ""

    @property
    def verified(self) -> bool:
        """True only when all three checks passed."""
        return self.files_ok and self.manifest_ok and self.signature_ok

    def to_row(self) -> dict[str, Any]:
        """Return the row form the API returns."""
        return {
            "pack_id": self.pack_id,
            "verified": self.verified,
            "files_ok": self.files_ok,
            "manifest_ok": self.manifest_ok,
            "signature_ok": self.signature_ok,
            "manifest_digest": self.manifest_digest,
            "key_id": self.key_id,
            "problems": list(self.problems),
        }


def read_pack(zip_bytes: bytes) -> dict[str, bytes]:
    """Return a pack's files from its zip bytes.

    Raises:
        PackError: if the bytes are not a readable zip.
    """
    try:
        with zipfile.ZipFile(BytesIO(zip_bytes)) as archive:
            return {name: archive.read(name) for name in sorted(archive.namelist())}
    except (zipfile.BadZipFile, OSError) as exc:
        raise PackError("this is not a readable evidence pack", detail=str(exc)) from exc


def verify_pack(zip_bytes: bytes) -> VerificationReport:
    """Check a pack the way a recipient would, and report each failure separately.

    The three checks are reported apart because they mean different things: files that do not
    match their digests means the contents were altered; a manifest digest that is not the signed
    one means the file list was changed; a signature that does not verify means the pack did not
    come from the key it claims to.
    """
    files = read_pack(zip_bytes)
    missing = [name for name in (MANIFEST_NAME, SIGNATURE_NAME) if name not in files]
    if missing:
        return VerificationReport(
            pack_id="",
            files_ok=False,
            manifest_ok=False,
            signature_ok=False,
            problems=tuple(f"{name}: missing from the pack" for name in missing),
        )

    problems: list[str] = []
    manifest_bytes = files[MANIFEST_NAME]
    try:
        manifest = manifest_from_row(orjson.loads(manifest_bytes))
        signature = Signature.from_row(orjson.loads(files[SIGNATURE_NAME]))
    except (orjson.JSONDecodeError, TidelineError) as exc:
        return VerificationReport(
            pack_id="",
            files_ok=False,
            manifest_ok=False,
            signature_ok=False,
            problems=(str(exc).split(" (")[0],),
        )

    contents = {
        name: body for name, body in files.items() if name not in (MANIFEST_NAME, SIGNATURE_NAME)
    }
    file_problems = verify_files(manifest, contents)
    problems.extend(file_problems)

    computed = sha256_hex(manifest_bytes)
    rebuilt = manifest.digest()
    if computed != rebuilt:
        problems.append(
            "manifest.json does not serialise to the canonical form its digest was taken over"
        )
    if computed != signature.signed_digest:
        problems.append("the signature is over a different manifest than the one in this pack")
    manifest_ok = computed == rebuilt == signature.signed_digest

    signature_ok = False
    try:
        signature_ok = verify(signature, digest_hex=computed)
    except SigningError as exc:
        problems.append(str(exc).split(" (")[0])

    return VerificationReport(
        pack_id=manifest.pack_id,
        files_ok=not file_problems,
        manifest_ok=manifest_ok,
        signature_ok=signature_ok,
        problems=tuple(problems),
        manifest_digest=computed,
        key_id=signature.key_id,
    )
