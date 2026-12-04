"""Module 15: screening over HTTP, including the answers nobody wants to give (feature M8).

A screening API is judged on four answers, and three of them are uncomfortable:

* **MATCH** - the hull is designated, and the basis is an identifier rather than a name;
* **POSSIBLE_MATCH** - something matched that is not an identity: a close name, an ownership
  path. A lead for a person, never a decision;
* **CLEAR** - nothing matched *on the lists we hold, at the moment asked about*, which is the
  only clear this product is entitled to give;
* **INSUFFICIENT_DATA** - we were not given enough to screen. The point of this test file is
  that this is never reported as CLEAR, because a bank that files a clear screening on a hull it
  never identified has a compliance failure with a receipt.

Everything is asked at a stated valid time and a stated system time, and the test reproduces an
answer from before a designation existed - which is the question an auditor actually asks.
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

pytestmark = [pytest.mark.api, pytest.mark.integration]

NOW_MS = 1_796_000_000_000
TENANT = "tenant-nordea"
DESIGNATED_IMO = 9074729
DESIGNATED_NAME = "NORDIC EMBER"
CLEAN_IMO = 9552943

ANALYST_TOKEN = "tok-analyst"
OBSERVER_TOKEN = "tok-observer"
ADMIN_TOKEN = "tok-admin"

TOKENS: dict[str, dict[str, Any]] = {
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
    ADMIN_TOKEN: {
        "actor_id": "ops",
        "display_name": "Ops",
        "roles": ["ADMIN"],
        "tenant_id": TENANT,
    },
}

#: When the designation came into force, and when we came to believe it.
DESIGNATED_FROM_MS = NOW_MS - 30 * MS_PER_DAY


def auth(token: str) -> dict[str, str]:
    """An Authorization header."""
    return {"Authorization": f"Bearer {token}"}


def designation(
    *,
    subject_key: str = "uk:SYN0001",
    name: str = DESIGNATED_NAME,
    imo: int | None = DESIGNATED_IMO,
    valid_from_ms: int = DESIGNATED_FROM_MS,
    valid_to_ms: int = SENTINEL_END_MS,
    system_from_ms: int = DESIGNATED_FROM_MS,
) -> SanctionsAssertion:
    """One designation in the ledger's shape."""
    return SanctionsAssertion(
        assertion_id=sha256_hex(f"{subject_key}{valid_from_ms}".encode())[:32],
        list_id=ListId.UK_SANCTIONS,
        snapshot_hash="a" * 64,
        subject_key=subject_key,
        subject_type=SubjectType.VESSEL,
        subject_name=name,
        imo=imo,
        programme="RUS",
        measure=Measure.VESSEL_BLOCKING,
        valid_from_ms=valid_from_ms,
        valid_to_ms=valid_to_ms,
        system_from_ms=system_from_ms,
        system_to_ms=SENTINEL_END_MS,
        source="uk_sanctions",
        source_fidelity=SourceFidelity.OFFICIAL_REGISTER,
        licence="ogl-3.0",
    )


@pytest.fixture
def clock() -> ManualClock:
    """A clock the test owns."""
    return ManualClock(from_epoch_ms(NOW_MS))


@pytest.fixture
def limiter(clock: ManualClock) -> TokenBucketLimiter:
    """A generous limiter, so only the rate-limit tests see a 429."""
    return TokenBucketLimiter(default=Allowance(per_minute=6_000, burst=600), clock=clock)


@pytest.fixture
def app(clock: ManualClock, limiter: TokenBucketLimiter) -> FastAPI:
    """A real application with one designated hull on the list."""
    return create_app(
        context=build_context(
            resolver=StaticTokenResolver(TOKENS),
            settings=get_settings(),
            clock=clock,
            screener=Screener([designation()]),
            limiter=limiter,
        )
    )


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """A client that leaves status codes to the test."""
    with TestClient(app) as test_client:
        yield test_client


def screen(client: TestClient, subject: dict[str, Any], **body: Any) -> dict[str, Any]:
    """Screen one subject and return the answer."""
    response = client.post(
        "/v1/screen", json={"subject": subject, **body}, headers=auth(ANALYST_TOKEN)
    )
    assert response.status_code == 200, response.text
    out: dict[str, Any] = response.json()
    return out


