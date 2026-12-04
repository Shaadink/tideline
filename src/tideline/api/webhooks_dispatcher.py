"""Signed webhooks, and delivering them without lying about it (feature M8).

A webhook is a push into somebody else's system, so the two questions that matter are whether
the receiver can prove the message came from us and whether we can prove we tried.

**Signing.** Every delivery carries ``X-Tideline-Signature: v1=<hex>``, an HMAC-SHA256 over
``<timestamp>.<body>`` with the subscription's secret, plus ``X-Tideline-Timestamp``. The
timestamp is inside the signed material deliberately: signing the body alone lets anyone who
captures one delivery replay it for ever. :func:`verify_signature` is written here as well, and
exported, because a receiver implementing verification from prose gets it wrong - usually by
comparing with ``==``, or by forgetting the timestamp window - and the integration that then
fails is the vendor's problem, not theirs.

**Idempotency.** The event id is derived from what happened rather than generated, so a delivery
retried after a timeout carries the same id as the first attempt and a receiver can deduplicate.
``X-Tideline-Event-Id`` is a documented, stable key.

**Retries.** Deterministic exponential backoff from a fixed schedule, no random jitter, so a test
can assert the attempt times and an operator can predict them. 4xx is not retried - a receiver
rejecting the body will reject it again - except 408 and 429, which are the two that mean "later".
After the schedule is exhausted the delivery goes to a dead letter with every attempt recorded;
it is never dropped, and the subscription is never silently disabled.

**No secret is ever logged.** The dispatcher logs the subscription id, the status and the attempt
number, and nothing from the secret or the signature.
"""

from __future__ import annotations

import hmac
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256
from typing import Any, Final, Protocol

import structlog

from tideline.common.errors import TidelineError
from tideline.common.hashing import sha256_hex
from tideline.common.timeutil import Clock, SystemClock, iso

#: The signature scheme, carried in the header so it can be rotated without guesswork.
SIGNATURE_VERSION: Final[str] = "v1"

#: Headers a receiver reads.
SIGNATURE_HEADER: Final[str] = "X-Tideline-Signature"
TIMESTAMP_HEADER: Final[str] = "X-Tideline-Timestamp"
EVENT_ID_HEADER: Final[str] = "X-Tideline-Event-Id"
EVENT_TYPE_HEADER: Final[str] = "X-Tideline-Event-Type"
ATTEMPT_HEADER: Final[str] = "X-Tideline-Attempt"

#: How far a delivery's timestamp may be from the receiver's clock before it is refused. Five
#: minutes: long enough for ordinary skew and a slow queue, short enough that a captured delivery
#: is not replayable tomorrow.
REPLAY_WINDOW_MS: Final[int] = 5 * 60 * 1000

#: When each attempt happens, in milliseconds after the first. Fixed and jitter-free: an
#: operator should be able to say when the next attempt is, and a test should be able to assert
#: it. Five attempts over about fifteen minutes.
BACKOFF_MS: Final[tuple[int, ...]] = (0, 10_000, 60_000, 300_000, 900_000)

#: Statuses worth trying again. 408 and 429 are the only 4xx that mean "later"; every other 4xx
#: means the receiver will reject the same body again, and retrying it is noise in their logs.
RETRYABLE_STATUSES: Final[frozenset[int]] = frozenset({408, 429, 500, 502, 503, 504})

#: The secret's minimum length. 32 bytes of entropy, stated here rather than assumed.
MIN_SECRET_BYTES: Final[int] = 32

LOG = structlog.get_logger(__name__)


class WebhookError(TidelineError):
    """A webhook could not be prepared or delivered."""

    code = "webhook_error"


class SignatureInvalid(WebhookError):
    """A presented signature does not verify."""

    code = "signature_invalid"


class EventType(StrEnum):
    """What a webhook can be about. One value per thing a customer subscribes to."""

    SCREENING_MATCH = "screening.match"
    SCREENING_POSSIBLE_MATCH = "screening.possible_match"
    SCREENING_CLEARED = "screening.cleared"
    DESIGNATION_ADDED = "sanctions.designation_added"
    DESIGNATION_REMOVED = "sanctions.designation_removed"
    ALERT_RAISED = "detection.alert_raised"
    CASE_DECIDED = "case.decided"
    PORTFOLIO_RESCREENED = "portfolio.rescreened"
    #: A delivery a customer asked for, to prove their endpoint works. Deliberately not
    #: subscribable: a ping is addressed to an endpoint rather than subscribed to, and a customer
    #: who has filtered down to one event type must still be able to test their receiver.
    PING = "webhook.ping"


