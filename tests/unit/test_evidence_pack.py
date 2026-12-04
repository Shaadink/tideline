"""Module 16: the evidence pack, and the four promises it makes (feature M9).

A pack is handed to somebody who has no reason to trust the person handing it over. That sets the
bar for these tests.

**Reproducible.** The same evidence built twice must produce byte-identical zip bytes. Fixed entry
timestamps, sorted names, canonical JSON, a PDF rendered in ReportLab's invariant mode, and
Ed25519's deterministic signatures. Without this, "signed and reproducible" is one word too many.

**Licence-enforcing.** A source whose licence forbids this kind of export is kept out, and the
count of what was withheld is *in the pack*, by source. An export that silently drops rows is as
dishonest as one that leaks them.

**Honest about absence.** A hull with no findings gets a findings section that says nothing was
recorded and that absence of a record is not evidence that nothing happened. The dangerous pack is
the one that reads clean because a question was never asked.

**Self-checking.** The pack carries written instructions, and `verify_pack` reproduces what a
recipient would do - including the three failures told apart: contents altered, file list altered,
signature not ours.
"""

from __future__ import annotations

import zipfile
from io import BytesIO
from typing import Any

import orjson
import pytest

from tideline.common.hashing import sha256_hex
from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import MS_PER_DAY, SENTINEL_END_MS, ManualClock, from_epoch_ms
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.evidence.assemble import content_for_vessel, content_for_voyage
from tideline.evidence.manifest import (
    MANIFEST_NAME,
    SIGNATURE_NAME,
    ManifestError,
    Provenance,
    entry_for,
    manifest_for,
    manifest_from_row,
    verify_files,
)
from tideline.evidence.pack import (
    EVIDENCE_NAME,
    INSTRUCTIONS_NAME,
    REPORT_NAME,
    Audience,
    EvidenceContent,
    PackError,
    SubjectKind,
    VoyageWindow,
    build_pack,
    read_pack,
    verify_pack,
    zip_bytes_for,
)
from tideline.evidence.sign import EvidenceSigner, generate_key
from tideline.evidence.store import InMemoryPackStore
from tideline.reference.sanctions.models import (
    ListId,
    Measure,
    SanctionsAssertion,
    SubjectType,
)
from tideline.scoring.composite import CompositeScorer
from tideline.scoring.features import VesselObservation, build_features
from tideline.screening.models import Subject
from tideline.screening.screen import Screener
from tideline.workbench.cases import CaseService
from tideline.workbench.models import Actor, CaseAlert, Outcome, Role
from tideline.workbench.source import MemorySource

pytestmark = pytest.mark.unit

NOW_MS = 1_796_000_000_000
TENANT = "tenant-nordea"
HULL = "imo:9074729"
GENERATED_BY = "ana"

#: A feed whose licence permits a regulator pack but forbids bulk delivery to a customer: AISHub
#: membership requires contributing a feed and forbids onward redistribution.
FORBIDDEN_SOURCE = "aishub"


@pytest.fixture
def signer() -> EvidenceSigner:
    """A signer whose key exists only for this test."""
    return EvidenceSigner(generate_key())


def finding(
    *,
    code: DetectionCode = DetectionCode.DARK_GAP,
    days_ago: float = 3.0,
    severity: Severity = Severity.HIGH,
) -> Finding:
    """One detection, as the detectors publish it."""
    start = NOW_MS - int(days_ago * MS_PER_DAY)
    return Finding(
        code=code,
        vessel_key=HULL,
        window_start_ms=start,
        window_end_ms=start + 11 * 3_600_000,
        rule_version="detect/1",
        severity=severity,
        factors=(Factor(name="gap_hours", observed=11.0, threshold=2.0, unit="h"),),
    )


def designation(*, subject_key: str = "uk:SYN0001") -> SanctionsAssertion:
    """One designation in force."""
    return SanctionsAssertion(
        assertion_id=sha256_hex(subject_key.encode())[:32],
        list_id=ListId.UK_SANCTIONS,
        snapshot_hash="a" * 64,
        subject_key=subject_key,
        subject_type=SubjectType.VESSEL,
        subject_name="NORDIC EMBER",
        imo=9074729,
        programme="RUS",
        measure=Measure.VESSEL_BLOCKING,
        valid_from_ms=NOW_MS - 30 * MS_PER_DAY,
        valid_to_ms=SENTINEL_END_MS,
        system_from_ms=NOW_MS - 30 * MS_PER_DAY,
        system_to_ms=SENTINEL_END_MS,
        source="uk_sanctions",
        source_fidelity=SourceFidelity.OFFICIAL_REGISTER,
        licence="ogl-3.0",
    )


