"""Keeping the sanctions publications themselves (features M1 and M4).

A sanctions answer is only as defensible as the file it came from. The ledger stores assertions;
this module stores the publications those assertions were parsed out of, each under its own
sha256, with a hash-chained manifest recording when it was fetched and from where.

That is what makes the bitemporal answer provable rather than merely stated: when a customer asks
why TIDELINE said on 3 December that a hull was clean, the answer is a file, its digest, and a
manifest entry whose chain nobody can rewrite without breaking every entry after it.

Fetching is explicit and separate from everything else here. Nothing in the library reaches the
network on import, on construction, or as a side effect of a parse: :func:`fetch_snapshot` is the
only function that opens a connection, and it is called by the ingest job and by nothing else.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx

from tideline.common.config import Settings, get_settings
from tideline.common.errors import TidelineError
from tideline.common.hashing import hash_chain, verify_hash_chain
from tideline.common.licences import SourceFidelity
from tideline.common.net import request_headers
from tideline.common.timeutil import Clock, SystemClock
from tideline.reference.sanctions.base import SanctionsAdapter, SanctionsSnapshot
from tideline.reference.sanctions.eu import EuSanctionsAdapter
from tideline.reference.sanctions.models import ListId
from tideline.reference.sanctions.ofac import OfacAdapter
from tideline.reference.sanctions.uk import UkSanctionsAdapter
from tideline.reference.sanctions.un import UnSanctionsAdapter

#: Which settings field carries each list's published URL.
URL_SETTINGS: Final[Mapping[ListId, str]] = {
    ListId.OFAC_SDN: "ofac_sdn_url",
    ListId.OFAC_CONS: "ofac_cons_url",
    ListId.UK_SANCTIONS: "uk_sanctions_url",
    ListId.EU_SANCTIONS: "eu_sanctions_url",
    ListId.UN_SANCTIONS: "un_sanctions_url",
}

#: The file extension each list is stored under, for the benefit of anyone browsing the cache.
EXTENSIONS: Final[Mapping[ListId, str]] = {
    ListId.OFAC_SDN: "xml",
    ListId.OFAC_CONS: "xml",
    ListId.UK_SANCTIONS: "csv",
    ListId.EU_SANCTIONS: "xml",
    ListId.UN_SANCTIONS: "xml",
}

#: Name of the manifest inside the store.
MANIFEST_NAME: Final[str] = "manifest.jsonl"


class SnapshotError(TidelineError):
    """A snapshot could not be fetched or read."""

    code = "snapshot_error"


def adapter_for(list_id: ListId) -> SanctionsAdapter:
    """Return the adapter that reads this list."""
    match list_id:
        case ListId.OFAC_SDN | ListId.OFAC_CONS:
            return OfacAdapter(list_id=list_id)
        case ListId.UK_SANCTIONS:
            return UkSanctionsAdapter()
        case ListId.EU_SANCTIONS:
            return EuSanctionsAdapter()
        case ListId.UN_SANCTIONS:
            return UnSanctionsAdapter()


def url_for(list_id: ListId, *, settings: Settings | None = None) -> str:
    """Return the configured publication URL for a list, as published and without any credential.

    The URLs are configuration, never code: publishers move their files, and a hard-coded URL
    would make that a release rather than an environment variable. This is where that bites -
    three of the five URLs this project shipped with had moved or closed by December 2026 (D-109,
    D-113, D-114).

    This is the URL that gets recorded as a snapshot's origin, so it is deliberately the clean
    one: see :func:`request_url` for the one that carries a token.

    Raises:
        SnapshotError: if no URL is configured for this list.
    """
    resolved = get_settings() if settings is None else settings
    value = getattr(resolved, URL_SETTINGS[list_id], "")
    if not value:
        raise SnapshotError("no URL configured for this list", list_id=str(list_id))
    return str(value)


def request_url(list_id: ListId, *, settings: Settings | None = None) -> str:
    """Return the URL to actually request, with whatever credential the publisher demands.

    The EU is the one list of the five that is not anonymously downloadable: the FSF download
    refuses a request with no ``token``, and the token is the user id of an account on the EU FSF
    portal. A credential does not belong in a stored provenance record, so it is added here, to
    the request alone, and never to the origin a snapshot carries (D-114).

    Raises:
        SnapshotError: if the list needs a token and none is configured.
    """
    resolved = get_settings() if settings is None else settings
    url = url_for(list_id, settings=resolved)
    if list_id is not ListId.EU_SANCTIONS:
        return url
    token = resolved.eu_sanctions_token.get_secret_value().strip()
    if not token:
        raise SnapshotError(
            "the EU list needs TIDELINE_EU_SANCTIONS_TOKEN: the FSF download refuses an "
            "anonymous request, and the token is the user id of an EU FSF portal account",
            list_id=str(list_id),
            url=url,
        )
    return f"{url}{'&' if '?' in url else '?'}token={token}"


@dataclass(frozen=True, slots=True)
class StoredSnapshot:
    """One publication on disk, with the manifest entry that vouches for it."""

    path: Path
    entry: Mapping[str, Any]

    @property
    def digest(self) -> str:
        """The sha256 of the stored file, as the manifest recorded it."""
        return str(self.entry["snapshot_hash"])

    @property
    def list_id(self) -> ListId:
        """Which list this publication belongs to."""
        return ListId(str(self.entry["list_id"]))

    def load(self) -> SanctionsSnapshot:
        """Rebuild the snapshot from disk, checking it is still the file that was stored.

        Raises:
            SnapshotError: if the bytes on disk no longer hash to what the manifest recorded.
        """
        snapshot = SanctionsSnapshot(
            list_id=self.list_id,
            body=self.path.read_bytes(),
            fetched_ts_ms=int(self.entry["fetched_ts_ms"]),
            fidelity=SourceFidelity(str(self.entry["fidelity"])),
            published_ms=self.entry.get("published_ms"),
            origin=str(self.entry.get("origin", "")),
        )
        if snapshot.digest != self.digest:
            raise SnapshotError(
                "stored sanctions snapshot does not match its manifest digest",
                path=str(self.path),
                expected=self.digest,
                got=snapshot.digest,
            )
        return snapshot


class SnapshotStore:
    """Holds every publication TIDELINE has ingested, addressed by its digest."""

    __slots__ = ("_root",)

    def __init__(self, root: Path | None = None) -> None:
        """Create a store under *root*, defaulting to ``<data_dir>/sanctions``."""
        self._root = (
            get_settings().path_in_data("sanctions", "manifest.jsonl").parent
            if root is None
            else root
        )
        self._root.mkdir(parents=True, exist_ok=True)

    @property
    def root(self) -> Path:
        """Where the publications are kept."""
        return self._root

    @property
    def manifest_path(self) -> Path:
        """The hash-chained manifest."""
        return self._root / MANIFEST_NAME

    def path_for(self, list_id: ListId, digest: str) -> Path:
        """Return the path one publication is stored at."""
        return self._root / str(list_id) / f"{digest[:16]}.{EXTENSIONS[list_id]}"

    def save(self, snapshot: SanctionsSnapshot) -> StoredSnapshot:
        """Store a publication and record it in the manifest.

        Storing the same publication twice is a no-op with a second manifest entry: the file is
        content-addressed, so the bytes are written once, but the fact that it was fetched again
        is itself worth recording - it is the evidence that nothing changed that day.
        """
        path = self.path_for(snapshot.list_id, snapshot.digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(snapshot.body)
        entry = dict(snapshot.to_row())
        entry["path"] = str(path.relative_to(self._root).as_posix())
        previous = self._head()
        entry["prev_hash"] = previous
        entry["row_hash"] = hash_chain(previous, _payload(entry))
        with self.manifest_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
        return StoredSnapshot(path=path, entry=entry)

    def entries(self, list_id: ListId | None = None) -> tuple[Mapping[str, Any], ...]:
        """Return the manifest entries, oldest first, optionally for one list."""
        if not self.manifest_path.exists():
            return ()
        rows = [
            json.loads(line)
            for line in self.manifest_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if list_id is None:
            return tuple(rows)
        return tuple(row for row in rows if row.get("list_id") == str(list_id))

    def latest(self, list_id: ListId) -> StoredSnapshot | None:
        """Return the most recently fetched publication of a list, or None."""
        rows = self.entries(list_id)
        if not rows:
            return None
        newest = max(rows, key=lambda row: int(row["fetched_ts_ms"]))
        return StoredSnapshot(path=self._root / str(newest["path"]), entry=newest)

    def history(self, list_id: ListId) -> tuple[StoredSnapshot, ...]:
        """Return every stored publication of a list, oldest fetch first."""
        rows = sorted(self.entries(list_id), key=lambda row: int(row["fetched_ts_ms"]))
        return tuple(StoredSnapshot(path=self._root / str(row["path"]), entry=row) for row in rows)

    def verify(self) -> int:
        """Verify the manifest chain and every file it names, returning entries checked.

        Raises:
            SnapshotError: if a file is missing or no longer matches its recorded digest.
            ProofFailure: if the chain itself has been altered.
        """
        rows = [dict(row) for row in self.entries()]
        checked = verify_hash_chain(
            [
                {
                    "prev_hash": row["prev_hash"],
                    "row_hash": row["row_hash"],
                    "payload": _payload(row),
                }
                for row in rows
            ]
        )
        for row in rows:
            stored = StoredSnapshot(path=self._root / str(row["path"]), entry=row)
            if not stored.path.exists():
                raise SnapshotError(
                    "a manifest entry names a file that is no longer there",
                    path=str(stored.path),
                )
            stored.load()
        return checked

    def _head(self) -> str | None:
        """Return the last entry's hash, or None for an empty manifest."""
        rows = self.entries()
        if not rows:
            return None
        return str(rows[-1]["row_hash"])


