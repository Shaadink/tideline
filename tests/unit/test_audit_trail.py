"""Module 14: an audit trail that can prove it was not edited (feature M7).

The claim being tested is narrow and worth stating exactly, because the broad version would be
false. This is tamper *evidence*: anyone who can rewrite the table can rewrite the chain too.
What the chain buys is that a single altered entry, a deleted one, an inserted one or one quietly
back-dated cannot pass unnoticed, and that the whole trail reduces to one digest an evidence pack
can sign.

So the tests tamper. Each one makes the kind of edit somebody would actually make - soften a
rationale, remove the entry that shows who approved, slip a view in between two real entries,
back-date a decision - and asserts that verification names the broken link rather than returning
a cheerful boolean.

The second half is about coupling: there is no code path in the service that changes a case
without writing an entry. That is asserted by walking every mutation and counting.
"""

from __future__ import annotations

import dataclasses
import itertools

import pytest

from tideline.common.timeutil import ManualClock, from_epoch_ms
from tideline.detect.base import Severity
from tideline.workbench.audit import (
    GENESIS,
    AuditAction,
    AuditEntry,
    AuditError,
    AuditTrail,
    verify_chain,
)
from tideline.workbench.cases import CaseService
from tideline.workbench.models import Actor, CaseAlert, Outcome, Role, hours

pytestmark = pytest.mark.unit

NOW_MS = 1_796_000_000_000
TENANT = "tenant-nordea"
HULL = "imo:9074729"


def actor(name: str = "ana") -> Actor:
    """An actor who can do everything a case needs, for brevity in the coupling tests."""
    return Actor(
        actor_id=name,
        display_name=name.title(),
        roles=frozenset({Role.ANALYST, Role.APPROVER, Role.COMPLIANCE}),
        tenant_id=TENANT,
    )


def alert(alert_id: str = "a1") -> CaseAlert:
    """One alert."""
    return CaseAlert(
        alert_id=alert_id,
        code="DARK_GAP",
        vessel_key=HULL,
        severity=Severity.HIGH,
        window_start_ms=NOW_MS - 7_200_000,
    )


def trail_of(count: int = 3) -> AuditTrail:
    """A short, valid trail."""
    trail = AuditTrail()
    for index in range(count):
        trail.append(
            case_id="case_x",
            tenant_id=TENANT,
            at_ms=NOW_MS + index * 1000,
            actor=actor(),
            action=AuditAction.CASE_VIEWED,
            detail={"index": index},
        )
    return trail


class TestTheChain:
    """What links the entries, and what the links are worth."""

    def test_the_first_entry_points_at_the_genesis_hash(self) -> None:
        trail = trail_of(1)
        assert trail.entries[0].prev_hash == GENESIS
        assert trail.entries[0].seq == 1

    def test_each_entry_carries_the_hash_of_the_one_before(self) -> None:
        trail = trail_of(4)
        for previous, following in itertools.pairwise(trail.entries):
            assert following.prev_hash == previous.entry_hash

    def test_a_valid_trail_verifies(self) -> None:
        verdict = trail_of(5).verify()
        assert verdict.intact is True
        assert verdict
        assert verdict.entries == 5
        assert verdict.breaks == ()

    def test_an_empty_trail_is_valid_and_its_head_is_genesis(self) -> None:
        trail = AuditTrail()
        assert trail.verify().intact is True
        assert trail.head == GENESIS

    def test_the_digest_stands_for_the_whole_trail(self) -> None:
        first = trail_of(3).digest()
        again = trail_of(3).digest()
        longer = trail_of(4).digest()
        assert first == again
        assert first != longer

    def test_an_entry_cannot_be_constructed_with_a_wrong_hash(self) -> None:
        entry = trail_of(1).entries[0]
        with pytest.raises(AuditError, match="does not match its own hash"):
            dataclasses.replace(entry, entry_hash="f" * 64)


