"""Module 15: portfolios and monitoring, over HTTP and over SQL (feature M8).

A portfolio is the thing a customer actually buys: screening on demand answers the question they
thought to ask, and a watched fleet answers the ones they did not - a hull in their loan book
designated three months after they financed it.

So the tests here are about **what changed**, and about the two ways that goes wrong. If the
first run of a new portfolio reports four thousand "changes", the feed is noise and will be
filtered out within a week; if a rescreen reports nothing because the comparison is on the
answer's identity rather than on its substance, the one designation that mattered is lost. A
first screening is reported as ``NEW``, an unchanged hull is silent, and a designation added
under a second programme to a hull that was already a match is reported - the decision did not
move, but the evidence did.

The upload path is tested on a file with real customer sins in it: an alias column heading, a
blank line, a duplicate hull, a row with nothing identifying in it. All four are accounted for
in the receipt, because thirty silently dropped hulls look exactly like thirty clean ones.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tideline.api.auth import StaticTokenResolver
from tideline.api.deps import build_context
from tideline.api.main import create_app
from tideline.api.ratelimit import Allowance, TokenBucketLimiter
from tideline.api.webhooks_dispatcher import Dispatcher, EventType
from tideline.common.config import get_settings
from tideline.common.hashing import sha256_hex
from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import MS_PER_DAY, SENTINEL_END_MS, ManualClock, from_epoch_ms
from tideline.reference.sanctions.models import (
    ListId,
    Measure,
    SanctionsAssertion,
    SubjectType,
)
from tideline.screening.screen import Screener
from tideline.screening.store import ScreeningStore, sqlite_engine

pytestmark = [pytest.mark.api, pytest.mark.integration]

NOW_MS = 1_796_000_000_000
TENANT = "tenant-nordea"
OTHER_TENANT = "tenant-sparbank"
WATCHED_IMO = 9074729
CLEAN_IMO = 9552943
HOOK = "https://bank.example/hooks/tideline"
SECRET = "s" * 32

ADMIN_TOKEN = "tok-admin"
ANALYST_TOKEN = "tok-analyst"
OBSERVER_TOKEN = "tok-observer"
OUTSIDER_TOKEN = "tok-outsider"

TOKENS: dict[str, dict[str, Any]] = {
    ADMIN_TOKEN: {
        "actor_id": "ops",
        "display_name": "Ops",
        "roles": ["ADMIN"],
        "tenant_id": TENANT,
    },
    ANALYST_TOKEN: {
        "actor_id": "ana",
        "display_name": "Ana Ruiz",
        "roles": ["ANALYST"],
        "tenant_id": TENANT,
    },
    OBSERVER_TOKEN: {
        "actor_id": "regulator",
        "display_name": "Regulator",
        "roles": ["OBSERVER"],
        "tenant_id": TENANT,
    },
    OUTSIDER_TOKEN: {
        "actor_id": "other-ops",
        "display_name": "Outsider",
        "roles": ["ADMIN"],
        "tenant_id": OTHER_TENANT,
    },
}

CSV = (
    "imo_number,vessel_name,ref\r\n"
    f"{WATCHED_IMO},NORDIC EMBER,LOAN-1\r\n"
    "\r\n"
    f"{CLEAN_IMO},CLEAN TRADER,LOAN-2\r\n"
    f"{WATCHED_IMO},NORDIC EMBER AGAIN,LOAN-3\r\n"
    ",,LOAN-4\r\n"
)


def auth(token: str) -> dict[str, str]:
    """An Authorization header."""
    return {"Authorization": f"Bearer {token}"}


def designation(
    *,
    subject_key: str = "uk:SYN0001",
    programme: str = "RUS",
    list_id: ListId = ListId.UK_SANCTIONS,
    imo: int | None = WATCHED_IMO,
    valid_from_ms: int = NOW_MS - 30 * MS_PER_DAY,
) -> SanctionsAssertion:
    """One designation in the ledger's shape."""
    return SanctionsAssertion(
        assertion_id=sha256_hex(f"{subject_key}{programme}{valid_from_ms}".encode())[:32],
        list_id=list_id,
        snapshot_hash="a" * 64,
        subject_key=subject_key,
        subject_type=SubjectType.VESSEL,
        subject_name="NORDIC EMBER",
        imo=imo,
        programme=programme,
        measure=Measure.VESSEL_BLOCKING,
        valid_from_ms=valid_from_ms,
        valid_to_ms=SENTINEL_END_MS,
        system_from_ms=valid_from_ms,
        system_to_ms=SENTINEL_END_MS,
        source=str(list_id),
        source_fidelity=SourceFidelity.OFFICIAL_REGISTER,
        licence="ogl-3.0",
    )