def a_score() -> object:
    """A real composite score, with its real breakdown."""
    vector = build_features(
        VesselObservation(
            vessel_key=HULL,
            as_of_ms=NOW_MS,
            known_at_ms=NOW_MS,
            findings=(finding(),),
            designations=(designation(),),
        )
    )
    return CompositeScorer().score(vector)


def a_screening() -> object:
    """A real screening answer about this hull."""
    return Screener([designation()]).screen(
        Subject(imo=9074729, name="NORDIC EMBER", client_ref="LOAN-1"),
        as_of_ms=NOW_MS,
        known_at_ms=NOW_MS,
    )


def a_case() -> object:
    """A real case with a note and an audited history."""
    service = CaseService(clock=ManualClock(from_epoch_ms(NOW_MS)))
    analyst = Actor(
        actor_id="ana", display_name="Ana Ruiz", roles=frozenset({Role.ANALYST}), tenant_id=TENANT
    )
    case = service.open_case(
        analyst,
        vessel_key=HULL,
        alerts=(
            CaseAlert(
                alert_id="alert-1",
                code="DARK_GAP",
                vessel_key=HULL,
                severity=Severity.HIGH,
                window_start_ms=NOW_MS - 11 * 3_600_000,
                window_end_ms=NOW_MS,
                summary="11 hours with no positions in a risk corridor",
            ),
        ),
    )
    service.add_note(
        analyst, case.case_id, body="no berth record exists for the port call this gap would cover"
    )
    return service.view(analyst, case.case_id)


def a_decided_case() -> object:
    """A case taken through both steps by two distinctively named people."""
    clock = ManualClock(from_epoch_ms(NOW_MS))
    service = CaseService(clock=clock)
    analyst = Actor(
        actor_id="analyst-zorro",
        display_name="Z",
        roles=frozenset({Role.ANALYST}),
        tenant_id=TENANT,
    )
    approver = Actor(
        actor_id="approver-quill",
        display_name="Q",
        roles=frozenset({Role.APPROVER}),
        tenant_id=TENANT,
    )
    case = service.open_case(
        analyst,
        vessel_key=HULL,
        alerts=(
            CaseAlert(
                alert_id="alert-1",
                code="DARK_GAP",
                vessel_key=HULL,
                severity=Severity.HIGH,
                window_start_ms=NOW_MS - 3_600_000,
                window_end_ms=NOW_MS,
            ),
        ),
    )
    service.assign(analyst, case.case_id, assignee_id="analyst-zorro")
    service.add_note(analyst, case.case_id, body="the berth ledger has no such call")
    service.propose(
        analyst,
        case.case_id,
        outcome=Outcome.FALSE_POSITIVE,
        rationale="the berth ledger confirms the vessel was alongside",
    )
    service.approve(approver, case.case_id, note="checked the berth ledger")
    return service.view(analyst, case.case_id)


def content(**overrides: object) -> EvidenceContent:
    """A pack's content with sensible defaults."""
    base: dict[str, object] = {
        "subject_kind": SubjectKind.VESSEL,
        "subject_key": HULL,
        "tenant_id": TENANT,
        "as_of_ms": NOW_MS,
        "known_at_ms": NOW_MS,
        "findings": (finding(),),
        "designations": (designation(),),
        "derived_from": ("digitraffic",),
        "provenance": Provenance(
            rule_version="detect/1", scoring_policy="composite/1", screening_policy="screen/1"
        ),
    }
    base.update(overrides)
    return EvidenceContent(**base)  # type: ignore[arg-type]


def build(signer: EvidenceSigner, **overrides: object) -> object:
    """Build a pack from the default content."""
    audience = overrides.pop("audience", Audience.REGULATOR)
    return build_pack(
        content(**overrides),
        signer=signer,
        generated_at_ms=NOW_MS,
        generated_by=GENERATED_BY,
        audience=audience,  # type: ignore[arg-type]
    )


