"""The tests that really call the sanctions publishers (feature D3).

Everything else about these adapters is proved against small synthetic fixtures, which is how it
should be: a test suite that needs five government web servers to be up is a test suite that goes
red for reasons that are nobody's fault. But a fixture cannot tell you that the publication still
exists at the address the settings name, still has the shape the parser expects, or still carries
the IMO numbers the whole maritime join depends on.

That is what this file checks, and it is marked ``integration`` so ``make test`` never depends on
somebody else's uptime.

It cost something to learn that this was needed. On 4 December 2026, the first time these URLs
were called for real, **three of the five were wrong**: OFSI's consolidated list had been retired
and its storage account refused public access, OFAC's ``CONS.XML`` answered 200 with a zero-byte
body, and the EU's download refused an anonymous request (D-109, D-113, D-114). Everything had
been green the whole time, against fixtures that agreed with the parser.

The EU list is skipped unless a token is configured: its publisher requires an account, and the
account is the owner's, not this test's.

These tests are read-only, they send no credential except where the publisher demands one, and
they identify the software and nobody's identity.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

import pytest

from tideline.common.config import Settings
from tideline.reference.sanctions.base import ParseResult, SanctionsSnapshot
from tideline.reference.sanctions.models import ListId, SubjectType
from tideline.reference.sanctions.snapshot import (
    SnapshotError,
    adapter_for,
    fetch_snapshot,
    url_for,
)

pytestmark = [pytest.mark.integration, pytest.mark.slow]

#: Lists that can be downloaded with no credential at all.
ANONYMOUS_LISTS: tuple[ListId, ...] = (
    ListId.OFAC_SDN,
    ListId.OFAC_CONS,
    ListId.UK_SANCTIONS,
    ListId.UN_SANCTIONS,
)

#: Lists that name hulls, and must therefore still be producing IMO numbers. Both OFAC's SDN and
#: the UK list designate ships directly; OFAC's consolidated list and the UN's do not reliably,
#: so they are checked for shape alone.
MARITIME_LISTS: tuple[ListId, ...] = (ListId.OFAC_SDN, ListId.UK_SANCTIONS)

#: The smallest publication any of these is plausibly ever shipped as. A publisher that answers
#: with a stub - a login page, an error document, an empty export - fails here rather than
#: quietly delisting everybody.
MIN_BYTES: int = 100_000


#: The repository root, for the dotenv below.
REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]


def machine_settings() -> Settings:
    """The machine's real configuration, dotenv included.

    The unit suite is deliberately hermetic: ``conftest`` strips every ``TIDELINE_*`` variable
    and points the settings at a dotenv that does not exist, so no test result depends on what
    a developer happens to have configured (D-118). These tests are the exception that proves
    the rule - a test whose whole purpose is to call the real publisher needs the real
    credential - so this one asks for it explicitly rather than by accident.
    """
    return Settings(_env_file=REPO_ROOT / ".env")


def _download(list_id: ListId, *, settings: Settings | None = None) -> SanctionsSnapshot:
    """Fetch one list, skipping rather than failing when the publisher cannot be reached."""
    try:
        return fetch_snapshot(list_id, timeout_seconds=300.0, settings=settings)
    except SnapshotError as exc:  # pragma: no cover - depends on the network
        pytest.skip(f"{list_id} is not reachable: {exc}")


@pytest.fixture(scope="module")
def downloads() -> dict[ListId, SanctionsSnapshot]:
    """Every anonymously downloadable list, fetched once for the whole module."""
    return {list_id: _download(list_id) for list_id in ANONYMOUS_LISTS}


@pytest.fixture(scope="module")
def parsed(downloads: dict[ListId, SanctionsSnapshot]) -> dict[ListId, ParseResult]:
    """Each downloaded list, parsed by its own adapter."""
    return {
        list_id: adapter_for(list_id).parse(snapshot) for list_id, snapshot in downloads.items()
    }


class TestThePublishersStillServeWhatTheSettingsSay:
    """The addresses in ``Settings``, checked against the publishers themselves."""

    @pytest.mark.parametrize("list_id", ANONYMOUS_LISTS)
    def test_the_configured_url_serves_a_real_publication(
        self, list_id: ListId, downloads: dict[ListId, SanctionsSnapshot]
    ) -> None:
        snapshot = downloads[list_id]
        assert len(snapshot.body) > MIN_BYTES, (
            f"{url_for(list_id)} served {len(snapshot.body)} bytes, which is not a sanctions list"
        )
        assert snapshot.origin == url_for(list_id)

    @pytest.mark.parametrize("list_id", ANONYMOUS_LISTS)
    def test_the_whole_publication_is_accounted_for(
        self, list_id: ListId, parsed: dict[ListId, ParseResult]
    ) -> None:
        # The same discipline as the ingest boundary: an entry that reached no outcome is a
        # designation TIDELINE silently failed to know about.
        result = parsed[list_id]
        assert result.seen > 0
        assert result.unaccounted == 0
        result.assert_conserved()

    @pytest.mark.parametrize("list_id", ANONYMOUS_LISTS)
    def test_most_of_the_publication_parses(
        self, list_id: ListId, parsed: dict[ListId, ParseResult]
    ) -> None:
        # A few entries a publisher cannot be read is normal and they are rejected with a
        # reason; a file where a tenth of the entries fail means the shape has changed.
        result = parsed[list_id]
        assert len(result.rejected) < result.seen * 0.1, [
            item.to_row() for item in result.rejected[:5]
        ]

    @pytest.mark.parametrize("list_id", MARITIME_LISTS)
    def test_designated_hulls_still_arrive_with_their_imo_numbers(
        self, list_id: ListId, parsed: dict[ListId, ParseResult]
    ) -> None:
        # The IMO number is the only key that connects a designation to an AIS track. A
        # publication that parses perfectly and carries no IMO is the failure this product
        # cannot see from the inside: it looks exactly like a world with no designated ships.
        result = parsed[list_id]
        vessels = [item for item in result.assertions if item.subject_type is SubjectType.VESSEL]
        assert len(vessels) > 100, f"{list_id} named {len(vessels)} vessels"
        with_imo = [item for item in vessels if item.imo is not None]
        assert len(with_imo) > len(vessels) * 0.5, (
            f"{list_id}: {len(with_imo)} of {len(vessels)} designated vessels carry an IMO"
        )

    def test_the_uk_list_groups_its_rows_into_designations(
        self, parsed: dict[ListId, ParseResult]
    ) -> None:
        # The publisher writes one row per name. Subject keys must still be unique, or every
        # alias has become its own subject.
        result = parsed[ListId.UK_SANCTIONS]
        keys = [item.subject_key for item in result.assertions]
        assert len(keys) == len(set(keys))
        assert result.duplicates == 0

    def test_a_vessel_imo_number_that_is_published_is_a_real_one(
        self, parsed: dict[ListId, ParseResult]
    ) -> None:
        from tideline.entity.imo_checksum import is_valid_imo

        # Publishers do print bad IMO numbers and TIDELINE keeps them rather than losing the
        # designation (base.parse_imo), grading them instead. But if most of them stopped
        # checking out, the parser would be reading the wrong column.
        for list_id in MARITIME_LISTS:
            numbers = [item.imo for item in parsed[list_id].assertions if item.imo is not None]
            assert numbers, list_id
            valid = [number for number in numbers if is_valid_imo(number)]
            assert len(valid) > len(numbers) * 0.9, (
                f"{list_id}: {len(valid)} of {len(numbers)} IMO numbers pass their check digit"
            )


class TestTheListThatNeedsTheOwnersAccount:
    """The EU FSF export, which refuses an anonymous request (D-114)."""

    def test_the_eu_list_is_fetched_only_when_a_token_is_configured(self) -> None:
        settings = machine_settings()
        if not settings.eu_sanctions_token.get_secret_value().strip():
            pytest.skip(
                "no TIDELINE_EU_SANCTIONS_TOKEN: the EU FSF download needs the user id of an "
                "account on the EU FSF portal, which is the owner's credential to create"
            )
        snapshot = _download(ListId.EU_SANCTIONS, settings=settings)
        assert len(snapshot.body) > MIN_BYTES
        result = adapter_for(ListId.EU_SANCTIONS).parse(snapshot)
        assert result.seen > 1_000
        assert result.unaccounted == 0

    def test_the_token_is_never_written_into_the_record_of_the_download(self) -> None:
        # A credential in a snapshot's origin is a credential in every manifest entry, evidence
        # pack and log line that quotes one.
        settings = machine_settings()
        if not settings.eu_sanctions_token.get_secret_value().strip():
            pytest.skip("no TIDELINE_EU_SANCTIONS_TOKEN configured")
        snapshot = _download(ListId.EU_SANCTIONS, settings=settings)
        token = settings.eu_sanctions_token.get_secret_value()
        assert "token" not in snapshot.origin
        assert token not in snapshot.origin
        assert token not in str(snapshot.to_row())

    def test_a_company_imo_number_never_becomes_a_hull(self) -> None:
        # The EU labels an IMO company number "IMO (vessel identification)" on records that are
        # plainly shipping companies: 39 of the 41 in this publication. A hull join on one of
        # those files somebody else's sanction against an innocent vessel (D-117).
        from tideline.entity.imo_checksum import is_valid_imo

        settings = machine_settings()
        if not settings.eu_sanctions_token.get_secret_value().strip():
            pytest.skip("no TIDELINE_EU_SANCTIONS_TOKEN configured")
        result = adapter_for(ListId.EU_SANCTIONS).parse(
            _download(ListId.EU_SANCTIONS, settings=settings)
        )
        hulls = [item for item in result.assertions if item.imo is not None]
        assert hulls, "the EU list designates ships; none arrived with an IMO"
        assert all(is_valid_imo(item.imo) for item in hulls), [item.imo for item in hulls]
        kept = [
            item
            for item in result.assertions
            if (item.raw_entry or {}).get("imo_company_number") is not None
        ]
        assert kept, "the company numbers were dropped rather than kept as evidence"