class StubTransport:
    """A transport that accepts everything and remembers what it was sent."""

    def __init__(self) -> None:
        """Start with nothing delivered."""
        self.sent: list[dict[str, Any]] = []

    def post(
        self, url: str, *, body: str, headers: dict[str, str], timeout_s: float
    ) -> tuple[int | None, str]:
        """Accept the delivery."""
        self.sent.append({"url": url, "body": body, "headers": dict(headers)})
        return 204, ""


@pytest.fixture
def clock() -> ManualClock:
    """A clock the test owns."""
    return ManualClock(from_epoch_ms(NOW_MS))


@pytest.fixture
def store() -> ScreeningStore:
    """A real SQLite store, so persistence is exercised rather than described."""
    return ScreeningStore(sqlite_engine())


@pytest.fixture
def transport() -> StubTransport:
    """The stub that stands in for a customer's endpoint."""
    return StubTransport()


@pytest.fixture
def app(clock: ManualClock, store: ScreeningStore, transport: StubTransport) -> FastAPI:
    """A real application over SQLite with one designated hull on the list."""
    return create_app(
        context=build_context(
            resolver=StaticTokenResolver(TOKENS),
            settings=get_settings(),
            clock=clock,
            screener=Screener([designation()]),
            store=store,
            dispatcher=Dispatcher(transport, clock=clock),
            limiter=TokenBucketLimiter(
                default=Allowance(per_minute=60_000, burst=6_000), clock=clock
            ),
        )
    )


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """A client that leaves status codes to the test."""
    with TestClient(app) as test_client:
        yield test_client


def create(client: TestClient, token: str = ADMIN_TOKEN, **overrides: Any) -> dict[str, Any]:
    """Create a portfolio with two hulls and return its row."""
    body: dict[str, Any] = {
        "name": "Shipping book",
        "vessels": [
            {"imo": WATCHED_IMO, "client_ref": "LOAN-1"},
            {"imo": CLEAN_IMO, "client_ref": "LOAN-2"},
        ],
    }
    body.update(overrides)
    response = client.post("/v1/portfolios", json=body, headers=auth(token))
    assert response.status_code == 201, response.text
    out: dict[str, Any] = response.json()
    return out


def rescreen(client: TestClient, portfolio_id: str, **body: Any) -> dict[str, Any]:
    """Rescreen a portfolio and return the run."""
    response = client.post(
        f"/v1/portfolios/{portfolio_id}/rescreen", json=body, headers=auth(ADMIN_TOKEN)
    )
    assert response.status_code == 200, response.text
    out: dict[str, Any] = response.json()
    return out