def canonical_body(payload: Mapping[str, Any]) -> str:
    """Return the exact JSON that is signed and sent.

    Canonical - sorted keys, no incidental whitespace - so the bytes a receiver verifies are the
    bytes we signed, whatever order a dict happened to be built in.
    """
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sign(secret: str, *, timestamp_ms: int, body: str) -> str:
    """Return the signature for one delivery.

    Raises:
        WebhookError: if the secret is too short to be one.
    """
    if len(secret.encode()) < MIN_SECRET_BYTES:
        raise WebhookError(
            "a webhook secret must carry at least 32 bytes", bytes=len(secret.encode())
        )
    material = f"{timestamp_ms}.{body}".encode()
    digest = hmac.new(secret.encode(), material, sha256).hexdigest()
    return f"{SIGNATURE_VERSION}={digest}"


def verify_signature(
    secret: str,
    *,
    signature: str,
    timestamp_ms: int,
    body: str,
    now_ms: int,
    window_ms: int = REPLAY_WINDOW_MS,
) -> bool:
    """Verify a delivery, the way a receiver should.

    Exported so an integration can copy it rather than reimplement it. Two things it does that a
    hand-rolled check usually misses: it compares in constant time, and it refuses a delivery
    whose timestamp is outside the window even when the signature is perfect - otherwise one
    captured delivery is replayable for ever.

    Raises:
        SignatureInvalid: if the timestamp is outside the window, or the signature does not
            match. Raising rather than returning False, so a receiver cannot ignore it by
            accident.
    """
    if abs(now_ms - timestamp_ms) > window_ms:
        raise SignatureInvalid(
            "the delivery timestamp is outside the replay window",
            timestamp_ms=timestamp_ms,
            now_ms=now_ms,
            window_ms=window_ms,
        )
    expected = sign(secret, timestamp_ms=timestamp_ms, body=body)
    if not hmac.compare_digest(expected, signature):
        raise SignatureInvalid("the signature does not verify")
    return True


def event_id_for(*, event_type: EventType, subject: str, moment_ms: int, digest: str) -> str:
    """Return a stable event id.

    Derived from what happened, so a delivery retried after a timeout carries the same id as the
    first attempt and a receiver can deduplicate on it.
    """
    material = "|".join([event_type.value, subject, str(moment_ms), digest]).encode()
    return f"evt_{sha256_hex(material)[:32]}"


@dataclass(frozen=True, slots=True)
class Subscription:
    """Where a customer's events go, and the secret they are signed with."""

    subscription_id: str
    tenant_id: str
    url: str
    secret: str
    events: frozenset[EventType] = field(default_factory=frozenset)
    active: bool = True

    def __post_init__(self) -> None:
        """Check the subscription is deliverable.

        Raises:
            WebhookError: if the URL is not https, or the secret is too short. Plain http is
                refused outright: a signature proves who sent a payload and does nothing to stop
                anybody reading it, and these payloads name vessels a bank is investigating.
        """
        if not self.url.lower().startswith("https://"):
            raise WebhookError(
                "a webhook endpoint must be https", url=self.url, tenant_id=self.tenant_id
            )
        if len(self.secret.encode()) < MIN_SECRET_BYTES:
            raise WebhookError(
                "a webhook secret must carry at least 32 bytes",
                subscription_id=self.subscription_id,
            )

    def wants(self, event_type: EventType) -> bool:
        """True when this subscription asked for *event_type*. Empty means everything.

        A ping is always wanted while the subscription is active: it is how a customer proves
        their receiver verifies signatures, and a filter that blocked it would make the test
        endpoint useless to exactly the customers who configured their filters most carefully.
        """
        if not self.active:
            return False
        return event_type is EventType.PING or not self.events or event_type in self.events

    def to_row(self) -> dict[str, Any]:
        """Return the row form. The secret is never in it."""
        return {
            "subscription_id": self.subscription_id,
            "tenant_id": self.tenant_id,
            "url": self.url,
            "events": sorted(item.value for item in self.events),
            "active": self.active,
        }


@dataclass(frozen=True, slots=True)
class Event:
    """One thing that happened, ready to be delivered."""

    event_id: str
    event_type: EventType
    tenant_id: str
    occurred_at_ms: int
    payload: Mapping[str, Any] = field(default_factory=dict)

    def body(self) -> str:
        """The canonical JSON that is signed and sent."""
        return canonical_body(
            {
                "event_id": self.event_id,
                "event_type": self.event_type.value,
                "occurred_at_ms": self.occurred_at_ms,
                "occurred_at": iso(self.occurred_at_ms),
                "tenant_id": self.tenant_id,
                "data": dict(self.payload),
            }
        )

    def to_row(self) -> dict[str, Any]:
        """Return the row form stored beside a delivery."""
        return {
            "event_id": self.event_id,
            "event_type": self.event_type.value,
            "tenant_id": self.tenant_id,
            "occurred_at_ms": self.occurred_at_ms,
            "occurred_at": iso(self.occurred_at_ms),
        }


