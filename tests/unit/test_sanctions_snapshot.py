"""Module 8: keeping the publications themselves (features M1 and M4).

The ledger's answers are only defensible if the files behind them are still there and still what
they were. This is the store that keeps them, content-addressed, with a hash-chained manifest -
and the tests are mostly about what happens when someone changes a stored file, because a store
that cannot notice that is just a directory.

No test here opens a socket. :func:`fetch_snapshot` is exercised through an httpx mock transport,
which is the only way to prove what it does with a redirect, an error status or an empty body
without depending on a publisher being up.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from tideline.common.config import Settings
from tideline.common.errors import ProofFailure
from tideline.common.licences import SourceFidelity
from tideline.common.net import USER_AGENT
from tideline.common.timeutil import FixedClock, from_epoch_ms
from tideline.reference.sanctions.base import SanctionsSnapshot
from tideline.reference.sanctions.models import ListId
from tideline.reference.sanctions.ofac import OfacAdapter
from tideline.reference.sanctions.snapshot import (
    SnapshotError,
    SnapshotStore,
    adapter_for,
    fetch_snapshot,
    request_url,
    url_for,
)
from tideline.reference.sanctions.uk import UkSanctionsAdapter

pytestmark = pytest.mark.unit

FETCHED_MS = 1_795_840_800_000
BODY = b"<sdnList><sdnEntry><uid>1</uid><lastName>A</lastName></sdnEntry></sdnList>"


def snapshot(body: bytes = BODY, *, fetched_ts_ms: int = FETCHED_MS) -> SanctionsSnapshot:
    """A snapshot that never came from the network."""
    return SanctionsSnapshot(
        list_id=ListId.OFAC_SDN,
        body=body,
        fetched_ts_ms=fetched_ts_ms,
        fidelity=SourceFidelity.SYNTHETIC,
        origin="fixture",
    )


class TestSnapshot:
    """The publication as a value."""

    def test_the_digest_is_of_the_file_as_published(self) -> None:
        # Bytes, not text: a decoding choice made on the way in would change the hash, and the
        # hash is what every assertion points at.
        assert snapshot().digest == snapshot(BODY).digest
        assert snapshot().digest != snapshot(BODY + b" ").digest
        assert len(snapshot().digest) == 64

    def test_a_file_on_disk_is_synthetic_until_something_says_otherwise(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "sdn.xml"
        path.write_bytes(BODY)
        loaded = SanctionsSnapshot.from_path(
            path, list_id=ListId.OFAC_SDN, fetched_ts_ms=FETCHED_MS
        )
        assert loaded.fidelity is SourceFidelity.SYNTHETIC
        assert loaded.is_synthetic
        assert loaded.origin == str(path)

    def test_a_stray_bad_byte_does_not_lose_the_file(self) -> None:
        # Real publications have carried mis-encoded characters. One bad byte must not cost a
        # whole list.
        broken = snapshot(BODY + b"\xff")
        assert "sdnList" in broken.text


class TestStore:
    """What is kept, and how it is vouched for."""

    def test_a_publication_is_stored_under_its_digest(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path)
        stored = store.save(snapshot())
        assert stored.path.exists()
        assert stored.digest[:16] in stored.path.name
        assert stored.load().body == BODY

    def test_the_manifest_records_every_fetch(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path)
        store.save(snapshot())
        store.save(snapshot(fetched_ts_ms=FETCHED_MS + 86_400_000))
        entries = store.entries(ListId.OFAC_SDN)
        # The bytes are written once; the fact that the file was fetched again is still recorded,
        # because "nothing changed today" is evidence a compliance desk needs.
        assert len(entries) == 2
        assert len(list(tmp_path.glob("ofac_sdn/*.xml"))) == 1

    def test_the_latest_fetch_is_findable(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path)
        store.save(snapshot())
        store.save(snapshot(body=BODY + b"<!-- later -->", fetched_ts_ms=FETCHED_MS + 1))
        latest = store.latest(ListId.OFAC_SDN)
        assert latest is not None
        assert latest.load().body.endswith(b"<!-- later -->")
        assert len(store.history(ListId.OFAC_SDN)) == 2

    def test_a_list_never_fetched_has_no_latest(self, tmp_path: Path) -> None:
        assert SnapshotStore(tmp_path).latest(ListId.UN_SANCTIONS) is None

    def test_an_empty_store_verifies(self, tmp_path: Path) -> None:
        assert SnapshotStore(tmp_path).verify() == 0

    def test_a_store_of_several_lists_verifies(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path)
        store.save(snapshot())
        store.save(
            SanctionsSnapshot(
                list_id=ListId.UN_SANCTIONS,
                body=b"<CONSOLIDATED_LIST/>",
                fetched_ts_ms=FETCHED_MS,
                fidelity=SourceFidelity.SYNTHETIC,
            )
        )
        assert store.verify() == 2


class TestTampering:
    """What the store notices."""

    def test_an_edited_file_is_caught(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path)
        stored = store.save(snapshot())
        stored.path.write_bytes(BODY.replace(b"<lastName>A", b"<lastName>B"))
        with pytest.raises(SnapshotError, match="does not match its manifest digest"):
            stored.load()
        with pytest.raises(SnapshotError):
            store.verify()

    def test_a_deleted_file_is_caught(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path)
        stored = store.save(snapshot())
        stored.path.unlink()
        with pytest.raises(SnapshotError, match="no longer there"):
            store.verify()

    def test_an_edited_manifest_breaks_the_chain(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path)
        store.save(snapshot())
        store.save(snapshot(fetched_ts_ms=FETCHED_MS + 1))
        text = store.manifest_path.read_text(encoding="utf-8")
        store.manifest_path.write_text(
            text.replace(str(FETCHED_MS + 1), str(FETCHED_MS + 999)), encoding="utf-8"
        )
        with pytest.raises((ValueError, ProofFailure)):
            store.verify()

    def test_a_removed_manifest_entry_breaks_the_chain(self, tmp_path: Path) -> None:
        # The interesting attack: drop the day we knew something inconvenient.
        store = SnapshotStore(tmp_path)
        store.save(snapshot())
        store.save(snapshot(body=BODY + b"<!-- two -->", fetched_ts_ms=FETCHED_MS + 1))
        store.save(snapshot(body=BODY + b"<!-- three -->", fetched_ts_ms=FETCHED_MS + 2))
        lines = store.manifest_path.read_text(encoding="utf-8").splitlines()
        store.manifest_path.write_text("\n".join([lines[0], lines[2]]) + "\n", encoding="utf-8")
        with pytest.raises((ValueError, ProofFailure)):
            store.verify()


class TestFetching:
    """The one function that opens a connection."""

    def _client(self, handler: object) -> httpx.Client:
        """A client whose transport is a function, not a socket."""
        return httpx.Client(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]

    def test_a_fetched_file_is_an_official_register(self, tmp_path: Path) -> None:
        # Only something that actually downloaded from the publisher may say so.
        client = self._client(lambda request: httpx.Response(200, content=BODY))
        store = SnapshotStore(tmp_path)
        fetched = fetch_snapshot(
            ListId.OFAC_SDN,
            client=client,
            clock=FixedClock(from_epoch_ms(FETCHED_MS)),
            store=store,
        )
        assert fetched.fidelity is SourceFidelity.OFFICIAL_REGISTER
        assert fetched.fetched_ts_ms == FETCHED_MS
        assert fetched.origin == url_for(ListId.OFAC_SDN)
        assert store.latest(ListId.OFAC_SDN) is not None

    def test_a_publisher_error_is_reported_not_swallowed(self) -> None:
        client = self._client(lambda request: httpx.Response(503))
        with pytest.raises(SnapshotError, match="could not fetch"):
            fetch_snapshot(
                ListId.OFAC_CONS, client=client, clock=FixedClock(from_epoch_ms(FETCHED_MS))
            )

    def test_this_client_says_what_it_is(self) -> None:
        # Every one of these publishers is somebody else's infrastructure, given away free.
        seen: dict[str, str] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update({key.lower(): value for key, value in request.headers.items()})
            return httpx.Response(200, content=BODY)

        fetch_snapshot(
            ListId.UN_SANCTIONS,
            client=self._client(handler),
            clock=FixedClock(from_epoch_ms(FETCHED_MS)),
        )
        assert seen["user-agent"] == USER_AGENT
        assert "@" not in USER_AGENT, "a user agent is not a place for anybody's identity"

    def test_an_empty_file_is_refused(self) -> None:
        # A publisher answering 200 with nothing would otherwise delist their entire list.
        client = self._client(lambda request: httpx.Response(200, content=b""))
        with pytest.raises(SnapshotError, match="empty file"):
            fetch_snapshot(
                ListId.UK_SANCTIONS, client=client, clock=FixedClock(from_epoch_ms(FETCHED_MS))
            )

    def test_nothing_is_stored_when_the_fetch_fails(self, tmp_path: Path) -> None:
        store = SnapshotStore(tmp_path)
        client = self._client(lambda request: httpx.Response(404))
        with pytest.raises(SnapshotError):
            fetch_snapshot(
                ListId.UN_SANCTIONS,
                client=client,
                clock=FixedClock(from_epoch_ms(FETCHED_MS)),
                store=store,
            )
        assert store.entries() == ()


class TestTheListThatNeedsACredential:
    """The EU FSF download, which refuses an anonymous request (D-114)."""

    def test_without_a_token_the_fetch_refuses_before_it_connects(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never called
            raise AssertionError("no request should be made without a token")

        with pytest.raises(SnapshotError, match="TIDELINE_EU_SANCTIONS_TOKEN"):
            fetch_snapshot(
                ListId.EU_SANCTIONS,
                client=httpx.Client(transport=httpx.MockTransport(handler)),
                clock=FixedClock(from_epoch_ms(FETCHED_MS)),
            )

    def test_the_token_goes_on_the_request_and_never_on_the_record(self) -> None:
        # A credential written into a snapshot's origin is a credential in every manifest, every
        # evidence pack and every log line that quotes one.
        settings = Settings(eu_sanctions_token="portal-user-id")
        requested: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requested.append(str(request.url))
            return httpx.Response(200, content=BODY)

        fetched = fetch_snapshot(
            ListId.EU_SANCTIONS,
            client=httpx.Client(transport=httpx.MockTransport(handler)),
            clock=FixedClock(from_epoch_ms(FETCHED_MS)),
            settings=settings,
        )
        assert "token=portal-user-id" in requested[0]
        assert "token" not in fetched.origin
        assert fetched.origin == url_for(ListId.EU_SANCTIONS, settings=settings)

    def test_no_other_list_is_given_a_token(self) -> None:
        settings = Settings(eu_sanctions_token="portal-user-id")
        for list_id in ListId:
            if list_id is ListId.EU_SANCTIONS:
                continue
            assert request_url(list_id, settings=settings) == url_for(list_id, settings=settings)


class TestWiring:
    """Each list reaches its own adapter and its own URL."""

    @pytest.mark.parametrize("list_id", list(ListId))
    def test_every_list_has_an_adapter_and_a_url(self, list_id: ListId) -> None:
        adapter = adapter_for(list_id)
        assert adapter.list_id is list_id
        assert adapter.source == str(list_id)
        assert adapter.licence_id
        assert url_for(list_id).startswith("https://")

    def test_the_ofac_lists_share_one_parser_and_the_others_do_not(self) -> None:
        assert isinstance(adapter_for(ListId.OFAC_SDN), OfacAdapter)
        assert isinstance(adapter_for(ListId.OFAC_CONS), OfacAdapter)
        assert isinstance(adapter_for(ListId.UK_SANCTIONS), UkSanctionsAdapter)

    def test_every_list_names_its_publisher(self) -> None:
        assert ListId.OFAC_SDN.publisher == "US Treasury OFAC"
        assert ListId.UN_SANCTIONS.publisher == "UN Security Council"
        assert all(item.publisher for item in ListId)