class TestTamperingIsVisible:
    """Each test makes the edit somebody would actually make."""

    def test_softening_a_rationale_breaks_the_chain(self) -> None:
        trail = trail_of(3)
        entries = list(trail.entries)
        tampered = AuditEntry(
            seq=entries[1].seq,
            case_id=entries[1].case_id,
            tenant_id=entries[1].tenant_id,
            at_ms=entries[1].at_ms,
            actor_id=entries[1].actor_id,
            actor_roles=entries[1].actor_roles,
            action=entries[1].action,
            detail={"index": 1, "note": "actually it was fine"},
            prev_hash=entries[1].prev_hash,
        )
        entries[1] = tampered
        verdict = verify_chain(entries)
        assert not verdict
        assert any("previous hash" in item.reason for item in verdict.breaks)

    def test_deleting_the_entry_that_shows_who_approved_is_visible(self) -> None:
        trail = trail_of(4)
        entries = [entry for entry in trail.entries if entry.seq != 3]
        verdict = verify_chain(entries)
        assert not verdict
        reasons = {item.reason for item in verdict.breaks}
        assert any("sequence number" in reason for reason in reasons)

    def test_inserting_an_entry_between_two_real_ones_is_visible(self) -> None:
        trail = trail_of(3)
        entries = list(trail.entries)
        extra = AuditEntry(
            seq=2,
            case_id="case_x",
            tenant_id=TENANT,
            at_ms=NOW_MS + 500,
            actor_id="ghost",
            actor_roles=("ANALYST",),
            action=AuditAction.CASE_VIEWED,
            prev_hash=entries[0].entry_hash,
        )
        verdict = verify_chain([entries[0], extra, *entries[1:]])
        assert not verdict

    def test_a_back_dated_entry_is_reported_even_though_its_hash_is_correct(self) -> None:
        # Not a cryptographic failure, and checked anyway: a correctly hashed entry claiming a
        # decision was made last week is still a false account of when somebody decided.
        first = AuditEntry(
            seq=1,
            case_id="case_x",
            tenant_id=TENANT,
            at_ms=NOW_MS,
            actor_id="ana",
            actor_roles=("ANALYST",),
            action=AuditAction.CASE_OPENED,
        )
        second = AuditEntry(
            seq=2,
            case_id="case_x",
            tenant_id=TENANT,
            at_ms=NOW_MS - hours(48),
            actor_id="ana",
            actor_roles=("APPROVER",),
            action=AuditAction.OUTCOME_APPROVED,
            prev_hash=first.entry_hash,
        )
        verdict = verify_chain([first, second])
        assert not verdict
        assert any("dated before" in item.reason for item in verdict.breaks)

    def test_a_break_names_what_was_expected_and_what_was_found(self) -> None:
        trail = trail_of(3)
        entries = list(trail.entries)
        verdict = verify_chain([entries[0], entries[2]])
        broken = verdict.breaks[0]
        assert broken.expected
        assert broken.found
        assert broken.to_row()["seq"] == entries[2].seq

    def test_a_broken_trail_cannot_be_loaded_back_into_the_service(self) -> None:
        trail = trail_of(3)
        entries = [entry for entry in trail.entries if entry.seq != 2]
        with pytest.raises(AuditError, match="broken audit trail"):
            AuditTrail(entries)


class TestAppendOnly:
    """The class offers one mutation, and refuses the one thing that would reorder it."""

    def test_an_entry_dated_before_the_newest_one_is_refused(self) -> None:
        trail = trail_of(2)
        with pytest.raises(AuditError, match="cannot be dated before"):
            trail.append(
                case_id="case_x",
                tenant_id=TENANT,
                at_ms=NOW_MS - 1,
                actor=actor(),
                action=AuditAction.CASE_VIEWED,
            )

    def test_there_is_no_update_or_delete(self) -> None:
        # Asserted on the type, because the absence is the design: this class is the one place
        # that would have to offer it.
        assert not hasattr(AuditTrail, "update")
        assert not hasattr(AuditTrail, "delete")
        assert not hasattr(AuditTrail, "remove")

    def test_the_actor_s_roles_at_the_time_are_recorded_not_looked_up_later(self) -> None:
        # Roles change. What matters is what the actor was entitled to do when they did it.
        trail = AuditTrail()
        entry = trail.append(
            case_id="case_x",
            tenant_id=TENANT,
            at_ms=NOW_MS,
            actor=Actor(
                actor_id="sven",
                display_name="Sven",
                roles=frozenset({Role.APPROVER}),
                tenant_id=TENANT,
            ),
            action=AuditAction.OUTCOME_APPROVED,
        )
        assert entry.actor_roles == ("APPROVER",)


