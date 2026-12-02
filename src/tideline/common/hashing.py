"""Deterministic identity and digest functions (architecture rules 4 and 5).

Everything in this module must be **bit-identical across Python, Spark and DuckDB**, because the
three-pillar proof compares values computed by all three. That forces four choices, each of which
is tested in :mod:`tests.property.test_hashing_props`:

1. **Fixed-point integers, never floats, inside a hash.** Latitude and longitude are quantised to
   1e-5 degrees (about 1.1 m at the equator), speed to 0.1 kn and course to 0.1 deg. Float text
   formatting differs between runtimes; integers do not.
2. **Half-up rounding, explicitly.** Python's :func:`round` is banker's rounding (0.5 to even),
   Spark's ``ROUND`` is half-up. ``-0.000005`` must not become ``-0`` in one engine and ``0`` in
   another, so :func:`quantise` implements half-away-from-zero itself using
   :class:`~decimal.Decimal`.
3. **The receiver is excluded from ``event_id``.** The same physical transmission observed by two
   receivers is one event, so two deliveries collapse to one ``event_id`` and the second is a
   ``DUPLICATE`` rather than a new fact.
4. **Canonical JSON for ``payload_hash``.** Sorted keys, no whitespace, UTF-8, ``None`` dropped,
   floats rendered through the same quantisation. Two receivers sending the same semantic payload
   with different key order produce the same hash, so they do not trigger a false
   ``ID_COLLISION``.

``ID_COLLISION`` is the interesting case: the same ``event_id`` arriving with a *different*
``payload_hash`` means two different payloads claim to be the same event. That is never dropped
and never merged; it is recorded as its own disposition.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any, Final

import orjson

#: Length of an ``event_id``: the first 32 hex characters (128 bits) of a sha256 digest.
EVENT_ID_LENGTH: Final[int] = 32

#: Token used in a hash input where a numeric field is absent. A missing value must not hash the
#: same as zero: a vessel reporting 0.0 kn is moored, one reporting nothing is unknown.
MISSING: Final[str] = "NA"

#: Quantisation scales for the ``event_id`` inputs (architecture rule 4).
LATLON_SCALE: Final[int] = 100_000  # 1e-5 degrees
SOG_SCALE: Final[int] = 10  # 0.1 knots
COG_SCALE: Final[int] = 10  # 0.1 degrees

_FIELD_SEPARATOR: Final[str] = "|"


def quantise(value: float | int | Decimal, scale: int) -> int:
    """Return ``round_half_up(value * scale)`` as an exact integer.

    Uses :class:`~decimal.Decimal` so the result does not depend on binary float representation,
    and half-away-from-zero so it matches Spark SQL and DuckDB ``ROUND``.

    Args:
        value: the number to quantise.
        scale: the multiplier, for example 100000 for 1e-5 degree precision.

    Raises:
        ValueError: if *scale* is not positive.
    """
    if scale <= 0:
        raise ValueError(f"scale must be positive, got {scale}")
    with localcontext() as ctx:
        ctx.prec = 34  # decimal128: more than enough for AIS magnitudes
        scaled = Decimal(str(value)) * Decimal(scale)
        return int(scaled.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _numeric_token(value: float | int | None, scale: int) -> str:
    """Render one numeric hash component, or :data:`MISSING` when absent."""
    if value is None:
        return MISSING
    return str(quantise(value, scale))


def sha256_hex(data: bytes) -> str:
    """Return the lowercase hex sha256 digest of *data*."""
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    """Return the lowercase hex sha256 digest of *text* encoded as UTF-8."""
    return sha256_hex(text.encode("utf-8"))


def canonical_json(payload: Mapping[str, Any]) -> bytes:
    """Serialise *payload* to canonical JSON bytes.

    Canonical means: keys sorted, no insignificant whitespace, UTF-8, and ``None`` values removed
    at every level. Removing nulls is what makes a sparse payload from one receiver hash the same
    as an explicit-null payload from another.
    """
    return orjson.dumps(_strip_nulls(payload), option=orjson.OPT_SORT_KEYS)


def _strip_nulls(value: Any) -> Any:
    """Recursively drop ``None`` values from mappings, preserving list positions."""
    if isinstance(value, Mapping):
        return {key: _strip_nulls(item) for key, item in value.items() if item is not None}
    if isinstance(value, (list, tuple)):
        return [_strip_nulls(item) for item in value]
    if isinstance(value, Decimal):
        return str(value)
    return value


def payload_hash(payload: Mapping[str, Any]) -> str:
    """Return the sha256 of the canonical payload (architecture rule 4)."""
    return sha256_hex(canonical_json(payload))


def event_id(
    *,
    source: str,
    mmsi: int | str,
    event_ts_ms: int,
    lat: float | None,
    lon: float | None,
    sog: float | None = None,
    cog: float | None = None,
) -> str:
    """Return the deterministic ``event_id`` for an AIS position delivery.

    The hash input is, joined by ``|``::

        source | mmsi | event_ts_ms | lat*1e5 | lon*1e5 | sog*10 | cog*10

    The receiver is deliberately **not** part of the input (architecture rule 4), so the same
    transmission seen twice yields one id.

    Args:
        source: the feed id, for example ``digitraffic`` — not the receiver station.
        mmsi: the Maritime Mobile Service Identity as reported.
        event_ts_ms: event time in epoch milliseconds.
        lat: latitude in degrees, or None when the message carries no position.
        lon: longitude in degrees, or None.
        sog: speed over ground in knots, or None.
        cog: course over ground in degrees, or None.

    Returns:
        The first 32 hex characters of the sha256 digest.
    """
    parts: Sequence[str] = (
        source,
        str(mmsi),
        str(int(event_ts_ms)),
        _numeric_token(lat, LATLON_SCALE),
        _numeric_token(lon, LATLON_SCALE),
        _numeric_token(sog, SOG_SCALE),
        _numeric_token(cog, COG_SCALE),
    )
    return sha256_text(_FIELD_SEPARATOR.join(parts))[:EVENT_ID_LENGTH]


def alert_id(*, vessel: str, event_window: str, rule_version: str) -> str:
    """Return the idempotent ``alert_id`` (architecture rule 5).

    ``sha256(vessel|event_window|rule_version)``. Because the inputs are all event-time facts,
    replaying the same traffic produces the same id, which is what lets every sink MERGE on
    ``(alert_id, code, alert_version)`` and still show zero duplicate business effects.

    Args:
        vessel: the stable vessel key (IMO when known, otherwise ``mmsi:<value>``).
        event_window: the detector's event-time window, for example
            ``2026-12-02T04:00:00.000Z/2026-12-02T06:30:00.000Z``.
        rule_version: the version of the rule set that fired.
    """
    return sha256_text(_FIELD_SEPARATOR.join((vessel, event_window, rule_version)))


def stable_key(*parts: object) -> str:
    """Return a deterministic 32-hex key over arbitrary parts.

    Used for synthetic-but-stable identifiers (case ids, share tokens, proof run ids) where the
    value must be reproducible from its inputs but has no architectural definition of its own.
    """
    rendered = _FIELD_SEPARATOR.join("" if part is None else str(part) for part in parts)
    return sha256_text(rendered)[:EVENT_ID_LENGTH]


def multiset_digest(items: Iterable[str]) -> str:
    """Return an order-independent digest of a multiset of strings (pillar 2).

    Duplicate-effect detection needs a digest that is **insensitive to order** (two runs may emit
    alerts in different sequences) but **sensitive to multiplicity** (emitting an alert twice must
    change the digest). Sorting the per-item digests achieves both: it is commutative, and a
    repeated item contributes twice.

    A length prefix is folded in so that the multisets ``{"ab"}`` and ``{"a", "b"}`` cannot
    collide.
    """
    digests = sorted(sha256_text(item) for item in items)
    accumulator = hashlib.sha256()
    accumulator.update(str(len(digests)).encode("ascii"))
    for digest in digests:
        accumulator.update(b"\x1f")
        accumulator.update(digest.encode("ascii"))
    return accumulator.hexdigest()


def digest_of_mapping(mapping: Mapping[str, Any]) -> str:
    """Return a canonical digest of a mapping, for proof receipts and manifests."""
    return payload_hash(mapping)


def hash_chain(previous: str | None, record: Mapping[str, Any]) -> str:
    """Return the next link of a tamper-evident hash chain.

    Used by the append-only audit trail: each row stores ``prev_hash`` and ``row_hash``, so any
    alteration or deletion inside the chain is detectable by recomputation.

    Args:
        previous: the preceding row's ``row_hash``, or None for the first row.
        record: the row's canonical content.
    """
    genesis = previous if previous is not None else "0" * 64
    return sha256_text(genesis + ":" + payload_hash(record))


def verify_hash_chain(rows: Sequence[Mapping[str, Any]]) -> int:
    """Verify a hash chain and return the number of rows checked.

    Each row must carry ``prev_hash``, ``row_hash`` and a ``payload`` mapping.

    Raises:
        ValueError: at the first row whose recomputed hash does not match, naming its index.
    """
    previous: str | None = None
    for index, row in enumerate(rows):
        payload = row.get("payload")
        if not isinstance(payload, Mapping):
            raise ValueError(f"row {index} has no payload mapping")
        claimed_prev = row.get("prev_hash")
        if claimed_prev != previous:
            raise ValueError(
                f"row {index} claims prev_hash {claimed_prev!r} but the chain is at {previous!r}"
            )
        expected = hash_chain(previous, payload)
        if row.get("row_hash") != expected:
            raise ValueError(f"row {index} row_hash does not match its content")
        previous = expected
    return len(rows)