def event_for(
    *,
    event_type: EventType,
    tenant_id: str,
    occurred_at_ms: int,
    subject: str,
    payload: Mapping[str, Any],
) -> Event:
    """Build an event with a stable id derived from its own content."""
    body_digest = sha256_hex(canonical_body(payload).encode())
    return Event(
        event_id=event_id_for(
            event_type=event_type, subject=subject, moment_ms=occurred_at_ms, digest=body_digest
        ),
        event_type=event_type,
        tenant_id=tenant_id,
        occurred_at_ms=occurred_at_ms,
        payload=payload,
    )


@dataclass(frozen=True, slots=True)
class Attempt:
    """One attempt at one delivery."""

    number: int
    at_ms: int
    status: int | None
    error: str = ""
    duration_ms: int = 0

    @property
    def delivered(self) -> bool:
        """True when the receiver accepted it."""
        return self.status is not None and 200 <= self.status < 300

    @property
    def retryable(self) -> bool:
        """True when this failure is worth trying again."""
        if self.status is None:
            return True  # a transport error: the receiver may never have seen it
        return self.status in RETRYABLE_STATUSES

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "number": self.number,
            "at_ms": self.at_ms,
            "at": iso(self.at_ms),
            "status": self.status,
            "delivered": self.delivered,
            "retryable": self.retryable,
            "error": self.error,
            "duration_ms": self.duration_ms,
        }


@dataclass(frozen=True, slots=True)
class Delivery:
    """What happened to one event at one subscription."""

    event: Event
    subscription_id: str
    attempts: tuple[Attempt, ...] = ()
    next_attempt_at_ms: int | None = None

    @property
    def delivered(self) -> bool:
        """True when any attempt was accepted."""
        return any(attempt.delivered for attempt in self.attempts)

    @property
    def dead_lettered(self) -> bool:
        """True when the schedule is exhausted and it was never accepted."""
        return not self.delivered and self.next_attempt_at_ms is None and bool(self.attempts)

    @property
    def status(self) -> str:
        """``delivered``, ``retrying`` or ``dead_letter``."""
        if self.delivered:
            return "delivered"
        return "retrying" if self.next_attempt_at_ms is not None else "dead_letter"

    def to_row(self) -> dict[str, Any]:
        """Return the row form a customer can read in the API."""
        return {
            **self.event.to_row(),
            "subscription_id": self.subscription_id,
            "status": self.status,
            "delivered": self.delivered,
            "attempts": [attempt.to_row() for attempt in self.attempts],
            "next_attempt_at_ms": self.next_attempt_at_ms,
        }


class Transport(Protocol):
    """How a delivery actually leaves the process.

    A protocol so the dispatcher can be tested without a network, and so the deployment can use
    httpx while the chaos runner uses a transport that refuses on cue.
    """

    def post(
        self, url: str, *, body: str, headers: Mapping[str, str], timeout_s: float
    ) -> tuple[int | None, str]:
        """Send one request. Return the status and an error string, never raise."""
        ...


class HttpxTransport:
    """The real transport."""

    __slots__ = ("_timeout",)

    def __init__(self, timeout_s: float = 10.0) -> None:
        """Build a transport with a timeout. There is no unbounded wait."""
        self._timeout = timeout_s

    def post(
        self, url: str, *, body: str, headers: Mapping[str, str], timeout_s: float
    ) -> tuple[int | None, str]:
        """Send one request, returning the status or the transport error."""
        import httpx

        try:
            response = httpx.post(
                url,
                content=body.encode(),
                headers={**headers, "Content-Type": "application/json"},
                timeout=timeout_s or self._timeout,
                follow_redirects=False,
            )
        except Exception as exc:
            return None, type(exc).__name__
        return response.status_code, ""


def headers_for(
    subscription: Subscription, event: Event, *, timestamp_ms: int, attempt: int, body: str
) -> dict[str, str]:
    """Return the headers for one attempt."""
    return {
        SIGNATURE_HEADER: sign(subscription.secret, timestamp_ms=timestamp_ms, body=body),
        TIMESTAMP_HEADER: str(timestamp_ms),
        EVENT_ID_HEADER: event.event_id,
        EVENT_TYPE_HEADER: event.event_type.value,
        ATTEMPT_HEADER: str(attempt),
        "User-Agent": "TIDELINE-Webhooks/1",
    }