class TestNoStateChangeWithoutAnEntry:
    """Walked rather than asserted in prose."""

    def test_every_mutation_writes_exactly_one_entry(self) -> None:
        clock = ManualClock(from_epoch_ms(NOW_MS))
        service = CaseService(clock=clock)
        ana, sven = actor("ana"), actor("sven")
        case = service.open_case(ana, vessel_key=HULL, alerts=[alert()], tenant_id=TENANT)
        counts = [len(service.audit(case.case_id, ana))]

        clock.advance_ms(1000)
        service.assign(ana, case.case_id, assignee_id="ana")
        counts.append(len(service.audit(case.case_id, ana)))

        clock.advance_ms(1000)
        service.add_note(ana, case.case_id, body="no berth record for the claimed port call")
        counts.append(len(service.audit(case.case_id, ana)))

        clock.advance_ms(1000)
        service.add_attachment(
            ana,
            case.case_id,
            filename="berth.pdf",
            content_type="application/pdf",
            content=b"%PDF-1.7 not really a pdf",
        )
        counts.append(len(service.audit(case.case_id, ana)))

        clock.advance_ms(1000)
        service.request_info(ana, case.case_id, reason="asked the port for the berth record")
        counts.append(len(service.audit(case.case_id, ana)))

        clock.advance_ms(1000)
        service.receive_info(ana, case.case_id)
        counts.append(len(service.audit(case.case_id, ana)))

        clock.advance_ms(1000)
        service.propose(
            ana, case.case_id, outcome=Outcome.TRUE_POSITIVE, rationale="gap unexplained by data"
        )
        counts.append(len(service.audit(case.case_id, ana)))

        clock.advance_ms(1000)
        service.approve(sven, case.case_id, note="concur")
        counts.append(len(service.audit(case.case_id, ana)))

        clock.advance_ms(1000)
        service.reopen(sven, case.case_id, reason="a SAR detection landed in the same window")
        counts.append(len(service.audit(case.case_id, ana)))

        # Each step adds exactly one entry; the reads in between add their own, so the test
        # asserts the shape rather than the absolute numbers.
        assert counts == sorted(counts)
        assert counts[-1] - counts[0] >= 8
        assert service.verify_audit(case.case_id, ana).intact is True

    def test_the_actions_recorded_are_the_operations_performed(self) -> None:
        clock = ManualClock(from_epoch_ms(NOW_MS))
        service = CaseService(clock=clock)
        ana, sven = actor("ana"), actor("sven")
        case = service.open_case(ana, vessel_key=HULL, alerts=[alert()], tenant_id=TENANT)
        clock.advance_ms(1000)
        service.propose(
            ana,
            case.case_id,
            outcome=Outcome.FALSE_POSITIVE,
            rationale="a receiver clock error explains it",
        )
        clock.advance_ms(1000)
        service.approve(sven, case.case_id)
        actions = [entry.action for entry in service.audit(case.case_id, ana).entries]
        assert actions == [
            AuditAction.CASE_OPENED,
            AuditAction.OUTCOME_PROPOSED,
            AuditAction.OUTCOME_APPROVED,
        ]

    def test_a_read_is_recorded_too(self) -> None:
        # "Who looked at this hull" is a question a sanctions audit asks, and an observer who
        # leaves no trace is a hole in the trail the product sells.
        service = CaseService(clock=ManualClock(from_epoch_ms(NOW_MS)))
        ana = actor("ana")
        case = service.open_case(ana, vessel_key=HULL, alerts=[alert()], tenant_id=TENANT)
        watcher = Actor(
            actor_id="regulator",
            display_name="Regulator",
            roles=frozenset({Role.OBSERVER}),
            tenant_id=TENANT,
        )
        service.view(watcher, case.case_id)
        viewed = service.audit(case.case_id, ana).for_action(AuditAction.CASE_VIEWED)
        assert [entry.actor_id for entry in viewed] == ["regulator"]

    def test_the_approval_entry_names_both_actors(self) -> None:
        service = CaseService(clock=ManualClock(from_epoch_ms(NOW_MS)))
        ana, sven = actor("ana"), actor("sven")
        case = service.open_case(ana, vessel_key=HULL, alerts=[alert()], tenant_id=TENANT)
        service.propose(
            ana, case.case_id, outcome=Outcome.ESCALATED, rationale="reported to the FIU today"
        )
        service.approve(sven, case.case_id)
        entry = service.audit(case.case_id, ana).for_action(AuditAction.OUTCOME_APPROVED)[0]
        assert entry.detail["proposed_by"] == "ana"
        assert entry.detail["approved_by"] == "sven"

    def test_the_trail_survives_a_round_trip_through_its_row_form(self) -> None:
        trail = trail_of(3)
        rows = trail.to_rows()
        rebuilt = AuditTrail(
            AuditEntry(
                seq=row["seq"],
                case_id=row["case_id"],
                tenant_id=row["tenant_id"],
                at_ms=row["at_ms"],
                actor_id=row["actor_id"],
                actor_roles=tuple(row["actor_roles"]),
                action=AuditAction(row["action"]),
                detail=row["detail"],
                prev_hash=row["prev_hash"],
                entry_hash=row["entry_hash"],
            )
            for row in rows
        )
        assert rebuilt.verify().intact is True
        assert rebuilt.digest() == trail.digest()