class TestTheManifest:
    """The hinge: one digest that stands for every file."""

    def test_the_digest_does_not_depend_on_the_order_files_were_added(self) -> None:
        first = manifest_for(
            pack_id="p",
            subject_kind="vessel",
            subject_key=HULL,
            tenant_id=TENANT,
            as_of_ms=NOW_MS,
            known_at_ms=NOW_MS,
            generated_at_ms=NOW_MS,
            generated_by=GENERATED_BY,
            files=[entry_for("a.json", b"a"), entry_for("b.json", b"b")],
        )
        reversed_order = manifest_for(
            pack_id="p",
            subject_kind="vessel",
            subject_key=HULL,
            tenant_id=TENANT,
            as_of_ms=NOW_MS,
            known_at_ms=NOW_MS,
            generated_at_ms=NOW_MS,
            generated_by=GENERATED_BY,
            files=[entry_for("b.json", b"b"), entry_for("a.json", b"a")],
        )
        assert first.digest() == reversed_order.digest()

    def test_a_manifest_with_no_files_is_refused(self) -> None:
        with pytest.raises(ManifestError, match="no files"):
            manifest_for(
                pack_id="p",
                subject_kind="vessel",
                subject_key=HULL,
                tenant_id=TENANT,
                as_of_ms=NOW_MS,
                known_at_ms=NOW_MS,
                generated_at_ms=NOW_MS,
                generated_by=GENERATED_BY,
                files=[],
            )

    def test_two_files_claiming_one_path_are_refused(self) -> None:
        # Otherwise the digest is ambiguous: two different files could both claim it.
        with pytest.raises(ManifestError, match="same path"):
            manifest_for(
                pack_id="p",
                subject_kind="vessel",
                subject_key=HULL,
                tenant_id=TENANT,
                as_of_ms=NOW_MS,
                known_at_ms=NOW_MS,
                generated_at_ms=NOW_MS,
                generated_by=GENERATED_BY,
                files=[entry_for("a.json", b"a"), entry_for("a.json", b"different")],
            )

    def test_a_pack_about_nothing_is_refused(self) -> None:
        with pytest.raises(ManifestError, match="what it is about"):
            manifest_for(
                pack_id="p",
                subject_kind="vessel",
                subject_key="   ",
                tenant_id=TENANT,
                as_of_ms=NOW_MS,
                known_at_ms=NOW_MS,
                generated_at_ms=NOW_MS,
                generated_by=GENERATED_BY,
                files=[entry_for("a.json", b"a")],
            )

    def test_file_checks_report_every_problem_rather_than_the_first(self) -> None:
        manifest = manifest_for(
            pack_id="p",
            subject_kind="vessel",
            subject_key=HULL,
            tenant_id=TENANT,
            as_of_ms=NOW_MS,
            known_at_ms=NOW_MS,
            generated_at_ms=NOW_MS,
            generated_by=GENERATED_BY,
            files=[entry_for("a.json", b"a"), entry_for("b.json", b"b")],
        )
        problems = verify_files(manifest, {"a.json": b"tampered", "c.json": b"extra"})
        assert any("a.json" in item for item in problems)
        assert any("b.json" in item and "missing" in item for item in problems)
        assert any("c.json" in item and "not in the manifest" in item for item in problems)

    def test_a_manifest_round_trips_to_the_same_digest(self) -> None:
        manifest = manifest_for(
            pack_id="p",
            subject_kind="vessel",
            subject_key=HULL,
            tenant_id=TENANT,
            as_of_ms=NOW_MS,
            known_at_ms=NOW_MS,
            generated_at_ms=NOW_MS,
            generated_by=GENERATED_BY,
            files=[entry_for("a.json", b"a")],
            provenance=Provenance(rule_version="detect/1"),
            caveats=["something"],
        )
        rebuilt = manifest_from_row(orjson.loads(manifest.to_bytes()))
        assert rebuilt.digest() == manifest.digest()

    def test_a_manifest_from_a_future_version_is_refused(self) -> None:
        with pytest.raises(ManifestError, match="does not read"):
            manifest_from_row({"version": "tideline-manifest/99"})