class TestCreatingAFleet:
    """Inline, and from a file with real customer sins in it."""

    def test_a_portfolio_is_created_and_listed(self, client: TestClient) -> None:
        created = create(client)
        assert created["entries"] == 2
        assert created["digest"]
        listed = client.get("/v1/portfolios", headers=auth(ADMIN_TOKEN)).json()
        assert listed["total"] == 1
        assert listed["portfolios"][0]["portfolio_id"] == created["portfolio_id"]

    def test_the_hull_list_is_opt_in(self, client: TestClient) -> None:
        # A fifty-thousand-hull fleet is not a response.
        created = create(client)
        plain = client.get(
            f"/v1/portfolios/{created['portfolio_id']}", headers=auth(ADMIN_TOKEN)
        ).json()
        assert "vessels" not in plain
        detailed = client.get(
            f"/v1/portfolios/{created['portfolio_id']}?include_vessels=true",
            headers=auth(ADMIN_TOKEN),
        ).json()
        assert len(detailed["vessels"]) == 2

    def test_a_portfolio_with_no_hulls_is_refused(self, client: TestClient) -> None:
        response = client.post(
            "/v1/portfolios", json={"name": "Empty", "vessels": []}, headers=auth(ADMIN_TOKEN)
        )
        assert response.status_code == 422

    def test_an_upload_accounts_for_every_row(self, client: TestClient) -> None:
        response = client.post(
            "/v1/portfolios/upload",
            data={"name": "From file"},
            files={"file": ("book.csv", CSV.encode(), "text/csv")},
            headers=auth(ADMIN_TOKEN),
        )
        assert response.status_code == 201, response.text
        body = response.json()
        receipt = body["upload"]["receipt"]
        assert receipt["unaccounted"] == 0
        assert receipt["accepted"] == 2
        assert receipt["duplicates"] == 1
        assert receipt["rejected"] == 1
        assert body["portfolio"]["entries"] == 2

    def test_an_alias_column_heading_is_understood(self, client: TestClient) -> None:
        body = client.post(
            "/v1/portfolios/upload",
            data={"name": "From file"},
            files={"file": ("book.csv", CSV.encode(), "text/csv")},
            headers=auth(ADMIN_TOKEN),
        ).json()
        assert "imo" in body["upload"]["columns"]
        assert body["upload"]["accepted"][0]["client_ref"] == "LOAN-1"

    def test_a_duplicate_names_the_line_it_first_appeared_on(self, client: TestClient) -> None:
        body = client.post(
            "/v1/portfolios/upload",
            data={"name": "From file"},
            files={"file": ("book.csv", CSV.encode(), "text/csv")},
            headers=auth(ADMIN_TOKEN),
        ).json()
        assert "line" in str(body["upload"]["duplicates"][0]).lower()

    def test_a_file_of_unknown_columns_is_refused_rather_than_read_as_empty(
        self, client: TestClient
    ) -> None:
        response = client.post(
            "/v1/portfolios/upload",
            data={"name": "Wrong file"},
            files={"file": ("invoice.csv", b"total,vat\n100,20\n", "text/csv")},
            headers=auth(ADMIN_TOKEN),
        )
        assert response.status_code == 400
        assert response.json()["error"].startswith("screening")


class TestWhoMayConfigure:
    """Configuring what a tenant monitors is administration, not investigation."""

    def test_an_analyst_may_not_create_a_portfolio(self, client: TestClient) -> None:
        response = client.post(
            "/v1/portfolios",
            json={"name": "Mine", "vessels": [{"imo": CLEAN_IMO}]},
            headers=auth(ANALYST_TOKEN),
        )
        assert response.status_code == 403

    def test_an_analyst_may_read_and_rescreen(self, client: TestClient) -> None:
        created = create(client)
        read = client.get(f"/v1/portfolios/{created['portfolio_id']}", headers=auth(ANALYST_TOKEN))
        assert read.status_code == 200
        run = client.post(
            f"/v1/portfolios/{created['portfolio_id']}/rescreen",
            json={},
            headers=auth(ANALYST_TOKEN),
        )
        assert run.status_code == 200

    def test_an_observer_may_read_but_not_delete(self, client: TestClient) -> None:
        created = create(client)
        assert (
            client.get(
                f"/v1/portfolios/{created['portfolio_id']}", headers=auth(OBSERVER_TOKEN)
            ).status_code
            == 200
        )
        assert (
            client.delete(
                f"/v1/portfolios/{created['portfolio_id']}", headers=auth(OBSERVER_TOKEN)
            ).status_code
            == 403
        )

    def test_another_tenant_is_told_it_does_not_exist(self, client: TestClient) -> None:
        # Not 403: confirming that an id exists on another tenant is itself a disclosure.
        created = create(client)
        response = client.get(
            f"/v1/portfolios/{created['portfolio_id']}", headers=auth(OUTSIDER_TOKEN)
        )
        assert response.status_code == 404
        assert response.json()["error"] == "portfolio_not_found"

    def test_another_tenant_cannot_see_the_list(self, client: TestClient) -> None:
        create(client)
        listed = client.get("/v1/portfolios", headers=auth(OUTSIDER_TOKEN)).json()
        assert listed["total"] == 0

    def test_a_deleted_portfolio_is_gone(self, client: TestClient) -> None:
        created = create(client)
        deleted = client.delete(
            f"/v1/portfolios/{created['portfolio_id']}", headers=auth(ADMIN_TOKEN)
        )
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        assert (
            client.get(
                f"/v1/portfolios/{created['portfolio_id']}", headers=auth(ADMIN_TOKEN)
            ).status_code
            == 404
        )


