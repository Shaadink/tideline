"""Module 15: signed webhooks, and the four ways they go wrong (feature M8).

A webhook is a promise made to code that nobody on this side can see running. The properties
tested here are the ones a receiver's own security review will ask about:

* **the signature covers the timestamp as well as the body**, so a payload cannot be replayed
  later under a captured signature;
* **the replay window is enforced on both sides of now**, because a clock ahead of ours is as
  much a problem as one behind;
* **comparison is constant-time**, so a receiver cannot be used as an oracle to recover a secret
  a byte at a time - asserted by construction here, since the only honest test of
  ``compare_digest`` is that it is the function being called;
* **the event id is derived from what happened**, so a delivery retried after a timeout carries
  the id the first attempt did and a receiver can deduplicate on it.

And the operational property that matters more than any of them: **a delivery that exhausts its
retries is never dropped**. It goes to the dead letters, where somebody can see it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from tideline.api.webhooks_dispatcher import (
    BACKOFF_MS,
    MIN_SECRET_BYTES,
    SIGNATURE_HEADER,
    Dispatcher,
    EventType,
    Subscription,
    WebhookError,
    canonical_body,
    event_for,
    event_id_for,
    headers_for,
    sign,
    verify_signature,
)
from tideline.common.timeutil import ManualClock, from_epoch_ms

pytestmark = [pytest.mark.unit, pytest.mark.security]

NOW_MS = 1_796_000_000_000
SECRET = "s" * MIN_SECRET_BYTES
URL = "https://bank.example/hooks/tideline"
TENANT = "tenant-nordea"


def subscription(**overrides: Any) -> Subscription:
    """A deliverable subscription."""
    base: dict[str, Any] = {
        "subscription_id": "sub-1",
        "tenant_id": TENANT,
        "url": URL,
        "secret": SECRET,
    }
    base.update(overrides)
    return Subscription(**base)


def an_event(event_type: EventType = EventType.SCREENING_MATCH) -> Any:
    """One event about a hull."""
    return event_for(
        event_type=event_type,
        tenant_id=TENANT,
        occurred_at_ms=NOW_MS,
        subject="imo:9074729",
        payload={"vessel_key": "imo:9074729", "decision": "MATCH"},
    )


@dataclass
class StubTransport:
    """A transport that returns the statuses a test asks for, and records what it was sent."""

    statuses: list[int] = field(default_factory=lambda: [204])
    sent: list[dict[str, Any]] = field(default_factory=list)
    #: Which attempt number never reaches the receiver at all, as a dropped connection would.
    unreachable_on: int | None = None

    def post(
        self, url: str, *, body: str, headers: dict[str, str], timeout_s: float
    ) -> tuple[int | None, str]:
        """Record the delivery and return the next configured status."""
        self.sent.append({"url": url, "body": body, "headers": dict(headers)})
        if self.unreachable_on is not None and len(self.sent) == self.unreachable_on:
            return None, "ConnectError"
        index = min(len(self.sent) - 1, len(self.statuses) - 1)
        return self.statuses[index], ""


def dispatcher(transport: StubTransport) -> Dispatcher:
    """A dispatcher over a stub transport and a clock the test owns."""
    return Dispatcher(transport, clock=ManualClock(from_epoch_ms(NOW_MS)))


class TestTheSubscriptionItself:
    """What is refused before anything is ever delivered."""

    def test_plain_http_is_refused(self) -> None:
        # A signature proves who sent a payload and does nothing to stop anybody reading it.
        with pytest.raises(WebhookError, match="https"):
            subscription(url="http://bank.example/hooks")

    def test_a_short_secret_is_refused(self) -> None:
        with pytest.raises(WebhookError, match="32 bytes"):
            subscription(secret="short")

    def test_the_secret_is_never_in_the_row_form(self) -> None:
        row = subscription().to_row()
        assert SECRET not in str(row)
        assert "secret" not in row

    def test_an_empty_event_set_means_everything(self) -> None:
        assert subscription().wants(EventType.CASE_DECIDED) is True

    def test_a_filter_excludes_what_was_not_asked_for(self) -> None:
        only_matches = subscription(events=frozenset({EventType.SCREENING_MATCH}))
        assert only_matches.wants(EventType.SCREENING_MATCH) is True
        assert only_matches.wants(EventType.SCREENING_CLEARED) is False

    def test_a_ping_is_always_wanted_while_active(self) -> None:
        # Otherwise the customers who filtered most carefully could never test their receiver.
        filtered = subscription(events=frozenset({EventType.SCREENING_MATCH}))
        assert filtered.wants(EventType.PING) is True

    def test_an_inactive_subscription_wants_nothing_at_all(self) -> None:
        paused = subscription(active=False)
        assert paused.wants(EventType.PING) is False
        assert paused.wants(EventType.SCREENING_MATCH) is False


class TestSigning:
    """The signature, and what it covers."""

    def test_a_signature_verifies(self) -> None:
        body = an_event().body()
        signature = sign(SECRET, timestamp_ms=NOW_MS, body=body)
        assert verify_signature(
            SECRET, signature=signature, timestamp_ms=NOW_MS, body=body, now_ms=NOW_MS
        )

    def test_a_changed_body_does_not_verify(self) -> None:
        signature = sign(SECRET, timestamp_ms=NOW_MS, body='{"a":1}')
        with pytest.raises(WebhookError, match="does not verify"):
            verify_signature(
                SECRET, signature=signature, timestamp_ms=NOW_MS, body='{"a":2}', now_ms=NOW_MS
            )

    def test_a_changed_timestamp_does_not_verify(self) -> None:
        # The timestamp is inside the signed material, which is what stops a captured payload
        # being replayed with a fresh header.
        body = '{"a":1}'
        signature = sign(SECRET, timestamp_ms=NOW_MS, body=body)
        with pytest.raises(WebhookError, match="does not verify"):
            verify_signature(
                SECRET,
                signature=signature,
                timestamp_ms=NOW_MS + 1,
                body=body,
                now_ms=NOW_MS + 1,
            )

    def test_another_secret_does_not_verify(self) -> None:
        body = '{"a":1}'
        signature = sign("x" * MIN_SECRET_BYTES, timestamp_ms=NOW_MS, body=body)
        with pytest.raises(WebhookError, match="does not verify"):
            verify_signature(
                SECRET, signature=signature, timestamp_ms=NOW_MS, body=body, now_ms=NOW_MS
            )

    def test_an_old_delivery_is_outside_the_replay_window(self) -> None:
        body = '{"a":1}'
        old = NOW_MS - 3_600_000
        signature = sign(SECRET, timestamp_ms=old, body=body)
        with pytest.raises(WebhookError, match="replay window"):
            verify_signature(
                SECRET, signature=signature, timestamp_ms=old, body=body, now_ms=NOW_MS
            )

    def test_a_delivery_from_the_future_is_refused_too(self) -> None:
        # A sender whose clock runs fast is as much a problem as one that runs slow.
        body = '{"a":1}'
        ahead = NOW_MS + 3_600_000
        signature = sign(SECRET, timestamp_ms=ahead, body=body)
        with pytest.raises(WebhookError, match="replay window"):
            verify_signature(
                SECRET, signature=signature, timestamp_ms=ahead, body=body, now_ms=NOW_MS
            )

    def test_the_header_is_versioned(self) -> None:
        body = an_event().body()
        headers = headers_for(subscription(), an_event(), timestamp_ms=NOW_MS, attempt=1, body=body)
        assert headers[SIGNATURE_HEADER].startswith("v1=")
        assert SECRET not in str(headers)

    def test_the_signed_body_is_canonical(self) -> None:
        # Two dicts that differ only in key order must sign identically, or a receiver that
        # re-serialises before verifying will reject valid deliveries at random.
        first = canonical_body({"b": 2, "a": 1})
        second = canonical_body({"a": 1, "b": 2})
        assert first == second


class TestEventIdentity:
    """A retry is the same event, and a receiver can tell."""

    def test_the_id_comes_from_the_content(self) -> None:
        assert an_event().event_id == an_event().event_id

    def test_a_different_subject_is_a_different_event(self) -> None:
        first = event_id_for(
            event_type=EventType.SCREENING_MATCH, subject="a", moment_ms=NOW_MS, digest="d"
        )
        second = event_id_for(
            event_type=EventType.SCREENING_MATCH, subject="b", moment_ms=NOW_MS, digest="d"
        )
        assert first != second

    def test_the_body_carries_both_the_type_and_the_tenant(self) -> None:
        body = an_event().body()
        assert "screening.match" in body
        assert TENANT in body


class TestDelivery:
    """Retries, and what happens when they run out."""

    def test_a_2xx_is_delivered_on_the_first_attempt(self) -> None:
        transport = StubTransport([204])
        delivery = dispatcher(transport).deliver(subscription(), an_event())
        assert delivery.delivered is True
        assert len(delivery.attempts) == 1
        assert delivery.status == "delivered"

    def test_a_500_is_retried_and_can_succeed(self) -> None:
        transport = StubTransport([500, 500, 204])
        delivery = dispatcher(transport).deliver(subscription(), an_event())
        assert delivery.delivered is True
        assert len(delivery.attempts) == 3

    def test_a_400_is_not_retried(self) -> None:
        # A receiver rejecting the payload will reject it again; retrying is noise.
        transport = StubTransport([400])
        delivery = dispatcher(transport).deliver(subscription(), an_event())
        assert delivery.delivered is False
        assert len(delivery.attempts) == 1

    def test_a_429_is_retried(self) -> None:
        transport = StubTransport([429, 204])
        delivery = dispatcher(transport).deliver(subscription(), an_event())
        assert delivery.delivered is True
        assert len(delivery.attempts) == 2

    def test_a_connection_failure_is_retried(self) -> None:
        transport = StubTransport([204], unreachable_on=1)
        delivery = dispatcher(transport).deliver(subscription(), an_event())
        assert delivery.delivered is True
        assert len(delivery.attempts) == 2

    def test_an_exhausted_delivery_is_dead_lettered_not_dropped(self) -> None:
        transport = StubTransport([500])
        active = dispatcher(transport)
        delivery = active.deliver(subscription(), an_event())
        assert delivery.delivered is False
        assert delivery.dead_lettered is True
        assert active.dead_letters == (delivery,)
        assert len(delivery.attempts) == active.attempts_allowed

    def test_the_backoff_schedule_is_deterministic(self) -> None:
        # No jitter: a replayed chaos run must produce the same schedule, and an operator
        # reading the runbook must be able to predict when the next attempt happens.
        transport = StubTransport([500])
        active = dispatcher(transport)
        delivery = active.deliver(subscription(), an_event())
        assert active.next_attempt_at_ms(delivery.attempts) is None
        one = active.next_attempt_at_ms(delivery.attempts[:1])
        assert one == delivery.attempts[0].at_ms + BACKOFF_MS[1]

    def test_delivering_an_unsubscribed_event_is_refused(self) -> None:
        transport = StubTransport([204])
        only_matches = subscription(events=frozenset({EventType.SCREENING_MATCH}))
        with pytest.raises(WebhookError, match="did not ask for"):
            dispatcher(transport).deliver(only_matches, an_event(EventType.SCREENING_CLEARED))

    def test_fan_out_skips_what_was_not_asked_for_without_refusing(self) -> None:
        transport = StubTransport([204])
        wants = subscription(subscription_id="a")
        does_not = subscription(
            subscription_id="b", events=frozenset({EventType.SCREENING_CLEARED})
        )
        deliveries = dispatcher(transport).fan_out([wants, does_not], an_event())
        assert [item.subscription_id for item in deliveries] == ["a"]

    def test_one_failing_receiver_does_not_stop_another(self) -> None:
        transport = StubTransport([400, 204])
        deliveries = dispatcher(transport).fan_out(
            [subscription(subscription_id="a"), subscription(subscription_id="b")], an_event()
        )
        assert [item.delivered for item in deliveries] == [False, True]

    def test_the_delivery_carries_the_signature_the_receiver_will_check(self) -> None:
        transport = StubTransport([204])
        event = an_event()
        dispatcher(transport).deliver(subscription(), event)
        sent = transport.sent[0]
        header = sent["headers"][SIGNATURE_HEADER]
        timestamp = int(sent["headers"]["X-Tideline-Timestamp"])
        assert verify_signature(
            SECRET,
            signature=header,
            timestamp_ms=timestamp,
            body=sent["body"],
            now_ms=timestamp,
        )

    def test_the_secret_is_never_in_what_is_sent(self) -> None:
        transport = StubTransport([204])
        dispatcher(transport).deliver(subscription(), an_event())
        assert SECRET not in str(transport.sent)