class TestWhatIsInAPack:
    """The files, and what each is for."""

    def test_a_pack_carries_five_named_files(self, signer: EvidenceSigner) -> None:
        pack = build(signer)
        assert set(pack.files) == {
            EVIDENCE_NAME,
            REPORT_NAME,
            INSTRUCTIONS_NAME,
            MANIFEST_NAME,
            SIGNATURE_NAME,
        }

    def test_the_report_is_a_pdf_and_the_evidence_is_json(self, signer: EvidenceSigner) -> None:
        pack = build(signer)
        assert pack.files[REPORT_NAME].startswith(b"%PDF-")
        assert orjson.loads(pack.files[EVIDENCE_NAME])["subject"]["key"] == HULL

    def test_identical_inputs_give_the_same_id(self, signer: EvidenceSigner) -> None:
        assert build(signer).pack_id == build(signer).pack_id

    @pytest.mark.parametrize(
        "change",
        [
            {"as_of_ms": NOW_MS + 1},
            {"audience": Audience.CUSTOMER},
            {"derived_from": ("digitraffic", "aishub")},
            {"findings": (finding(days_ago=4.0),)},
        ],
    )
    def test_anything_that_changes_the_bytes_changes_the_id(
        self, signer: EvidenceSigner, change: dict[str, object]
    ) -> None:
        # An id that two different files could share lets one be served under the other's name.
        assert build(signer, **change).pack_id != build(signer).pack_id

    def test_a_later_build_is_a_different_id(self, signer: EvidenceSigner) -> None:
        later = build_pack(
            content(), signer=signer, generated_at_ms=NOW_MS + 1, generated_by=GENERATED_BY
        )
        assert later.pack_id != build(signer).pack_id

    def test_the_store_will_not_replace_a_pack_with_different_bytes(
        self, signer: EvidenceSigner
    ) -> None:
        from dataclasses import replace

        store = InMemoryPackStore()
        first = build(signer)
        store.put(first)
        store.put(first)
        impostor = replace(build(signer, as_of_ms=NOW_MS + 1), pack_id=first.pack_id)
        with pytest.raises(PackError, match="already stored"):
            store.put(impostor)

    def test_both_time_axes_are_in_the_pack(self, signer: EvidenceSigner) -> None:
        later = build(signer, known_at_ms=NOW_MS + 5 * MS_PER_DAY)
        document = orjson.loads(later.files[EVIDENCE_NAME])
        assert document["as_of_ms"] == NOW_MS
        assert document["known_at_ms"] == NOW_MS + 5 * MS_PER_DAY

    def test_the_provenance_names_the_versions_behind_the_numbers(
        self, signer: EvidenceSigner
    ) -> None:
        document = orjson.loads(build(signer).files[EVIDENCE_NAME])
        assert document["provenance"]["rule_version"] == "detect/1"
        assert document["provenance"]["scoring_policy"] == "composite/1"

    def test_the_attribution_required_by_a_source_licence_is_carried(
        self, signer: EvidenceSigner
    ) -> None:
        document = orjson.loads(build(signer).files[EVIDENCE_NAME])
        assert any("Digitraffic" in notice for notice in document["attributions"])

    def test_a_score_arrives_with_its_whole_breakdown(self, signer: EvidenceSigner) -> None:
        document = orjson.loads(build(signer, score=a_score()).files[EVIDENCE_NAME])
        assert document["score"]["score"] >= 0
        assert document["score"]["contributions"]

    def test_a_screening_answer_keeps_its_policy_and_caveats(self, signer: EvidenceSigner) -> None:
        document = orjson.loads(build(signer, screenings=(a_screening(),)).files[EVIDENCE_NAME])
        answer = document["screenings"][0]
        assert answer["policy"] == "screen/1"
        assert answer["caveats"]

    def test_a_pack_with_no_evidence_at_all_is_refused(self) -> None:
        # A signature over nothing carries authority it has not earned.
        with pytest.raises(PackError, match="no evidence to pack"):
            EvidenceContent(
                subject_kind=SubjectKind.VESSEL,
                subject_key=HULL,
                tenant_id=TENANT,
                as_of_ms=NOW_MS,
                known_at_ms=NOW_MS,
            )


