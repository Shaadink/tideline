"""Module 14: a case from alert to decision, over HTTP and over SQL (feature M7).

This is the end-to-end test for the workbench: a real FastAPI application, real bearer tokens,
and the SQLAlchemy repository on SQLite rather than the in-memory one, so the whole path - JSON
in, state machine, persisted audit chain, JSON out - is exercised rather than described.

What it is really checking:

* **the two steps survive the transport.** A self-approval over HTTP is a 403 with a code a
  client can branch on, not a 500 and not a silent success;
* **a tenant cannot reach another tenant's case**, and the refusal is the same 404 a missing case
  gets, so the API does not confirm that a case exists somewhere else;
* **the audit chain is intact after a round trip through the database**, which is the only way to
  know the stored hashes are the ones the service computed;
* **the SLA clock is a fact about the case**, so the test advances a clock rather than sleeping;
* **a refusal carries a request id**, because that is what a support conversation starts from.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tideline.api.auth import StaticTokenResolver
from tideline.api.deps import build_context
from tideline.api.main import REQUEST_ID_HEADER, create_app
from tideline.common.config import get_settings
from tideline.common.timeutil import ManualClock, from_epoch_ms
from tideline.workbench.cases import CaseService
from tideline.workbench.models import hours
from tideline.workbench.source import MemorySource
from tideline.workbench.store import SqlRepository, sqlite_engine

pytestmark = [pytest.mark.api, pytest.mark.integration]

NOW_MS = 1_796_000_000_000
TENANT = "tenant-nordea"
OTHER_TENANT = "tenant-sparbank"
HULL = "imo:9074729"

ANALYST_TOKEN = "tok-analyst"
APPROVER_TOKEN = "tok-approver"
COMPLIANCE_TOKEN = "tok-compliance"
OBSERVER_TOKEN = "tok-observer"
OUTSIDER_TOKEN = "tok-outsider"

TOKENS: dict[str, dict[str, Any]] = {
    ANALYST_TOKEN: {
        "actor_id": "ana",
        "display_name": "Ana Ruiz",
        "roles": ["ANALYST"],
        "tenant_id": TENANT,
    },
    APPROVER_TOKEN: {
        "actor_id": "sven",
        "display_name": "Sven Holm",
        "roles": ["ANALYST", "APPROVER"],
        "tenant_id": TENANT,
    },
    COMPLIANCE_TOKEN: {
        "actor_id": "mira",
        "display_name": "Mira Okonjo",
        "roles": ["ANALYST", "COMPLIANCE"],
        "tenant_id": TENANT,
    },
    OBSERVER_TOKEN: {
        "actor_id": "regulator",
        "display_name": "Regulator",
        "roles": ["OBSERVER"],
        "tenant_id": TENANT,
    },
    OUTSIDER_TOKEN: {
        "actor_id": "other-bank-analyst",
        "display_name": "Outsider",
        "roles": ["ANALYST", "APPROVER"],
        "tenant_id": OTHER_TENANT,
    },
}

ALERT: dict[str, Any] = {
    "alert_id": "alert-dark-1",
    "code": "DARK_GAP",
    "vessel_key": HULL,
    "severity": "HIGH",
    "window_start_ms": NOW_MS - 11 * 3_600_000,
    "window_end_ms": NOW_MS,
    "summary": "11 hours with no positions in a risk corridor",
}

WHY = "no berth record exists for the port call the gap is claimed to cover"


def auth(token: str) -> dict[str, str]:
    """An Authorization header."""
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def clock() -> ManualClock:
    """A clock the test advances deliberately."""
    return ManualClock(from_epoch_ms(NOW_MS))


@pytest.fixture
def app(clock: ManualClock) -> FastAPI:
    """A real application over SQLite, with static tokens."""
    repository = SqlRepository(sqlite_engine())
    return create_app(
        context=build_context(
            resolver=StaticTokenResolver(TOKENS),
            service=CaseService(repository, clock=clock),
            source=MemorySource(),
            settings=get_settings(),
            clock=clock,
        )
    )


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    """A client that raises nothing and leaves status codes to the test."""
    with TestClient(app) as test_client:
        yield test_client


def open_a_case(client: TestClient, token: str = ANALYST_TOKEN) -> str:
    """Open a case over HTTP and return its id."""
    response = client.post(
        "/v1/cases", json={"vessel_key": HULL, "alerts": [ALERT]}, headers=auth(token)
    )
    assert response.status_code == 201, response.text
    return str(response.json()["case_id"])


class TestTheWholeFlow:
    """Alert to decision, with everything the product promises along the way."""

    def test_a_case_goes_from_alert_to_an_approved_decision(
        self, client: TestClient, clock: ManualClock
    ) -> None:
        case_id = open_a_case(client)

        opened = client.get(f"/v1/cases/{case_id}", headers=auth(ANALYST_TOKEN)).json()
        assert opened["state"] == "NEW"
        assert opened["priority"] == "P1"  # HIGH severity, unscored
        assert opened["codes"] == ["DARK_GAP"]

        clock.advance_ms(hours(0.5))
        assigned = client.post(
            f"/v1/cases/{case_id}/assignment",
            json={"assignee_id": "ana"},
            headers=auth(ANALYST_TOKEN),
        )
        assert assigned.status_code == 200
        assert assigned.json()["state"] == "IN_REVIEW"

        clock.advance_ms(hours(1))
        note = client.post(
            f"/v1/cases/{case_id}/notes",
            json={"body": "Checked Rotterdam port calls: nothing in the window."},
            headers=auth(ANALYST_TOKEN),
        )
        assert note.status_code == 201
        assert note.json()["is_correction"] is False

        attached = client.post(
            f"/v1/cases/{case_id}/attachments",
            files={"file": ("berth.pdf", b"%PDF-1.7 berth statement", "application/pdf")},
            headers=auth(ANALYST_TOKEN),
        )
        assert attached.status_code == 201
        assert len(attached.json()["sha256"]) == 64

        clock.advance_ms(hours(1))
        proposed = client.post(
            f"/v1/cases/{case_id}/proposal",
            json={"outcome": "TRUE_POSITIVE", "rationale": WHY},
            headers=auth(ANALYST_TOKEN),
        )
        assert proposed.status_code == 200
        assert proposed.json()["state"] == "PENDING_APPROVAL"

        clock.advance_ms(hours(2))
        approved = client.post(
            f"/v1/cases/{case_id}/approval",
            json={"note": "Concur; the gap is unexplained."},
            headers=auth(APPROVER_TOKEN),
        )
        assert approved.status_code == 200
        decided = approved.json()
        assert decided["state"] == "CLOSED"
        assert decided["decision"]["outcome"] == "TRUE_POSITIVE"
        assert decided["decision"]["proposed_by"] == "ana"
        assert decided["decision"]["approved_by"] == "sven"
        assert decided["decision"]["adverse"] is True

        sla = client.get(f"/v1/cases/{case_id}/sla", headers=auth(ANALYST_TOKEN)).json()
        assert sla["first_touch"]["status"] == "met"
        assert sla["resolve"]["stopped"] is True
        assert sla["resolve"]["breached"] is False

    def test_the_audit_chain_survives_the_database(self, client: TestClient) -> None:
        # The only way to know the stored hashes are the ones the service computed.
        case_id = open_a_case(client)
        client.post(
            f"/v1/cases/{case_id}/proposal",
            json={"outcome": "FALSE_POSITIVE", "rationale": "a receiver clock error explains it"},
            headers=auth(ANALYST_TOKEN),
        )
        client.post(f"/v1/cases/{case_id}/approval", json={}, headers=auth(APPROVER_TOKEN))
        client.get(f"/v1/cases/{case_id}", headers=auth(OBSERVER_TOKEN))
        trail = client.get(f"/v1/cases/{case_id}/audit", headers=auth(OBSERVER_TOKEN)).json()
        assert trail["verification"]["intact"] is True
        assert trail["verification"]["breaks"] == []
        assert len(trail["digest"]) == 64
        actions = [entry["action"] for entry in trail["entries"]]
        assert actions[0] == "CASE_OPENED"
        assert "OUTCOME_APPROVED" in actions
        assert "CASE_VIEWED" in actions  # the observer's own read is in there

    def test_a_correction_adds_a_note_and_keeps_the_first_one(self, client: TestClient) -> None:
        case_id = open_a_case(client)
        first = client.post(
            f"/v1/cases/{case_id}/notes",
            json={"body": "Draught change suggests a transfer."},
            headers=auth(ANALYST_TOKEN),
        ).json()
        second = client.post(
            f"/v1/cases/{case_id}/notes",
            json={
                "body": "Correction: the draught report was a duplicate encoding.",
                "supersedes": first["note_id"],
            },
            headers=auth(ANALYST_TOKEN),
        ).json()
        assert second["is_correction"] is True
        notes = client.get(f"/v1/cases/{case_id}/notes", headers=auth(ANALYST_TOKEN)).json()
        assert [item["note_id"] for item in notes["notes"]] == [
            first["note_id"],
            second["note_id"],
        ]

    def test_a_rejected_proposal_returns_the_case_for_more_work(self, client: TestClient) -> None:
        case_id = open_a_case(client)
        client.post(
            f"/v1/cases/{case_id}/proposal",
            json={"outcome": "TRUE_POSITIVE", "rationale": WHY},
            headers=auth(ANALYST_TOKEN),
        )
        rejected = client.post(
            f"/v1/cases/{case_id}/rejection",
            json={"reason": "attach the port statement before concluding this"},
            headers=auth(APPROVER_TOKEN),
        )
        assert rejected.status_code == 200
        assert rejected.json()["state"] == "IN_REVIEW"
        assert rejected.json()["decision"] is None

    def test_reopening_keeps_the_first_decision(self, client: TestClient) -> None:
        case_id = open_a_case(client)
        client.post(
            f"/v1/cases/{case_id}/proposal",
            json={"outcome": "FALSE_POSITIVE", "rationale": "a receiver clock error explains it"},
            headers=auth(ANALYST_TOKEN),
        )
        client.post(f"/v1/cases/{case_id}/approval", json={}, headers=auth(APPROVER_TOKEN))
        reopened = client.post(
            f"/v1/cases/{case_id}/reopening",
            json={"reason": "a SAR detection landed inside the same window"},
            headers=auth(APPROVER_TOKEN),
        )
        assert reopened.status_code == 200
        body = reopened.json()
        assert body["state"] == "IN_REVIEW"
        assert body["reopened_count"] == 1
        assert body["decision"]["outcome"] == "FALSE_POSITIVE"


class TestTheTwoStepsOverHttp:
    """The control, and the status codes a client can branch on."""

    def test_self_approval_is_a_403_not_a_500(self, client: TestClient) -> None:
        case_id = open_a_case(client, APPROVER_TOKEN)
        client.post(
            f"/v1/cases/{case_id}/proposal",
            json={"outcome": "TRUE_POSITIVE", "rationale": WHY},
            headers=auth(APPROVER_TOKEN),
        )
        refused = client.post(
            f"/v1/cases/{case_id}/approval", json={}, headers=auth(APPROVER_TOKEN)
        )
        assert refused.status_code == 403
        assert refused.json()["error"] == "self_approval"

    def test_an_analyst_approving_is_a_403(self, client: TestClient) -> None:
        case_id = open_a_case(client)
        client.post(
            f"/v1/cases/{case_id}/proposal",
            json={"outcome": "TRUE_POSITIVE", "rationale": WHY},
            headers=auth(ANALYST_TOKEN),
        )
        refused = client.post(f"/v1/cases/{case_id}/approval", json={}, headers=auth(ANALYST_TOKEN))
        assert refused.status_code == 403
        # Missing the capability altogether is reported as that, not as self-approval: the
        # narrower refusal is the more useful one for a client to read.
        assert refused.json()["error"] == "permission_denied"

    def test_escalation_needs_compliance_to_approve(self, client: TestClient) -> None:
        case_id = open_a_case(client, APPROVER_TOKEN)
        client.post(
            f"/v1/cases/{case_id}/proposal",
            json={"outcome": "ESCALATED", "rationale": "reported to the FIU this morning"},
            headers=auth(APPROVER_TOKEN),
        )
        refused = client.post(f"/v1/cases/{case_id}/approval", json={}, headers=auth(ANALYST_TOKEN))
        assert refused.status_code == 403
        accepted = client.post(
            f"/v1/cases/{case_id}/approval", json={}, headers=auth(COMPLIANCE_TOKEN)
        )
        assert accepted.status_code == 200
        assert accepted.json()["decision"]["approved_by"] == "mira"

    def test_a_second_proposal_is_a_409(self, client: TestClient) -> None:
        case_id = open_a_case(client)
        client.post(
            f"/v1/cases/{case_id}/proposal",
            json={"outcome": "TRUE_POSITIVE", "rationale": WHY},
            headers=auth(ANALYST_TOKEN),
        )
        clash = client.post(
            f"/v1/cases/{case_id}/proposal",
            json={"outcome": "FALSE_POSITIVE", "rationale": "a receiver clock error explains it"},
            headers=auth(COMPLIANCE_TOKEN),
        )
        assert clash.status_code == 409
        assert clash.json()["error"] == "invalid_transition"

    def test_a_short_rationale_is_refused_at_the_boundary(self, client: TestClient) -> None:
        case_id = open_a_case(client)
        refused = client.post(
            f"/v1/cases/{case_id}/proposal",
            json={"outcome": "TRUE_POSITIVE", "rationale": "ok"},
            headers=auth(ANALYST_TOKEN),
        )
        assert refused.status_code == 422

    def test_an_observer_cannot_write_a_note(self, client: TestClient) -> None:
        case_id = open_a_case(client)
        refused = client.post(
            f"/v1/cases/{case_id}/notes",
            json={"body": "a regulator should not be able to write here"},
            headers=auth(OBSERVER_TOKEN),
        )
        assert refused.status_code == 403
        assert refused.json()["error"] == "permission_denied"


class TestTenancy:
    """A refusal that does not confirm the case exists somewhere else."""

    def test_another_tenant_gets_the_same_404_a_missing_case_gets(self, client: TestClient) -> None:
        case_id = open_a_case(client)
        theirs = client.get(f"/v1/cases/{case_id}", headers=auth(OUTSIDER_TOKEN))
        missing = client.get("/v1/cases/case_does_not_exist", headers=auth(OUTSIDER_TOKEN))
        assert theirs.status_code == missing.status_code == 404
        assert theirs.json()["error"] == missing.json()["error"] == "case_not_found"

    def test_another_tenant_cannot_act_on_the_case_either(self, client: TestClient) -> None:
        case_id = open_a_case(client)
        refused = client.post(
            f"/v1/cases/{case_id}/proposal",
            json={"outcome": "FALSE_POSITIVE", "rationale": "not my case to decide at all"},
            headers=auth(OUTSIDER_TOKEN),
        )
        assert refused.status_code == 404

    def test_a_tenant_s_inbox_holds_only_its_own_cases(self, client: TestClient) -> None:
        open_a_case(client)
        client.post(
            "/v1/cases",
            json={"vessel_key": HULL, "alerts": [{**ALERT, "alert_id": "alert-other"}]},
            headers=auth(OUTSIDER_TOKEN),
        )
        mine = client.get("/v1/cases", headers=auth(ANALYST_TOKEN)).json()
        theirs = client.get("/v1/cases", headers=auth(OUTSIDER_TOKEN)).json()
        assert mine["matched"] == 1
        assert theirs["matched"] == 1
        assert mine["rows"][0]["case_id"] != theirs["rows"][0]["case_id"]


class TestAuthentication:
    """There is no anonymous path."""

    def test_no_header_is_a_401(self, client: TestClient) -> None:
        assert client.get("/v1/cases").status_code == 401

    def test_the_wrong_scheme_is_a_401_that_says_so(self, client: TestClient) -> None:
        response = client.get("/v1/cases", headers={"Authorization": "Basic abc"})
        assert response.status_code == 401
        assert "Bearer" in response.json()["message"]

    def test_an_unknown_token_is_a_401_that_says_nothing_about_valid_ones(
        self, client: TestClient
    ) -> None:
        response = client.get("/v1/cases", headers=auth("tok-not-real"))
        assert response.status_code == 401
        assert "not recognised" in response.json()["message"]
        assert "tok-" not in response.text.replace("tok-not-real", "")

    def test_every_refusal_carries_a_request_id(self, client: TestClient) -> None:
        response = client.get("/v1/cases")
        assert response.headers[REQUEST_ID_HEADER]
        assert response.json()["request_id"]

    def test_a_caller_s_own_request_id_is_kept(self, client: TestClient) -> None:
        response = client.get(
            "/v1/cases", headers={**auth(ANALYST_TOKEN), REQUEST_ID_HEADER: "abc123"}
        )
        assert response.headers[REQUEST_ID_HEADER] == "abc123"


class TestTheQueues:
    """What an investigator opens the product to see."""

    def test_the_inbox_is_worst_first_within_priority(
        self, client: TestClient, clock: ManualClock
    ) -> None:
        first = open_a_case(client)
        clock.advance_ms(hours(2))
        client.post(
            "/v1/cases",
            json={
                "vessel_key": HULL,
                "alerts": [{**ALERT, "alert_id": "alert-2", "severity": "MEDIUM"}],
            },
            headers=auth(ANALYST_TOKEN),
        )
        page = client.get("/v1/cases", headers=auth(ANALYST_TOKEN)).json()
        assert page["rows"][0]["case_id"] == first  # P1 leads
        assert page["rows"][0]["priority"] == "P1"
        assert page["rows"][1]["priority"] == "P2"
        assert page["summary"]["unassigned"] == 2

    def test_the_approval_queue_excludes_my_own_proposal(self, client: TestClient) -> None:
        mine = open_a_case(client, APPROVER_TOKEN)
        client.post(
            f"/v1/cases/{mine}/proposal",
            json={"outcome": "TRUE_POSITIVE", "rationale": WHY},
            headers=auth(APPROVER_TOKEN),
        )
        for_proposer = client.get("/v1/queues/approvals", headers=auth(APPROVER_TOKEN)).json()
        for_other = client.get("/v1/queues/approvals", headers=auth(COMPLIANCE_TOKEN)).json()
        assert for_proposer["matched"] == 0
        assert [row["case_id"] for row in for_other["rows"]] == [mine]

    def test_the_breaching_queue_fills_as_the_clock_moves(
        self, client: TestClient, clock: ManualClock
    ) -> None:
        # The SLA is a fact about the case at a stated moment, so the test moves the clock.
        case_id = open_a_case(client)
        assert (
            client.get("/v1/queues/breaching", headers=auth(ANALYST_TOKEN)).json()["matched"] == 0
        )
        clock.advance_ms(hours(30))
        page = client.get("/v1/queues/breaching", headers=auth(ANALYST_TOKEN)).json()
        assert [row["case_id"] for row in page["rows"]] == [case_id]
        assert page["rows"][0]["sla_breached"] is True

    def test_my_queue_shows_what_is_assigned_to_me(self, client: TestClient) -> None:
        case_id = open_a_case(client)
        client.post(
            f"/v1/cases/{case_id}/assignment",
            json={"assignee_id": "ana"},
            headers=auth(ANALYST_TOKEN),
        )
        mine = client.get("/v1/queues/mine", headers=auth(ANALYST_TOKEN)).json()
        theirs = client.get("/v1/queues/mine", headers=auth(APPROVER_TOKEN)).json()
        assert [row["case_id"] for row in mine["rows"]] == [case_id]
        assert theirs["matched"] == 0

    def test_an_unknown_filter_value_is_an_error_not_an_empty_queue(
        self, client: TestClient
    ) -> None:
        # A client with a typo in a filter must not be told, in effect, that the queue is empty.
        response = client.get("/v1/cases?state=NOT_A_STATE", headers=auth(ANALYST_TOKEN))
        assert response.status_code >= 400


class TestThePause:
    """Waiting on somebody else, over HTTP."""

    def test_a_pause_excludes_the_wait_and_says_how_much(
        self, client: TestClient, clock: ManualClock
    ) -> None:
        case_id = open_a_case(client)
        client.post(
            f"/v1/cases/{case_id}/info-request",
            json={"reason": "asked Rotterdam for the berth record"},
            headers=auth(ANALYST_TOKEN),
        )
        clock.advance_ms(hours(30))
        sla = client.get(f"/v1/cases/{case_id}/sla", headers=auth(ANALYST_TOKEN)).json()
        assert sla["resolve"]["paused_ms"] == hours(30)
        assert sla["resolve"]["breached"] is False
        resumed = client.post(
            f"/v1/cases/{case_id}/resumption",
            json={"note": "berth record received"},
            headers=auth(ANALYST_TOKEN),
        )
        assert resumed.status_code == 200
        assert resumed.json()["state"] == "IN_REVIEW"
        assert resumed.json()["paused_ms"] == hours(30)

    def test_pausing_twice_is_a_409(self, client: TestClient) -> None:
        case_id = open_a_case(client)
        body = {"reason": "asked Rotterdam for the berth record"}
        client.post(f"/v1/cases/{case_id}/info-request", json=body, headers=auth(ANALYST_TOKEN))
        again = client.post(
            f"/v1/cases/{case_id}/info-request", json=body, headers=auth(ANALYST_TOKEN)
        )
        assert again.status_code == 409


class TestTheHullScreen:
    """The 360 endpoint, and the two time axes it insists on."""

    def test_it_answers_with_both_axes_and_the_caveats(self, client: TestClient) -> None:
        open_a_case(client)
        view = client.get(f"/v1/vessels/{HULL}", headers=auth(ANALYST_TOKEN)).json()
        assert view["vessel_key"] == HULL
        assert view["as_of"].startswith("20")
        assert view["known_at"]
        assert any("terrestrial AIS" in item for item in view["caveats"])

    def test_the_hull_s_cases_are_listed_on_it(self, client: TestClient) -> None:
        case_id = open_a_case(client)
        view = client.get(f"/v1/vessels/{HULL}", headers=auth(ANALYST_TOKEN)).json()
        assert [item["case_id"] for item in view["history"]["cases"]] == [case_id]

    def test_asking_as_at_an_earlier_moment_is_honoured(self, client: TestClient) -> None:
        open_a_case(client)
        earlier = client.get(
            f"/v1/vessels/{HULL}?as_of_ms={NOW_MS - 10_000}", headers=auth(ANALYST_TOKEN)
        ).json()
        assert earlier["as_of_ms"] == NOW_MS - 10_000

    def test_a_designation_is_not_merged_with_an_inference(self, client: TestClient) -> None:
        view = client.get(f"/v1/vessels/{HULL}", headers=auth(ANALYST_TOKEN)).json()
        assert "direct" in view["sanctions"]
        assert "inferred" in view["sanctions"]
        assert "not a designation of this vessel" in view["sanctions"]["inferred"]["explanation"]


class TestOps:
    """What a deployment can check."""

    def test_healthz_touches_nothing(self, client: TestClient) -> None:
        assert client.get("/healthz").json() == {"status": "ok"}

    def test_readyz_says_which_resolver_and_repository_are_live(self, client: TestClient) -> None:
        # "The static token resolver is live in staging" should be visible, not discovered.
        body = client.get("/readyz").json()
        assert body["status"] == "ready"
        assert body["resolver"] == "static"
        assert body["repository"] == "SqlRepository"

    def test_the_openapi_document_is_served(self, client: TestClient) -> None:
        document = client.get("/openapi.json").json()
        assert "/v1/cases" in document["paths"]
        assert "/v1/cases/{case_id}/approval" in document["paths"]