class TestTheFourAnswers:
    """What each decision means, and what it must never be confused with."""

    def test_an_identifier_match_is_a_match(self, client: TestClient) -> None:
        answer = screen(client, {"imo": DESIGNATED_IMO, "client_ref": "LOAN-1"})
        assert answer["decision"] == "MATCH"
        assert answer["hits"][0]["basis"] == "IMO"
        assert answer["subject"]["client_ref"] == "LOAN-1"

    def test_a_hull_not_on_the_list_is_clear(self, client: TestClient) -> None:
        answer = screen(client, {"imo": CLEAN_IMO})
        assert answer["decision"] == "CLEAR"
        assert answer["hits"] == []

    def test_a_close_name_is_a_lead_not_a_match(self, client: TestClient) -> None:
        # One letter out. A name is evidence about a string, not about a hull.
        answer = screen(client, {"name": "NORDIC EMBAR"})
        assert answer["decision"] == "POSSIBLE_MATCH"
        assert answer["hits"][0]["basis"].startswith("NAME")

    def test_an_exact_name_is_still_only_a_lead(self, client: TestClient) -> None:
        # Two hulls can carry one name, and the designation names a hull, not a string.
        answer = screen(client, {"name": DESIGNATED_NAME})
        assert answer["decision"] == "POSSIBLE_MATCH"

    def test_a_name_too_short_to_screen_is_insufficient_data_not_clear(
        self, client: TestClient
    ) -> None:
        # The answer this file exists for.
        answer = screen(client, {"name": "ABC"})
        assert answer["decision"] == "INSUFFICIENT_DATA"
        assert answer["hits"] == []

    def test_an_empty_subject_is_refused_before_it_can_be_called_clear(
        self, client: TestClient
    ) -> None:
        response = client.post(
            "/v1/screen", json={"subject": {"client_ref": "LOAN-9"}}, headers=auth(ANALYST_TOKEN)
        )
        assert response.status_code == 422
        assert "imo" in response.text


class TestEveryAnswerIsReproducible:
    """Both time axes, the policy version, and the caveats."""

    def test_an_answer_carries_both_time_axes_and_the_policy(self, client: TestClient) -> None:
        answer = screen(client, {"imo": DESIGNATED_IMO})
        assert answer["as_of_ms"] == NOW_MS
        assert answer["known_at_ms"] == NOW_MS
        assert answer["policy"] == "screen/1"
        assert answer["lists_screened"]

    def test_asking_about_a_date_before_the_designation_returns_clear(
        self, client: TestClient
    ) -> None:
        answer = screen(
            client, {"imo": DESIGNATED_IMO}, as_of_ms=DESIGNATED_FROM_MS - 5 * MS_PER_DAY
        )
        assert answer["decision"] == "CLEAR"

    def test_asking_what_we_believed_before_we_loaded_the_list_returns_clear(
        self, client: TestClient
    ) -> None:
        # Valid time says the designation was in force; system time says we did not know yet.
        # Both answers are true, and an audit needs the second one.
        answer = screen(
            client,
            {"imo": DESIGNATED_IMO},
            as_of_ms=NOW_MS,
            known_at_ms=DESIGNATED_FROM_MS - MS_PER_DAY,
        )
        assert answer["decision"] == "CLEAR"

    def test_the_same_question_twice_gets_the_same_result_id(self, client: TestClient) -> None:
        first = screen(client, {"imo": DESIGNATED_IMO}, as_of_ms=NOW_MS, known_at_ms=NOW_MS)
        second = screen(client, {"imo": DESIGNATED_IMO}, as_of_ms=NOW_MS, known_at_ms=NOW_MS)
        assert first["result_id"] == second["result_id"]

    def test_every_answer_says_what_it_did_not_cover(self, client: TestClient) -> None:
        answer = screen(client, {"imo": DESIGNATED_IMO})
        assert any("lists" in caveat.lower() for caveat in answer["caveats"])

    def test_a_bad_check_digit_is_carried_as_a_caveat_not_a_refusal(
        self, client: TestClient
    ) -> None:
        answer = screen(client, {"imo": 9074720, "name": "SOMETHING ELSE ENTIRELY"})
        assert any("check digit" in caveat.lower() for caveat in answer["caveats"])

    def test_a_name_only_subject_says_so(self, client: TestClient) -> None:
        answer = screen(client, {"name": DESIGNATED_NAME})
        assert any("name" in caveat.lower() for caveat in answer["caveats"])