def _payload(row: Mapping[str, Any]) -> dict[str, Any]:
    """Return a manifest row without the chain fields, which are not part of what it says."""
    return {key: value for key, value in row.items() if key not in ("prev_hash", "row_hash")}


def fetch_snapshot(
    list_id: ListId,
    *,
    client: httpx.Client | None = None,
    settings: Settings | None = None,
    clock: Clock | None = None,
    store: SnapshotStore | None = None,
    timeout_seconds: float = 60.0,
) -> SanctionsSnapshot:
    """Download one list from its publisher and store it.

    The only function in this package that opens a network connection. The snapshot it returns is
    marked ``OFFICIAL_REGISTER`` because it came from the publisher's own URL; a file produced any
    other way keeps whatever fidelity its producer gave it.

    Raises:
        SnapshotError: if the publisher does not answer with a usable file.
    """
    resolved_clock = SystemClock() if clock is None else clock
    url = url_for(list_id, settings=settings)
    # The token, if this list needs one, goes on the request and not on the record of it.
    requested = request_url(list_id, settings=settings)
    owns_client = client is None
    http = (
        httpx.Client(timeout=timeout_seconds, follow_redirects=True) if client is None else client
    )
    try:
        response = http.get(requested, headers=request_headers())
        response.raise_for_status()
        body = response.content
    except httpx.HTTPError as exc:
        raise SnapshotError(
            "could not fetch a sanctions publication",
            list_id=str(list_id),
            url=url,
            detail=str(exc),
        ) from exc
    finally:
        if owns_client:
            http.close()

    if not body:
        raise SnapshotError("publisher returned an empty file", list_id=str(list_id), url=url)

    snapshot = SanctionsSnapshot(
        list_id=list_id,
        body=body,
        fetched_ts_ms=resolved_clock.now_ms(),
        fidelity=SourceFidelity.OFFICIAL_REGISTER,
        origin=url,
    )
    if store is not None:
        store.save(snapshot)
    return snapshot