class TestReproducibility:
    """Two builds of the same evidence, byte for byte."""

    def test_the_zip_bytes_are_identical(self, signer: EvidenceSigner) -> None:
        assert build(signer).zip_bytes == build(signer).zip_bytes

    def test_the_pdf_bytes_are_identical(self, signer: EvidenceSigner) -> None:
        # ReportLab stamps a creation date and a document id by default; invariant mode is what
        # makes this pass, and this test is why it is switched on.
        assert build(signer).files[REPORT_NAME] == build(signer).files[REPORT_NAME]

    def test_the_manifest_digest_is_identical(self, signer: EvidenceSigner) -> None:
        assert build(signer).digest == build(signer).digest

    def test_the_signature_is_identical(self, signer: EvidenceSigner) -> None:
        assert build(signer).signature.signature_hex == build(signer).signature.signature_hex

    def test_changing_one_finding_changes_the_digest(self, signer: EvidenceSigner) -> None:
        other = build(signer, findings=(finding(days_ago=4.0),))
        assert other.digest != build(signer).digest

    def test_the_zip_entries_carry_a_fixed_timestamp(self, signer: EvidenceSigner) -> None:
        with zipfile.ZipFile(BytesIO(build(signer).zip_bytes)) as archive:
            stamps = {info.date_time for info in archive.infolist()}
        assert stamps == {(1980, 1, 1, 0, 0, 0)}

    def test_the_entries_are_sorted(self, signer: EvidenceSigner) -> None:
        with zipfile.ZipFile(BytesIO(build(signer).zip_bytes)) as archive:
            names = archive.namelist()
        assert names == sorted(names)

    def test_a_zip_of_the_same_files_is_the_same_bytes(self) -> None:
        files = {"b.txt": b"second", "a.txt": b"first"}
        assert zip_bytes_for(files) == zip_bytes_for(dict(reversed(list(files.items()))))


class TestLicencesAreEnforced:
    """Architecture rule 10, in the one place a leak would be permanent."""

    def test_a_designation_whose_licence_permits_the_pack_is_carried(
        self, signer: EvidenceSigner
    ) -> None:
        document = orjson.loads(build(signer).files[EVIDENCE_NAME])
        assert document["designations"][0]["source"] == "uk_sanctions"

    def test_detections_from_a_feed_that_forbids_the_export_are_withheld_in_full(
        self, signer: EvidenceSigner
    ) -> None:
        # A detection is computed from many positions and has no single source row, so the feed
        # behind it governs: a feed that forbids redistribution forbids it for everything
        # computed from it.
        pack = build(
            signer,
            derived_from=(FORBIDDEN_SOURCE,),
            score=a_score(),
            audience=Audience.CUSTOMER,
        )
        document = orjson.loads(pack.files[EVIDENCE_NAME])
        assert document["findings"] == []
        assert pack.withheld.counts[FORBIDDEN_SOURCE] == 1

    def test_the_same_feed_is_permitted_in_a_regulator_pack(self, signer: EvidenceSigner) -> None:
        # AISHub forbids bulk redistribution to a customer and permits an evidence pack handed
        # to a regulator. The audience, not the pack format, is what decides.
        pack = build(signer, derived_from=(FORBIDDEN_SOURCE,), audience=Audience.REGULATOR)
        assert len(orjson.loads(pack.files[EVIDENCE_NAME])["findings"]) == 1
        assert pack.withheld.total == 0

    def test_a_permitted_feed_leaves_the_detections_in_place(self, signer: EvidenceSigner) -> None:
        pack = build(signer)
        assert len(orjson.loads(pack.files[EVIDENCE_NAME])["findings"]) == 1
        assert pack.withheld.total == 0

    def test_what_was_withheld_is_counted_in_the_pack(self, signer: EvidenceSigner) -> None:
        # An export that silently drops rows is as dishonest as one that leaks them.
        pack = build(
            signer,
            derived_from=(FORBIDDEN_SOURCE,),
            score=a_score(),
            audience=Audience.CUSTOMER,
        )
        document = orjson.loads(pack.files[EVIDENCE_NAME])
        assert document["withheld"]["by_source"][FORBIDDEN_SOURCE] == 1
        assert document["withheld"]["total"] == 1

    def test_withholding_is_said_out_loud_in_the_caveats(self, signer: EvidenceSigner) -> None:
        pack = build(
            signer,
            derived_from=(FORBIDDEN_SOURCE,),
            score=a_score(),
            audience=Audience.CUSTOMER,
        )
        assert any("withheld" in caveat for caveat in pack.manifest.caveats)
        assert any(FORBIDDEN_SOURCE in caveat for caveat in pack.manifest.caveats)

    def test_a_forbidden_feed_is_not_listed_as_a_source_of_the_pack(
        self, signer: EvidenceSigner
    ) -> None:
        withheld_pack = build(
            signer,
            derived_from=(FORBIDDEN_SOURCE,),
            score=a_score(),
            audience=Audience.CUSTOMER,
        )
        document = orjson.loads(withheld_pack.files[EVIDENCE_NAME])
        assert FORBIDDEN_SOURCE not in document["sources"]
        # But the pack still records which feeds were behind the question.
        assert FORBIDDEN_SOURCE in document["derived_from"]

    def test_a_pack_emptied_by_its_licences_is_refused_not_signed(
        self, signer: EvidenceSigner
    ) -> None:
        # Otherwise it would be indistinguishable from a pack about a hull with a clean record.
        with pytest.raises(PackError, match="withheld by its licence"):
            build_pack(
                EvidenceContent(
                    subject_kind=SubjectKind.VESSEL,
                    subject_key=HULL,
                    tenant_id=TENANT,
                    as_of_ms=NOW_MS,
                    known_at_ms=NOW_MS,
                    findings=(finding(),),
                    derived_from=(FORBIDDEN_SOURCE,),
                ),
                signer=signer,
                generated_at_ms=NOW_MS,
                generated_by=GENERATED_BY,
                audience=Audience.CUSTOMER,
            )

    def test_a_customer_pack_and_a_regulator_pack_can_differ(self, signer: EvidenceSigner) -> None:
        # They fall under different export classes, so the licence filter can differ.
        regulator = build(signer, audience=Audience.REGULATOR)
        customer = build(signer, audience=Audience.CUSTOMER)
        assert orjson.loads(regulator.files[EVIDENCE_NAME])["export_class"] == "EVIDENCE_PACK"
        assert orjson.loads(customer.files[EVIDENCE_NAME])["export_class"] == "CUSTOMER_BULK"