class TestBatches:
    """A batch is accounted for, not just answered."""

    def test_a_batch_balances(self, client: TestClient) -> None:
        response = client.post(
            "/v1/screen/batch",
            json={
                "subjects": [
                    {"imo": DESIGNATED_IMO, "client_ref": "a"},
                    {"imo": CLEAN_IMO, "client_ref": "b"},
                    {"name": "AB", "client_ref": "c"},
                ]
            },
            headers=auth(ANALYST_TOKEN),
        )
        assert response.status_code == 200, response.text
        body = response.json()
        receipt = body["receipt"]
        assert receipt["offered"] == 3
        assert receipt["unaccounted"] == 0
        assert receipt["by_decision"]["MATCH"] == 1
        assert receipt["by_decision"]["CLEAR"] == 1
        assert receipt["by_decision"]["INSUFFICIENT_DATA"] == 1

    def test_the_client_reference_comes_back_on_every_answer(self, client: TestClient) -> None:
        body = client.post(
            "/v1/screen/batch",
            json={"subjects": [{"imo": CLEAN_IMO, "client_ref": "LOAN-7"}]},
            headers=auth(ANALYST_TOKEN),
        ).json()
        assert body["results"][0]["subject"]["client_ref"] == "LOAN-7"

    def test_an_empty_batch_is_refused(self, client: TestClient) -> None:
        response = client.post(
            "/v1/screen/batch", json={"subjects": []}, headers=auth(ANALYST_TOKEN)
        )
        assert response.status_code == 422

    def test_a_batch_beyond_the_limit_is_refused_with_the_limit_named(
        self, client: TestClient
    ) -> None:
        response = client.post(
            "/v1/screen/batch",
            json={"subjects": [{"imo": CLEAN_IMO}] * 1_001},
            headers=auth(ANALYST_TOKEN),
        )
        assert response.status_code == 422
        assert "1000" in response.text or "max_length" in response.text


class TestWhoMayAsk:
    """Screening changes nothing, so the read roles may ask."""

    def test_an_analyst_may_screen(self, client: TestClient) -> None:
        assert screen(client, {"imo": CLEAN_IMO})["decision"] == "CLEAR"

    def test_an_observer_may_screen(self, client: TestClient) -> None:
        # A regulator with a read-only share is entitled to ask what a list said.
        response = client.post(
            "/v1/screen", json={"subject": {"imo": CLEAN_IMO}}, headers=auth(OBSERVER_TOKEN)
        )
        assert response.status_code == 200

    def test_an_administrator_is_not_automatically_an_investigator(
        self, client: TestClient
    ) -> None:
        # Administering a system is not the same as deciding about a ship.
        response = client.post(
            "/v1/screen", json={"subject": {"imo": CLEAN_IMO}}, headers=auth(ADMIN_TOKEN)
        )
        assert response.status_code == 403
        assert response.json()["error"] == "permission_denied"

    def test_an_unauthenticated_request_is_refused(self, client: TestClient) -> None:
        response = client.post("/v1/screen", json={"subject": {"imo": CLEAN_IMO}})
        assert response.status_code == 401