class Dispatcher:
    """Delivers events to subscriptions, with signatures and a deterministic retry schedule."""

    __slots__ = ("_backoff", "_clock", "_dead", "_timeout", "_transport")

    def __init__(
        self,
        transport: Transport | None = None,
        *,
        clock: Clock | None = None,
        backoff_ms: Sequence[int] = BACKOFF_MS,
        timeout_s: float = 10.0,
    ) -> None:
        """Build a dispatcher.

        Raises:
            WebhookError: if the backoff schedule is empty, which would mean never trying.
        """
        if not backoff_ms:
            raise WebhookError("a retry schedule must have at least one attempt")
        self._transport = HttpxTransport(timeout_s) if transport is None else transport
        self._clock = SystemClock() if clock is None else clock
        self._backoff = tuple(backoff_ms)
        self._timeout = timeout_s
        self._dead: list[Delivery] = []

    @property
    def dead_letters(self) -> tuple[Delivery, ...]:
        """Deliveries that exhausted the schedule. Never dropped, always inspectable."""
        return tuple(self._dead)

    @property
    def attempts_allowed(self) -> int:
        """How many attempts one delivery gets."""
        return len(self._backoff)

    def attempt_once(self, subscription: Subscription, event: Event, *, number: int) -> Attempt:
        """Make one attempt and return what happened. Never raises on a delivery failure."""
        started = self._clock.now_ms()
        body = event.body()
        status, error = self._transport.post(
            subscription.url,
            body=body,
            headers=headers_for(
                subscription, event, timestamp_ms=started, attempt=number, body=body
            ),
            timeout_s=self._timeout,
        )
        finished = self._clock.now_ms()
        LOG.info(
            "webhook_attempt",
            subscription_id=subscription.subscription_id,
            event_id=event.event_id,
            event_type=event.event_type.value,
            attempt=number,
            status=status,
            error=error,
        )
        return Attempt(
            number=number,
            at_ms=started,
            status=status,
            error=error,
            duration_ms=max(0, finished - started),
        )

    def next_attempt_at_ms(self, attempts: Sequence[Attempt]) -> int | None:
        """When the next attempt is due, or None when the schedule is exhausted.

        Exposed so a deployment that spreads attempts over real time - a worker reading a queue -
        uses the same schedule the dispatcher does, rather than inventing a second one.
        """
        if not attempts or len(attempts) >= len(self._backoff):
            return None
        first = attempts[0].at_ms
        return first + self._backoff[len(attempts)]

    def deliver(self, subscription: Subscription, event: Event) -> Delivery:
        """Try to deliver one event, following the retry schedule.

        The dispatcher never sleeps. It runs the attempts the schedule allows and returns a
        finished answer carrying every attempt; a caller that wants the attempts spread over real
        time uses :meth:`attempt_once` with :meth:`next_attempt_at_ms`. A delivery that exhausts
        the schedule, or fails in a way not worth retrying, is recorded in the dead letters and
        never dropped.

        Raises:
            WebhookError: if the subscription did not ask for this event type. Delivering an
                event nobody subscribed to is worse than not delivering it: the customer cannot
                tell which of their filters is wrong.
        """
        if not subscription.wants(event.event_type):
            raise WebhookError(
                "this subscription did not ask for that event",
                subscription_id=subscription.subscription_id,
                event_type=event.event_type.value,
            )
        attempts: list[Attempt] = []
        for number in range(1, len(self._backoff) + 1):
            attempt = self.attempt_once(subscription, event, number=number)
            attempts.append(attempt)
            if attempt.delivered:
                return Delivery(
                    event=event,
                    subscription_id=subscription.subscription_id,
                    attempts=tuple(attempts),
                )
            if not attempt.retryable:
                break
        failed = Delivery(
            event=event,
            subscription_id=subscription.subscription_id,
            attempts=tuple(attempts),
        )
        self._dead.append(failed)
        LOG.warning(
            "webhook_dead_letter",
            subscription_id=subscription.subscription_id,
            event_id=event.event_id,
            attempts=len(attempts),
            last_status=attempts[-1].status if attempts else None,
        )
        return failed

    def fan_out(self, subscriptions: Sequence[Subscription], event: Event) -> tuple[Delivery, ...]:
        """Deliver one event to every subscription that asked for it.

        One failing receiver never prevents another from being told: each delivery is
        independent, and the failures end up in the dead letters.
        """
        out: list[Delivery] = []
        for subscription in subscriptions:
            if not subscription.wants(event.event_type):
                continue
            out.append(self.deliver(subscription, event))
        return tuple(out)


def event_type_for_decision(decision: str) -> EventType:
    """Return the event a screening decision is published as."""
    if decision == "MATCH":
        return EventType.SCREENING_MATCH
    if decision == "POSSIBLE_MATCH":
        return EventType.SCREENING_POSSIBLE_MATCH
    return EventType.SCREENING_CLEARED