class TestHonestyAboutWhatIsNotThere:
    """The dangerous pack is the one that reads clean because nothing was asked."""

    def test_every_pack_carries_the_scope_caveat(self, signer: EvidenceSigner) -> None:
        assert any("lists and feeds" in caveat for caveat in build(signer).manifest.caveats)

    def test_an_empty_findings_section_says_so_rather_than_being_omitted(
        self, signer: EvidenceSigner
    ) -> None:
        pack = build(signer, findings=())
        titles = [
            section["title"] for section in orjson.loads(pack.files[EVIDENCE_NAME])["sections"]
        ]
        assert "Behavioural findings" in titles

    def test_unknown_scoring_inputs_are_named_in_the_caveats(self, signer: EvidenceSigner) -> None:
        pack = build(signer, score=a_score())
        assert any("neutral share" in caveat for caveat in pack.manifest.caveats)

    def test_synthetic_components_are_declared(self, signer: EvidenceSigner) -> None:
        pack = build(
            signer,
            provenance=Provenance(
                rule_version="detect/1", synthetic_components=["assisting model labels"]
            ),
        )
        assert any("SYNTHETIC" in caveat for caveat in pack.manifest.caveats)

    def test_a_broken_audit_chain_is_declared_rather_than_hidden(
        self, signer: EvidenceSigner
    ) -> None:
        from dataclasses import replace

        from tideline.workbench.audit import ChainBreak, ChainVerdict

        case = a_case()
        broken = replace(
            case,  # type: ignore[type-var]
            audit_verdict=ChainVerdict(
                entries=len(case.audit),  # type: ignore[attr-defined]
                head=case.audit[-1].entry_hash,  # type: ignore[attr-defined]
                breaks=(ChainBreak(seq=2, reason="entry hash does not match its content"),),
            ),
        )
        pack = build(signer, case=broken)
        assert any("did NOT verify" in caveat for caveat in pack.manifest.caveats)


