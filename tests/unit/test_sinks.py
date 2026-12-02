"""Versioned sinks: the place where "zero duplicate business effects" is actually true.

Pillar 2 is a property of storage, not of discipline. At-least-once delivery means the sink *will*
be called twice with the same effect, so the tests here are about what happens when it is: the
second call must change nothing, a higher version must supersede rather than overwrite, a lower one
must not resurrect anything, and two *different* effects claiming one identity must fail loudly
rather than let the stored history become a fiction.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.factories import T0_MS
from tideline.common.errors import ProofFailure
from tideline.streaming.sinks import (
    EFFECT_SCHEMA_VERSION,
    FIRST_VERSION,
    Effect,
    InMemoryVersionedSink,
    JsonlVersionedSink,
    MergeReceipt,
    SinkError,
)

ALERT = "DARK_GAP"


def an_effect(**overrides: object) -> Effect:
    """Return a valid effect with overridable fields."""
    values: dict[str, object] = {
        "effect_id": "a" * 64,
        "code": ALERT,
        "subject_key": "mmsi:219000001",
        "event_ts_ms": T0_MS,
        "system_ts_ms": T0_MS + 1_000,
    }
    values.update(overrides)
    return Effect(**values)  # type: ignore[arg-type]


@pytest.fixture
def sink() -> InMemoryVersionedSink:
    """An empty sink."""
    return InMemoryVersionedSink()


class TestEffect:
    """Validation and identity."""

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"effect_id": ""}, "needs an effect_id"),
            ({"code": ""}, "needs a code"),
            ({"version": 0}, "version must be at least 1"),
        ],
    )
    def test_malformed_effects_are_refused(self, kwargs: dict[str, object], message: str) -> None:
        with pytest.raises(ValueError, match=message):
            an_effect(**kwargs)

    def test_the_merge_key_is_id_code_and_version(self) -> None:
        assert an_effect(version=3).key == ("a" * 64, ALERT, 3)
        assert an_effect(version=3).identity == ("a" * 64, ALERT)

    def test_the_content_digest_ignores_the_system_time(self) -> None:
        # Otherwise a replay of the same decision would look like a different effect, and every
        # re-run would appear to change history.
        assert (
            an_effect(system_ts_ms=1).content_digest
            == an_effect(system_ts_ms=999_999).content_digest
        )

    def test_the_content_digest_ignores_the_superseded_flag(self) -> None:
        assert an_effect(superseded=True).content_digest == an_effect().content_digest

    def test_the_content_digest_tracks_the_payload(self) -> None:
        assert (
            an_effect(payload={"gap_ms": 1}).content_digest
            != an_effect(payload={"gap_ms": 2}).content_digest
        )

    def test_the_content_digest_tracks_retraction(self) -> None:
        assert an_effect(retracted=True).content_digest != an_effect().content_digest

    def test_a_row_round_trips(self) -> None:
        original = an_effect(version=2, payload={"gap_ms": 7_200_000}, retracted=True)
        restored = Effect.from_row(original.to_row())
        assert restored.key == original.key
        assert restored.payload == original.payload
        assert restored.retracted
        assert original.to_row()["effect_schema_version"] == EFFECT_SCHEMA_VERSION


class TestIdempotence:
    """The property the proof rests on."""

    def test_a_first_merge_inserts(self, sink: InMemoryVersionedSink) -> None:
        receipt = sink.merge([an_effect()])
        assert receipt.inserted == (("a" * 64, ALERT, FIRST_VERSION),)
        assert receipt.duplicates == ()
        assert len(sink) == 1

    def test_merging_the_same_effect_twice_changes_nothing(
        self, sink: InMemoryVersionedSink
    ) -> None:
        sink.merge([an_effect()])
        receipt = sink.merge([an_effect()])
        assert receipt.inserted == ()
        assert len(receipt.duplicates) == 1
        assert len(sink) == 1
        assert len(sink.live_effects()) == 1

    def test_merging_ten_times_is_merging_once(self, sink: InMemoryVersionedSink) -> None:
        for _ in range(10):
            sink.merge([an_effect()])
        assert len(sink.live_effects()) == 1
        sink.assert_no_duplicate_effects()

    def test_the_same_key_with_different_content_is_a_proof_failure(
        self, sink: InMemoryVersionedSink
    ) -> None:
        # Two different effects claiming one identity breaks the contract everything else rests
        # on. Picking a winner would make the stored history a fiction.
        sink.merge([an_effect(payload={"gap_ms": 1})])
        with pytest.raises(ProofFailure, match="same merge key"):
            sink.merge([an_effect(payload={"gap_ms": 2})])

    def test_a_system_time_difference_alone_is_still_a_duplicate(
        self, sink: InMemoryVersionedSink
    ) -> None:
        sink.merge([an_effect(system_ts_ms=1)])
        receipt = sink.merge([an_effect(system_ts_ms=2)])
        assert len(receipt.duplicates) == 1


class TestVersioning:
    """A correction is a new version, never an edit."""

    def test_a_higher_version_supersedes(self, sink: InMemoryVersionedSink) -> None:
        sink.merge([an_effect(payload={"gap_ms": 1})])
        receipt = sink.merge([an_effect(version=2, payload={"gap_ms": 2})])
        assert len(receipt.inserted) == 1
        assert len(receipt.superseded) == 1
        live = sink.current("a" * 64, ALERT)
        assert live is not None
        assert live.version == 2
        assert live.payload == {"gap_ms": 2}

    def test_the_superseded_version_is_kept(self, sink: InMemoryVersionedSink) -> None:
        sink.merge([an_effect(payload={"gap_ms": 1})])
        sink.merge([an_effect(version=2, payload={"gap_ms": 2})])
        history = sink.history("a" * 64, ALERT)
        assert [effect.version for effect in history] == [1, 2]
        assert history[0].superseded
        assert not history[1].superseded

    def test_a_lower_version_does_not_become_live(self, sink: InMemoryVersionedSink) -> None:
        # Out-of-order delivery of corrections must not resurrect a withdrawn finding.
        sink.merge([an_effect(version=3, payload={"gap_ms": 3})])
        receipt = sink.merge([an_effect(version=2, payload={"gap_ms": 2})])
        assert len(receipt.stale) == 1
        live = sink.current("a" * 64, ALERT)
        assert live is not None
        assert live.version == 3

    def test_a_stale_version_is_still_stored_for_history(self, sink: InMemoryVersionedSink) -> None:
        sink.merge([an_effect(version=3)])
        sink.merge([an_effect(version=2, payload={"late": True})])
        assert [effect.version for effect in sink.history("a" * 64, ALERT)] == [2, 3]

    def test_next_version_follows_the_live_one(self, sink: InMemoryVersionedSink) -> None:
        assert sink.next_version("a" * 64, ALERT) == FIRST_VERSION
        sink.merge([an_effect()])
        assert sink.next_version("a" * 64, ALERT) == 2

    def test_an_unknown_identity_has_no_live_version(self, sink: InMemoryVersionedSink) -> None:
        assert sink.current_version("nope", ALERT) is None
        assert sink.current("nope", ALERT) is None
        assert sink.history("nope", ALERT) == ()


class TestRetraction:
    """Withdrawing is publishing, not deleting."""

    def test_a_retracted_effect_is_live_but_not_active(self, sink: InMemoryVersionedSink) -> None:
        sink.merge([an_effect()])
        sink.merge([an_effect(version=2, retracted=True)])
        assert len(sink.live_effects()) == 1
        assert sink.active_effects() == ()

    def test_an_active_effect_is_reported(self, sink: InMemoryVersionedSink) -> None:
        sink.merge([an_effect()])
        assert len(sink.active_effects()) == 1


class TestAccounting:
    """Every offered effect reaches exactly one outcome."""

    def test_a_mixed_batch_is_fully_accounted(self, sink: InMemoryVersionedSink) -> None:
        sink.merge([an_effect(version=2)])
        receipt = sink.merge(
            [
                an_effect(version=2),
                an_effect(version=1, payload={"old": True}),
                an_effect(version=3, payload={"new": True}),
            ]
        )
        assert receipt.offered == 3
        assert receipt.unaccounted == 0
        assert (len(receipt.duplicates), len(receipt.stale), len(receipt.inserted)) == (1, 1, 1)

    def test_an_empty_merge_is_accounted(self, sink: InMemoryVersionedSink) -> None:
        receipt = sink.merge([])
        assert receipt.offered == 0
        assert receipt.unaccounted == 0

    def test_a_short_receipt_is_a_proof_failure(self) -> None:
        with pytest.raises(ProofFailure, match="did not account for every effect"):
            MergeReceipt(offered=2).assert_conserved()

    def test_receipts_combine(self) -> None:
        first = MergeReceipt(offered=1, inserted=(("a", "C", 1),))
        second = MergeReceipt(offered=1, duplicates=(("a", "C", 1),))
        combined = first + second
        assert combined.offered == 2
        assert combined.accounted == 2


class TestDuplicateDetection:
    """Pillar 2, checked directly."""

    def test_a_clean_sink_has_no_duplicate_identities(self, sink: InMemoryVersionedSink) -> None:
        sink.merge([an_effect(), an_effect(effect_id="b" * 64)])
        assert sink.duplicate_identities() == ()
        sink.assert_no_duplicate_effects()

    def test_a_superseded_version_is_not_a_duplicate(self, sink: InMemoryVersionedSink) -> None:
        sink.merge([an_effect()])
        sink.merge([an_effect(version=2, payload={"revised": True})])
        assert sink.duplicate_identities() == ()


class TestQueries:
    """Reading the sink."""

    def test_live_effects_are_deterministically_ordered(self, sink: InMemoryVersionedSink) -> None:
        sink.merge(
            [
                an_effect(effect_id="c" * 64),
                an_effect(effect_id="a" * 64),
                an_effect(effect_id="b" * 64),
            ]
        )
        assert [effect.effect_id for effect in sink.live_effects()] == sorted(
            effect.effect_id for effect in sink.live_effects()
        )

    def test_by_code_filters(self, sink: InMemoryVersionedSink) -> None:
        sink.merge([an_effect(), an_effect(code="SPOOF_JUMP")])
        assert len(sink.by_code(ALERT)) == 1
        assert len(sink.by_code("SPOOF_JUMP")) == 1

    def test_all_rows_includes_history(self, sink: InMemoryVersionedSink) -> None:
        sink.merge([an_effect()])
        sink.merge([an_effect(version=2, payload={"revised": True})])
        assert len(sink.all_rows()) == 2

    def test_a_sink_can_be_preloaded(self) -> None:
        sink = InMemoryVersionedSink([an_effect(), an_effect(effect_id="b" * 64)])
        assert len(sink.live_effects()) == 2

    def test_merge_one_is_merge_of_one(self, sink: InMemoryVersionedSink) -> None:
        assert sink.merge_one(an_effect()).offered == 1


class TestDigests:
    """What the proof receipts carry."""

    def test_the_digest_ignores_merge_order(self) -> None:
        first = InMemoryVersionedSink()
        first.merge([an_effect(effect_id="a" * 64), an_effect(effect_id="b" * 64)])
        second = InMemoryVersionedSink()
        second.merge([an_effect(effect_id="b" * 64), an_effect(effect_id="a" * 64)])
        assert first.effects_digest() == second.effects_digest()

    def test_the_digest_ignores_a_replayed_merge(self, sink: InMemoryVersionedSink) -> None:
        sink.merge([an_effect()])
        before = sink.effects_digest()
        sink.merge([an_effect()])
        assert sink.effects_digest() == before

    def test_the_digest_changes_when_a_version_supersedes(
        self, sink: InMemoryVersionedSink
    ) -> None:
        sink.merge([an_effect()])
        before = sink.effects_digest()
        sink.merge([an_effect(version=2, payload={"revised": True})])
        assert sink.effects_digest() != before

    def test_the_fingerprint_covers_history_too(self, sink: InMemoryVersionedSink) -> None:
        sink.merge([an_effect()])
        before = sink.fingerprint()
        sink.merge([an_effect(version=2, payload={"revised": True})])
        assert sink.fingerprint() != before


class TestJsonlSink:
    """Persistence, and reloading through the same merge path."""

    def test_rows_are_appended(self, tmp_path: Path) -> None:
        sink = JsonlVersionedSink(tmp_path / "effects.jsonl")
        sink.merge([an_effect()])
        sink.merge([an_effect(version=2, payload={"revised": True})])
        assert sink.path.read_bytes().count(b"\n") == 2

    def test_a_replayed_merge_appends_nothing(self, tmp_path: Path) -> None:
        sink = JsonlVersionedSink(tmp_path / "effects.jsonl")
        sink.merge([an_effect()])
        before = sink.path.read_bytes()
        sink.merge([an_effect()])
        assert sink.path.read_bytes() == before

    def test_a_reloaded_sink_matches_the_original(self, tmp_path: Path) -> None:
        path = tmp_path / "effects.jsonl"
        sink = JsonlVersionedSink(path)
        sink.merge([an_effect()])
        sink.merge([an_effect(version=2, payload={"revised": True})])
        sink.merge([an_effect(effect_id="b" * 64)])
        restored = JsonlVersionedSink.load(path)
        assert restored.fingerprint() == sink.fingerprint()
        assert restored.effects_digest() == sink.effects_digest()

    def test_reloading_does_not_double_the_file(self, tmp_path: Path) -> None:
        # The reload replays the rows through the merge path, which would otherwise append them
        # all over again and double the file on every restart.
        path = tmp_path / "effects.jsonl"
        sink = JsonlVersionedSink(path)
        sink.merge([an_effect()])
        before = path.read_bytes()
        JsonlVersionedSink.load(path)
        assert path.read_bytes() == before

    def test_loading_an_absent_file_gives_an_empty_sink(self, tmp_path: Path) -> None:
        assert len(JsonlVersionedSink.load(tmp_path / "absent.jsonl")) == 0

    def test_a_corrupt_line_is_refused(self, tmp_path: Path) -> None:
        # A skipped line would silently shorten a count that is part of the proof.
        path = tmp_path / "effects.jsonl"
        path.write_text('{"effect_id": "a"\n', encoding="utf-8")
        with pytest.raises(SinkError, match="could not parse"):
            JsonlVersionedSink.load(path)

    def test_blank_lines_are_ignored(self, tmp_path: Path) -> None:
        path = tmp_path / "effects.jsonl"
        sink = JsonlVersionedSink(path)
        sink.merge([an_effect()])
        with path.open("ab") as handle:
            handle.write(b"\n")
        assert len(JsonlVersionedSink.load(path).live_effects()) == 1