class TestWhatChanged:
    """The product: a rescreen reports what moved, not four thousand answers."""

    def test_a_first_run_reports_new_not_changed(self, client: TestClient) -> None:
        created = create(client)
        run = rescreen(client, created["portfolio_id"])
        assert run["counts"]["NEW"] == 2
        assert run["counts"]["DECISION_CHANGED"] == 0
        assert run["receipt"]["unaccounted"] == 0

    def test_a_second_run_with_nothing_new_is_silent(self, client: TestClient) -> None:
        created = create(client)
        rescreen(client, created["portfolio_id"])
        again = rescreen(client, created["portfolio_id"])
        assert again["counts"]["UNCHANGED"] == 2
        assert again["notifiable"] == 0
        assert again["events"] == []

    def test_a_new_designation_is_reported_as_a_decision_change(
        self, clock: ManualClock, store: ScreeningStore, transport: StubTransport
    ) -> None:
        # The question the product exists to answer: a hull financed clean, designated later.
        first_app = create_app(
            context=build_context(
                resolver=StaticTokenResolver(TOKENS),
                settings=get_settings(),
                clock=clock,
                screener=Screener(()),  # nothing on the list yet
                store=store,
                dispatcher=Dispatcher(transport, clock=clock),
            )
        )
        with TestClient(first_app) as early:
            created = create(early)
            first = rescreen(early, created["portfolio_id"])
            assert first["counts"]["NEW"] == 2

        later_app = create_app(
            context=build_context(
                resolver=StaticTokenResolver(TOKENS),
                settings=get_settings(),
                clock=clock,
                screener=Screener([designation()]),  # the list caught up
                store=store,
                dispatcher=Dispatcher(transport, clock=clock),
            )
        )
        with TestClient(later_app) as late:
            second = rescreen(late, created["portfolio_id"])
        assert second["counts"]["DECISION_CHANGED"] == 1
        assert second["counts"]["UNCHANGED"] == 1
        changed = next(item for item in second["changes"] if item["change"] == "DECISION_CHANGED")
        assert changed["previous_decision"] == "CLEAR"
        assert changed["decision"] == "MATCH"
        assert second["events"][0]["event_type"] == EventType.SCREENING_MATCH.value

    def test_more_evidence_for_the_same_decision_is_still_reported(
        self, clock: ManualClock, store: ScreeningStore, transport: StubTransport
    ) -> None:
        # Still a MATCH, but designated under a second programme. The decision did not move and
        # the substance did, and a compliance team needs to know.
        def app_with(*rows: SanctionsAssertion) -> FastAPI:
            return create_app(
                context=build_context(
                    resolver=StaticTokenResolver(TOKENS),
                    settings=get_settings(),
                    clock=clock,
                    screener=Screener(rows),
                    store=store,
                    dispatcher=Dispatcher(transport, clock=clock),
                )
            )

        with TestClient(app_with(designation())) as early:
            created = create(early)
            rescreen(early, created["portfolio_id"])
            assert rescreen(early, created["portfolio_id"])["counts"]["UNCHANGED"] == 2

        second_list = designation(
            subject_key="ofac:1", programme="UKRAINE-EO13662", list_id=ListId.OFAC_SDN
        )
        with TestClient(app_with(designation(), second_list)) as late:
            run = rescreen(late, created["portfolio_id"])
        assert run["counts"]["EVIDENCE_CHANGED"] == 1
        assert run["changes"][0]["decision"] == "MATCH"

    def test_a_dry_run_does_not_consume_the_change(self, client: TestClient) -> None:
        created = create(client)
        dry = rescreen(client, created["portfolio_id"], dry_run=True)
        assert dry["counts"]["NEW"] == 2
        assert any("dry run" in note for note in dry["notes"])
        wet = rescreen(client, created["portfolio_id"])
        assert wet["counts"]["NEW"] == 2  # the first run still has not happened

    def test_a_rescreen_can_be_asked_about_an_earlier_moment(self, client: TestClient) -> None:
        created = create(client)
        run = rescreen(client, created["portfolio_id"], as_of_ms=NOW_MS - 90 * MS_PER_DAY)
        assert run["as_of_ms"] == NOW_MS - 90 * MS_PER_DAY
        decisions = {item["decision"] for item in run["changes"]}
        assert decisions == {"CLEAR"}

    def test_delivery_is_opt_in(self, client: TestClient, transport: StubTransport) -> None:
        created = create(client, webhook_url=HOOK)
        client.post(
            "/v1/webhooks/subscriptions",
            json={"url": HOOK, "secret": SECRET},
            headers=auth(ADMIN_TOKEN),
        )
        quiet = rescreen(client, created["portfolio_id"])
        assert quiet["deliveries"] == []
        assert transport.sent == []

    def test_events_are_delivered_when_asked_for(
        self, client: TestClient, transport: StubTransport
    ) -> None:
        created = create(client)
        registered = client.post(
            "/v1/webhooks/subscriptions",
            json={"url": HOOK, "secret": SECRET},
            headers=auth(ADMIN_TOKEN),
        )
        assert registered.status_code == 201, registered.text
        run = rescreen(client, created["portfolio_id"], deliver=True)
        assert len(run["deliveries"]) == 2
        assert all(item["status"] == "delivered" for item in run["deliveries"])
        assert len(transport.sent) == 2
        assert SECRET not in str(transport.sent)