class TestAudiences:
    """What a customer-facing pack withholds, and why."""

    def test_a_regulator_pack_carries_the_notes_and_names_the_actors(
        self, signer: EvidenceSigner
    ) -> None:
        document = orjson.loads(build(signer, case=a_case()).files[EVIDENCE_NAME])
        assert document["case"]["notes"]
        assert any(entry["actor_id"] == "ana" for entry in document["case"]["audit"])

    def test_a_customer_pack_withholds_internal_notes_and_counts_them(
        self, signer: EvidenceSigner
    ) -> None:
        document = orjson.loads(
            build(signer, case=a_case(), audience=Audience.CUSTOMER).files[EVIDENCE_NAME]
        )
        assert document["case"]["notes"] == []
        assert document["case"]["notes_withheld"] == 1

    def test_a_customer_pack_withholds_who_did_what(self, signer: EvidenceSigner) -> None:
        document = orjson.loads(
            build(signer, case=a_case(), audience=Audience.CUSTOMER).files[EVIDENCE_NAME]
        )
        assert all(entry["actor_id"] == "(withheld)" for entry in document["case"]["audit"])

    def test_no_name_or_investigator_s_words_reach_any_customer_file(
        self, signer: EvidenceSigner
    ) -> None:
        # Every readable file in the pack, not only the audit table: opened_by, a proposer, an
        # approver, the releasing officer and the rationale all name somebody or quote them.
        pack = build_pack(
            content(case=a_decided_case()),
            signer=signer,
            generated_at_ms=NOW_MS,
            generated_by="releaser-xylo",
            audience=Audience.CUSTOMER,
        )
        readable = b"".join(body for name, body in pack.files.items() if name != REPORT_NAME)
        for secret in (b"analyst-zorro", b"approver-quill", b"releaser-xylo", b"berth ledger"):
            assert secret not in readable, secret
        assert pack.manifest.generated_by == "(withheld)"
        decision = orjson.loads(pack.files[EVIDENCE_NAME])["case"]["decision"]
        assert set(decision) == {"outcome", "adverse", "approved_at_ms", "approved_at"}

    def test_a_regulator_pack_does_name_them(self, signer: EvidenceSigner) -> None:
        pack = build(signer, case=a_decided_case())
        assert b"approver-quill" in pack.files[EVIDENCE_NAME]

    def test_the_case_carries_a_digest_of_its_own_trail(self, signer: EvidenceSigner) -> None:
        # What a customer keeps to show later that the trail they were given is the trail that
        # existed then.
        document = orjson.loads(build(signer, case=a_case()).files[EVIDENCE_NAME])
        assert len(document["case"]["audit_digest"]) == 64


class TestVerifyingAPack:
    """What a recipient does, reproduced exactly."""

    def test_a_freshly_built_pack_verifies(self, signer: EvidenceSigner) -> None:
        report = verify_pack(build(signer).zip_bytes)
        assert report.verified is True
        assert report.problems == ()
        assert report.key_id == signer.key_id

    def test_the_instructions_are_in_the_pack_and_name_the_key(
        self, signer: EvidenceSigner
    ) -> None:
        pack = build(signer)
        text = pack.files[INSTRUCTIONS_NAME].decode()
        assert signer.key_id in text
        assert MANIFEST_NAME in text and SIGNATURE_NAME in text
        assert "signature OK" in text

    def test_the_instructions_do_not_quote_a_digest_they_cannot_know(
        self, signer: EvidenceSigner
    ) -> None:
        # They are covered by the manifest, so any digest printed in them would be the digest of
        # a different manifest - the circularity that makes signed documents fail to verify.
        pack = build(signer)
        assert pack.digest not in pack.files[INSTRUCTIONS_NAME].decode()

    def test_an_altered_file_is_reported_as_an_altered_file(self, signer: EvidenceSigner) -> None:
        pack = build(signer)
        tampered = dict(pack.files)
        tampered[EVIDENCE_NAME] = tampered[EVIDENCE_NAME].replace(b"DARK_GAP", b"NOT_A_GAP")
        report = verify_pack(zip_bytes_for(tampered))
        assert report.verified is False
        assert report.files_ok is False
        # The signature itself is still ours: that is the point of reporting these apart.
        assert report.signature_ok is True
        assert any(EVIDENCE_NAME in problem for problem in report.problems)

    def test_a_removed_file_is_reported(self, signer: EvidenceSigner) -> None:
        pack = build(signer)
        without = {name: body for name, body in pack.files.items() if name != REPORT_NAME}
        report = verify_pack(zip_bytes_for(without))
        assert report.files_ok is False
        assert any("missing" in problem for problem in report.problems)

    def test_an_added_file_is_reported(self, signer: EvidenceSigner) -> None:
        pack = build(signer)
        extra = {**pack.files, "extra.txt": b"smuggled"}
        report = verify_pack(zip_bytes_for(extra))
        assert report.files_ok is False
        assert any("not in the manifest" in problem for problem in report.problems)

    def test_a_swapped_manifest_is_reported_as_a_manifest_problem(
        self, signer: EvidenceSigner
    ) -> None:
        pack = build(signer)
        other = build(signer, as_of_ms=NOW_MS + 1)
        swapped = {**pack.files, MANIFEST_NAME: other.files[MANIFEST_NAME]}
        report = verify_pack(zip_bytes_for(swapped))
        assert report.manifest_ok is False
        assert report.verified is False

    def test_a_pack_signed_by_another_key_is_reported_as_such(self, signer: EvidenceSigner) -> None:
        intruder = EvidenceSigner(generate_key())
        forged = build(intruder)
        report = verify_pack(forged.zip_bytes)
        # It verifies - under the intruder's key, which is why the key id is reported and a
        # recipient must compare it with the key they were told to expect.
        assert report.verified is True
        assert report.key_id == intruder.key_id
        assert report.key_id != signer.key_id

    def test_a_pack_with_no_signature_is_not_verified(self, signer: EvidenceSigner) -> None:
        pack = build(signer)
        without = {name: body for name, body in pack.files.items() if name != SIGNATURE_NAME}
        report = verify_pack(zip_bytes_for(without))
        assert report.verified is False
        assert any(SIGNATURE_NAME in problem for problem in report.problems)

    def test_something_that_is_not_a_zip_is_refused(self) -> None:
        with pytest.raises(PackError, match="not a readable evidence pack"):
            read_pack(b"this is not a zip")

    def test_a_pack_whose_manifest_is_not_json_is_reported_not_raised(
        self, signer: EvidenceSigner
    ) -> None:
        pack = build(signer)
        broken = {**pack.files, MANIFEST_NAME: b"{not json"}
        report = verify_pack(zip_bytes_for(broken))
        assert report.verified is False
        assert report.problems