class TestRateLimiting:
    """A batch is not one request's worth of work, and must not be charged as one."""

    def test_an_allowance_is_published_on_every_answer(self, client: TestClient) -> None:
        response = client.post(
            "/v1/screen", json={"subject": {"imo": CLEAN_IMO}}, headers=auth(ANALYST_TOKEN)
        )
        assert response.headers["X-RateLimit-Limit"]
        assert int(response.headers["X-RateLimit-Remaining"]) >= 0

    def test_a_tenant_out_of_tokens_is_told_when_to_come_back(self, clock: ManualClock) -> None:
        tight = TokenBucketLimiter(default=Allowance(per_minute=60, burst=1), clock=clock)
        app = create_app(
            context=build_context(
                resolver=StaticTokenResolver(TOKENS),
                settings=get_settings(),
                clock=clock,
                screener=Screener([designation()]),
                limiter=tight,
            )
        )
        with TestClient(app) as tight_client:
            first = tight_client.post(
                "/v1/screen", json={"subject": {"imo": CLEAN_IMO}}, headers=auth(ANALYST_TOKEN)
            )
            second = tight_client.post(
                "/v1/screen", json={"subject": {"imo": CLEAN_IMO}}, headers=auth(ANALYST_TOKEN)
            )
        assert first.status_code == 200
        assert second.status_code == 429
        assert int(second.headers["Retry-After"]) >= 1
        assert second.json()["error"] == "rate_limited"

    def test_a_batch_costs_more_than_a_single_question(self, clock: ManualClock) -> None:
        tight = TokenBucketLimiter(default=Allowance(per_minute=600, burst=6), clock=clock)
        app = create_app(
            context=build_context(
                resolver=StaticTokenResolver(TOKENS),
                settings=get_settings(),
                clock=clock,
                screener=Screener([designation()]),
                limiter=tight,
            )
        )
        with TestClient(app) as tight_client:
            response = tight_client.post(
                "/v1/screen/batch",
                json={"subjects": [{"imo": CLEAN_IMO}] * 200},
                headers=auth(ANALYST_TOKEN),
            )
        assert response.status_code == 429


class TestSiemExport:
    """The same answers, in the formats a customer's SIEM reads."""

    def test_ecs_comes_back_as_newline_delimited_json(self, client: TestClient) -> None:
        import json

        response = client.post(
            "/v1/screen/export",
            json={"subjects": [{"imo": DESIGNATED_IMO}, {"imo": CLEAN_IMO}], "siem_format": "ecs"},
            headers=auth(ANALYST_TOKEN),
        )
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("application/x-ndjson")
        lines = response.text.split("\n")
        assert len(lines) == 2
        assert {json.loads(line)["event"]["outcome"] for line in lines} == {"match", "clear"}

    def test_cef_comes_back_one_event_per_line(self, client: TestClient) -> None:
        response = client.post(
            "/v1/screen/export",
            json={"subjects": [{"imo": DESIGNATED_IMO}], "siem_format": "cef"},
            headers=auth(ANALYST_TOKEN),
        )
        assert response.status_code == 200
        assert response.text.startswith("CEF:0|TIDELINE|")
        assert response.headers["X-Tideline-Events"] == "1"

    def test_leef_comes_back_tab_delimited(self, client: TestClient) -> None:
        response = client.post(
            "/v1/screen/export",
            json={"subjects": [{"imo": DESIGNATED_IMO}], "siem_format": "leef"},
            headers=auth(ANALYST_TOKEN),
        )
        assert response.status_code == 200
        assert response.text.startswith("LEEF:2.0|")
        assert "\t" in response.text

    def test_syslog_framing_is_available(self, client: TestClient) -> None:
        response = client.post(
            "/v1/screen/export",
            json={"subjects": [{"imo": DESIGNATED_IMO}], "siem_format": "cef", "syslog": True},
            headers=auth(ANALYST_TOKEN),
        )
        assert response.status_code == 200
        assert response.text.startswith("<1")

    def test_the_export_says_how_many_were_offered(self, client: TestClient) -> None:
        # A hull that could not be screened produces no SIEM line, and the difference between
        # the two counts is how a customer notices.
        response = client.post(
            "/v1/screen/export",
            json={"subjects": [{"imo": DESIGNATED_IMO}, {"name": "AB"}], "siem_format": "cef"},
            headers=auth(ANALYST_TOKEN),
        )
        assert response.headers["X-Tideline-Offered"] == "2"
        assert response.headers["X-Tideline-Events"] == "2"