class TestSubscriptions:
    """Where a customer's events go, and the ping that proves it works."""

    def test_a_subscription_is_created_without_echoing_its_secret(self, client: TestClient) -> None:
        created = client.post(
            "/v1/webhooks/subscriptions",
            json={"url": HOOK, "secret": SECRET, "events": ["screening.match"]},
            headers=auth(ADMIN_TOKEN),
        )
        assert created.status_code == 201, created.text
        assert SECRET not in created.text
        assert created.json()["events"] == ["screening.match"]

    def test_plain_http_is_refused(self, client: TestClient) -> None:
        response = client.post(
            "/v1/webhooks/subscriptions",
            json={"url": "http://bank.example/hooks", "secret": SECRET},
            headers=auth(ADMIN_TOKEN),
        )
        assert response.status_code == 400
        assert "https" in response.json()["message"]

    def test_a_short_secret_is_refused_before_it_reaches_the_domain(
        self, client: TestClient
    ) -> None:
        response = client.post(
            "/v1/webhooks/subscriptions",
            json={"url": HOOK, "secret": "short"},
            headers=auth(ADMIN_TOKEN),
        )
        assert response.status_code == 422

    def test_an_analyst_may_not_configure_delivery(self, client: TestClient) -> None:
        response = client.post(
            "/v1/webhooks/subscriptions",
            json={"url": HOOK, "secret": SECRET},
            headers=auth(ANALYST_TOKEN),
        )
        assert response.status_code == 403

    def test_the_list_names_every_event_a_customer_can_subscribe_to(
        self, client: TestClient
    ) -> None:
        listed = client.get("/v1/webhooks/subscriptions", headers=auth(ADMIN_TOKEN)).json()
        assert EventType.SCREENING_MATCH.value in listed["events_available"]

    def test_a_test_ping_delivers_a_real_signature(
        self, client: TestClient, transport: StubTransport
    ) -> None:
        created = client.post(
            "/v1/webhooks/subscriptions",
            json={"url": HOOK, "secret": SECRET, "events": ["screening.match"]},
            headers=auth(ADMIN_TOKEN),
        ).json()
        response = client.post(
            f"/v1/webhooks/subscriptions/{created['subscription_id']}/test",
            headers=auth(ADMIN_TOKEN),
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "delivered"
        # A filter down to one event type must not stop a customer testing their receiver.
        assert transport.sent[0]["headers"]["X-Tideline-Signature"].startswith("v1=")

    def test_another_tenant_cannot_test_or_delete_a_subscription(self, client: TestClient) -> None:
        created = client.post(
            "/v1/webhooks/subscriptions",
            json={"url": HOOK, "secret": SECRET},
            headers=auth(ADMIN_TOKEN),
        ).json()
        assert (
            client.post(
                f"/v1/webhooks/subscriptions/{created['subscription_id']}/test",
                headers=auth(OUTSIDER_TOKEN),
            ).status_code
            == 404
        )
        assert (
            client.delete(
                f"/v1/webhooks/subscriptions/{created['subscription_id']}",
                headers=auth(OUTSIDER_TOKEN),
            ).status_code
            == 404
        )

    def test_a_deleted_subscription_stops_receiving(self, client: TestClient) -> None:
        created = client.post(
            "/v1/webhooks/subscriptions",
            json={"url": HOOK, "secret": SECRET},
            headers=auth(ADMIN_TOKEN),
        ).json()
        assert (
            client.delete(
                f"/v1/webhooks/subscriptions/{created['subscription_id']}",
                headers=auth(ADMIN_TOKEN),
            ).status_code
            == 200
        )
        listed = client.get("/v1/webhooks/subscriptions", headers=auth(ADMIN_TOKEN)).json()
        assert listed["total"] == 0