class TestVoyages:
    """A hull over a stated stretch of time."""

    def source(self) -> MemorySource:
        """Two detections and one designation that ended between them."""
        from dataclasses import replace

        memory = MemorySource()
        memory.add_findings([finding(days_ago=3.0), finding(days_ago=40.0)])
        ended = designation().model_copy(update={"valid_to_ms": NOW_MS - 20 * MS_PER_DAY})
        memory.add_designations(HULL, [ended])
        return memory

    def pack(self, signer: EvidenceSigner, start_days: float, end_days: float) -> dict[str, Any]:
        """Build a voyage pack and return its evidence document."""
        window = VoyageWindow(
            HULL, NOW_MS - int(start_days * MS_PER_DAY), NOW_MS - int(end_days * MS_PER_DAY)
        )
        built = build_pack(
            content_for_voyage(self.source(), window=window, tenant_id=TENANT, known_at_ms=NOW_MS),
            signer=signer,
            generated_at_ms=NOW_MS,
            generated_by=GENERATED_BY,
        )
        assert verify_pack(built.zip_bytes).verified
        document: dict[str, Any] = orjson.loads(built.files[EVIDENCE_NAME])
        return document

    def test_only_what_overlaps_the_window_is_carried(self, signer: EvidenceSigner) -> None:
        document = self.pack(signer, 5, 1)
        assert len(document["findings"]) == 1
        assert document["designations"] == []
        assert document["subject"]["kind"] == "voyage"
        assert document["window"]["vessel_key"] == HULL
        assert document.get("score") is None

    def test_a_designation_that_ended_inside_the_window_still_applied(
        self, signer: EvidenceSigner
    ) -> None:
        assert len(self.pack(signer, 25, 1)["designations"]) == 1

    def test_an_ended_designation_is_not_in_a_vessel_pack_as_at_later(
        self, signer: EvidenceSigner
    ) -> None:
        found = content_for_vessel(
            self.source(), vessel_key=HULL, tenant_id=TENANT, as_of_ms=NOW_MS
        )
        assert found.designations == ()

    def test_a_window_with_nothing_in_it_is_refused(self, signer: EvidenceSigner) -> None:
        with pytest.raises(PackError, match="nothing was recorded"):
            self.pack(signer, 200, 100)

    def test_a_reversed_window_is_refused(self) -> None:
        with pytest.raises(PackError, match="cannot end before"):
            VoyageWindow(HULL, NOW_MS, NOW_MS - 1)

    def test_a_voyage_without_a_window_is_refused(self) -> None:
        with pytest.raises(PackError, match="time window"):
            content(subject_kind=SubjectKind.VOYAGE)
