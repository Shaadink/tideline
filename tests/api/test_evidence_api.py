"""Module 16: evidence over HTTP, from "build me one" to "prove it" (feature M9).

The whole point of the feature is that the recipient does not have to trust anybody, so this
test plays all three parts: the investigator who builds a pack, the regulator who downloads it,
and the verifier who checks it with nothing but the file.

What it holds the API to:

* **releasing evidence is a compliance act.** An analyst may build a pack for their own
  investigation and may not release one to a regulator or a customer.
* **the digest a client is promised is the digest it receives**, in a header as well as inside
  the zip, so the bytes can be checked before the file is opened.
* **a pack downloaded and verified comes back clean; a pack altered by one byte does not**, and
  the failure says which of the three checks failed.
* **a pack signed by somebody else verifies, and is reported as not ours** - the one failure
  verification alone cannot catch, because a forged pack verifies perfectly under the forger's
  key.
* **another tenant's pack is reported absent**, never forbidden.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import orjson
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tideline.api.auth import StaticTokenResolver
from tideline.api.deps import build_context
from tideline.api.main import create_app
from tideline.api.ratelimit import Allowance, TokenBucketLimiter
from tideline.api.routers.evidence import DIGEST_HEADER, KEY_HEADER
from tideline.common.config import get_settings
from tideline.common.hashing import sha256_hex
from tideline.common.licences import SourceFidelity
from tideline.common.timeutil import MS_PER_DAY, SENTINEL_END_MS, ManualClock, from_epoch_ms
from tideline.detect.base import DetectionCode, Factor, Finding, Severity
from tideline.evidence.manifest import MANIFEST_NAME, SIGNATURE_NAME
from tideline.evidence.pack import EVIDENCE_NAME, REPORT_NAME, zip_bytes_for
from tideline.evidence.sign import EvidenceSigner, generate_key
from tideline.evidence.store import InMemoryPackStore
from tideline.reference.sanctions.models import (
    ListId,
    Measure,
    SanctionsAssertion,
    SubjectType,
)
from tideline.screening.screen import Screener
from tideline.workbench.cases import CaseService
from tideline.workbench.source import MemorySource

pytestmark = [pytest.mark.api, pytest.mark.integration]

NOW_MS = 1_796_000_000_000
TENANT = "tenant-nordea"
OTHER_TENANT = "tenant-sparbank"
HULL = "imo:9074729"

ANALYST_TOKEN = "tok-analyst"
COMPLIANCE_TOKEN = "tok-compliance"
OBSERVER_TOKEN = "tok-observer"
ADMIN_TOKEN = "tok-admin"
OUTSIDER_TOKEN = "tok-outsider"

TOKENS: dict[str, dict[str, Any]] = {
    ANALYST_TOKEN: {
        "actor_id": "ana",
        "display_name": "Ana Ruiz",
        "roles": ["ANALYST"],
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
    ADMIN_TOKEN: {
        "actor_id": "ops",
        "display_name": "Ops",
        "roles": ["ADMIN"],
        "tenant_id": TENANT,
    },
    OUTSIDER_TOKEN: {
        "actor_id": "other-compliance",
        "display_name": "Outsider",
        "roles": ["ANALYST", "COMPLIANCE"],
        "tenant_id": OTHER_TENANT,
    },
}


def auth(token: str) -> dict[str, str]:
    """An Authorization header."""
    return {"Authorization": f"Bearer {token}"}


def finding() -> Finding:
    """One detection about the hull this test packs."""
    start = NOW_MS - 3 * MS_PER_DAY
    return Finding(
        code=DetectionCode.DARK_GAP,
        vessel_key=HULL,
        window_start_ms=start,
        window_end_ms=start + 11 * 3_600_000,
        rule_version="detect/1",
        severity=Severity.HIGH,
        factors=(Factor(name="gap_hours", observed=11.0, threshold=2.0, unit="h"),),
    )


def designation() -> SanctionsAssertion:
    """One designation in force on that hull."""
    return SanctionsAssertion(
        assertion_id=sha256_hex(b"uk:SYN0001")[:32],
        list_id=ListId.UK_SANCTIONS,
        snapshot_hash="a" * 64,
        subject_key="uk:SYN0001",
        subject_type=SubjectType.VESSEL,
        subject_name="NORDIC EMBER",
        imo=9074729,
        programme="RUS",
        measure=Measure.VESSEL_BLOCKING,
        valid_from_ms=NOW_MS - 30 * MS_PER_DAY,
        valid_to_ms=SENTINEL_END_MS,
        system_from_ms=NOW_MS - 30 * MS_PER_DAY,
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
def signer() -> EvidenceSigner:
    """A signing key that exists only for this test."""
    return EvidenceSigner(generate_key())


@pytest.fixture
def source() -> MemorySource:
    """A hull with a detection, a designation and a name."""
    memory = MemorySource()
    memory.add_findings([finding()])
    memory.add_designations(HULL, [designation()])
    memory.set_facts(HULL, {"imo": 9074729, "name": "NORDIC EMBER", "flag": "PA"})
    return memory


@pytest.fixture
def app(clock: ManualClock, signer: EvidenceSigner, source: MemorySource) -> FastAPI:
    """A real application that can build, store and verify packs."""
    return create_app(
        context=build_context(
            resolver=StaticTokenResolver(TOKENS),
            service=CaseService(clock=clock),
            source=source,
            settings=get_settings(),
            clock=clock,
            screener=Screener([designation()]),
            signer=signer,
            packs=InMemoryPackStore(),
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


def build(client: TestClient, token: str = COMPLIANCE_TOKEN, **body: Any) -> dict[str, Any]:
    """Build a pack over HTTP and return its row."""
    payload: dict[str, Any] = {"subject_kind": "vessel", "subject_key": HULL}
    payload.update(body)
    response = client.post("/v1/evidence/packs", json=payload, headers=auth(token))
    assert response.status_code == 201, response.text
    out: dict[str, Any] = response.json()
    return out


def download(client: TestClient, pack_id: str, token: str = COMPLIANCE_TOKEN) -> Any:
    """Download a pack and return the response."""
    return client.get(f"/v1/evidence/packs/{pack_id}/download", headers=auth(token))


class TestBuildingAPack:
    """What the API returns before anybody downloads anything."""

    def test_a_pack_is_built_and_describes_itself(self, client: TestClient) -> None:
        row = build(client)
        assert row["pack_id"].startswith("pack_")
        assert len(row["manifest_digest"]) == 64
        assert row["signature"]["algorithm"] == "ed25519"
        # The manifest lists what it covers. It does not list itself or the signature over it:
        # a file cannot carry its own digest, and a verifier checks those two separately.
        assert {item["path"] for item in row["files"]} == {
            EVIDENCE_NAME,
            REPORT_NAME,
            "HOW_TO_VERIFY.md",
        }
        assert MANIFEST_NAME not in {item["path"] for item in row["files"]}
        assert SIGNATURE_NAME not in {item["path"] for item in row["files"]}

    def test_the_pack_states_what_it_does_not_cover(self, client: TestClient) -> None:
        assert any("lists and feeds" in caveat for caveat in build(client)["caveats"])

    def test_the_same_question_twice_produces_the_same_pack(self, client: TestClient) -> None:
        first = build(client, as_of_ms=NOW_MS, known_at_ms=NOW_MS)
        again = build(client, as_of_ms=NOW_MS, known_at_ms=NOW_MS)
        assert first["pack_id"] == again["pack_id"]
        assert first["manifest_digest"] == again["manifest_digest"]

    def test_a_pack_about_an_earlier_moment_is_a_different_pack(self, client: TestClient) -> None:
        earlier = build(client, as_of_ms=NOW_MS - 90 * MS_PER_DAY)
        assert earlier["manifest_digest"] != build(client)["manifest_digest"]

    def test_a_hull_with_nothing_recorded_is_refused_rather_than_signed(
        self, client: TestClient
    ) -> None:
        # A signature over no evidence carries authority it has not earned.
        response = client.post(
            "/v1/evidence/packs",
            json={"subject_kind": "vessel", "subject_key": "imo:9552943"},
            headers=auth(COMPLIANCE_TOKEN),
        )
        assert response.status_code == 400
        assert response.json()["error"] == "pack_error"

    def test_a_pack_is_listed_and_readable_afterwards(self, client: TestClient) -> None:
        row = build(client)
        listed = client.get("/v1/evidence/packs", headers=auth(COMPLIANCE_TOKEN)).json()
        assert listed["total"] == 1
        single = client.get(
            f"/v1/evidence/packs/{row['pack_id']}", headers=auth(COMPLIANCE_TOKEN)
        ).json()
        assert single["manifest_digest"] == row["manifest_digest"]

    def test_a_case_pack_carries_the_case_and_the_hull_evidence(
        self, client: TestClient, app: FastAPI
    ) -> None:
        from tideline.detect.base import Severity as Sev
        from tideline.workbench.models import Actor, CaseAlert, Role

        service = app.state.workbench.service
        analyst = Actor(
            actor_id="ana",
            display_name="Ana Ruiz",
            roles=frozenset({Role.ANALYST}),
            tenant_id=TENANT,
        )
        case = service.open_case(
            analyst,
            vessel_key=HULL,
            alerts=(
                CaseAlert(
                    alert_id="alert-1",
                    code="DARK_GAP",
                    vessel_key=HULL,
                    severity=Sev.HIGH,
                    window_start_ms=NOW_MS - 11 * 3_600_000,
                    window_end_ms=NOW_MS,
                ),
            ),
        )
        row = build(client, subject_kind="case", subject_key=case.case_id)
        assert row["subject"] == {"kind": "case", "key": case.case_id}

        body = download(client, row["pack_id"]).content
        import zipfile
        from io import BytesIO

        with zipfile.ZipFile(BytesIO(body)) as archive:
            document = orjson.loads(archive.read(EVIDENCE_NAME))
        assert document["case"]["case_id"] == case.case_id
        assert document["findings"]
        assert document["case"]["audit_digest"]

    def test_a_case_on_another_tenant_cannot_be_packed(self, client: TestClient) -> None:
        response = client.post(
            "/v1/evidence/packs",
            json={"subject_kind": "case", "subject_key": "case-does-not-exist"},
            headers=auth(COMPLIANCE_TOKEN),
        )
        assert response.status_code == 404
        assert response.json()["error"] == "case_not_found"


class TestWhoMayExportAndRelease:
    """Building is investigation; releasing is a compliance act."""

    def test_an_analyst_may_build_an_internal_pack(self, client: TestClient) -> None:
        row = build(client, token=ANALYST_TOKEN, audience="INTERNAL")
        assert row["pack_id"]

    def test_an_analyst_may_not_release_to_a_regulator(self, client: TestClient) -> None:
        response = client.post(
            "/v1/evidence/packs",
            json={"subject_key": HULL, "audience": "REGULATOR"},
            headers=auth(ANALYST_TOKEN),
        )
        assert response.status_code == 403
        assert "releasing evidence" in response.json()["message"]

    def test_an_analyst_may_not_release_to_a_customer(self, client: TestClient) -> None:
        response = client.post(
            "/v1/evidence/packs",
            json={"subject_key": HULL, "audience": "CUSTOMER"},
            headers=auth(ANALYST_TOKEN),
        )
        assert response.status_code == 403

    def test_compliance_may_release(self, client: TestClient) -> None:
        assert build(client, token=COMPLIANCE_TOKEN, audience="REGULATOR")["pack_id"]

    def test_an_administrator_is_not_an_investigator(self, client: TestClient) -> None:
        response = client.post(
            "/v1/evidence/packs", json={"subject_key": HULL}, headers=auth(ADMIN_TOKEN)
        )
        assert response.status_code == 403

    def test_an_observer_may_read_a_pack(self, client: TestClient) -> None:
        row = build(client)
        assert download(client, row["pack_id"], token=OBSERVER_TOKEN).status_code == 200

    def test_an_unauthenticated_request_is_refused(self, client: TestClient) -> None:
        assert client.get("/v1/evidence/packs").status_code == 401


class TestDownloading:
    """The bytes, and the headers that let them be checked before they are opened."""

    def test_the_download_is_a_zip_with_a_filename(self, client: TestClient) -> None:
        row = build(client)
        response = download(client, row["pack_id"])
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/zip"
        assert row["pack_id"] in response.headers["content-disposition"]
        assert response.content[:2] == b"PK"

    def test_the_digest_promised_is_the_digest_delivered(self, client: TestClient) -> None:
        row = build(client)
        response = download(client, row["pack_id"])
        assert response.headers[DIGEST_HEADER] == row["manifest_digest"]
        assert response.headers[KEY_HEADER] == row["signature"]["key_id"]

    def test_the_digest_in_the_header_is_the_digest_of_the_manifest_inside(
        self, client: TestClient
    ) -> None:
        import zipfile
        from io import BytesIO

        row = build(client)
        response = download(client, row["pack_id"])
        with zipfile.ZipFile(BytesIO(response.content)) as archive:
            manifest_bytes = archive.read(MANIFEST_NAME)
        assert sha256_hex(manifest_bytes) == response.headers[DIGEST_HEADER]

    def test_another_tenant_is_told_the_pack_does_not_exist(self, client: TestClient) -> None:
        row = build(client)
        response = download(client, row["pack_id"], token=OUTSIDER_TOKEN)
        assert response.status_code == 404
        assert response.json()["error"] == "pack_not_found"

    def test_another_tenant_sees_an_empty_list(self, client: TestClient) -> None:
        build(client)
        assert client.get("/v1/evidence/packs", headers=auth(OUTSIDER_TOKEN)).json()["total"] == 0

    def test_a_pack_that_was_never_built_is_a_404(self, client: TestClient) -> None:
        assert download(client, "pack_nope").status_code == 404


class TestTheKey:
    """Published so a recipient can pin it."""

    def test_the_public_key_is_published_with_its_id(
        self, client: TestClient, signer: EvidenceSigner
    ) -> None:
        row = client.get("/v1/evidence/key", headers=auth(COMPLIANCE_TOKEN)).json()
        assert row["key_id"] == signer.key_id
        assert "BEGIN PUBLIC KEY" in row["public_key_pem"]

    def test_no_private_material_is_published(self, client: TestClient) -> None:
        response = client.get("/v1/evidence/key", headers=auth(COMPLIANCE_TOKEN))
        assert "PRIVATE" not in response.text
        assert set(response.json()) == {"key_id", "algorithm", "profile", "public_key_pem"}


class TestVerifyingOverHttp:
    """What a customer does when they do not want to write code."""

    def test_a_downloaded_pack_verifies(self, client: TestClient) -> None:
        row = build(client)
        body = download(client, row["pack_id"]).content
        response = client.post(
            "/v1/evidence/verify",
            files={"file": ("pack.zip", body, "application/zip")},
            headers=auth(COMPLIANCE_TOKEN),
        )
        assert response.status_code == 200, response.text
        report = response.json()
        assert report["verified"] is True
        assert report["key_is_ours"] is True
        assert report["manifest_digest"] == row["manifest_digest"]
        assert report["problems"] == []

    def test_an_altered_pack_is_reported_as_altered_contents(self, client: TestClient) -> None:
        import zipfile
        from io import BytesIO

        row = build(client)
        body = download(client, row["pack_id"]).content
        with zipfile.ZipFile(BytesIO(body)) as archive:
            files = {name: archive.read(name) for name in archive.namelist()}
        files[EVIDENCE_NAME] = files[EVIDENCE_NAME].replace(b"DARK_GAP", b"NOT_A_GAP")
        response = client.post(
            "/v1/evidence/verify",
            files={"file": ("tampered.zip", zip_bytes_for(files), "application/zip")},
            headers=auth(COMPLIANCE_TOKEN),
        )
        report = response.json()
        assert report["verified"] is False
        assert report["files_ok"] is False
        # The signature is still ours: these are told apart deliberately.
        assert report["signature_ok"] is True
        assert any(EVIDENCE_NAME in problem for problem in report["problems"])

    def test_a_pack_signed_by_somebody_else_is_reported_as_not_ours(
        self, client: TestClient, source: MemorySource, clock: ManualClock
    ) -> None:
        # It verifies perfectly - under the forger's key. Only the key id tells them apart, which
        # is why the key is published and why this field exists.
        from tideline.evidence.assemble import content_for_vessel
        from tideline.evidence.pack import build_pack

        forger = EvidenceSigner(generate_key())
        forged = build_pack(
            content_for_vessel(
                source, vessel_key=HULL, tenant_id=TENANT, as_of_ms=NOW_MS, known_at_ms=NOW_MS
            ),
            signer=forger,
            generated_at_ms=NOW_MS,
            generated_by="not-us",
        )
        response = client.post(
            "/v1/evidence/verify",
            files={"file": ("forged.zip", forged.zip_bytes, "application/zip")},
            headers=auth(COMPLIANCE_TOKEN),
        )
        report = response.json()
        assert report["signature_ok"] is True
        assert report["key_is_ours"] is False
        assert any("not this deployment" in problem for problem in report["problems"])

    def test_something_that_is_not_a_pack_is_refused(self, client: TestClient) -> None:
        response = client.post(
            "/v1/evidence/verify",
            files={"file": ("notes.txt", b"hello", "text/plain")},
            headers=auth(COMPLIANCE_TOKEN),
        )
        assert response.status_code == 400
        assert response.json()["error"] == "pack_error"

    def test_the_readiness_endpoint_names_the_key_and_admits_the_storage_is_not_durable(
        self, client: TestClient, signer: EvidenceSigner
    ) -> None:
        row = client.get("/readyz").json()
        assert row["evidence"]["key_id"] == signer.key_id
        assert row["evidence"]["packs"]["durable"] is False


class TestOnePackNeverServedAsAnother:
    """The digest a client was promised stays the digest it receives."""

    def document(self, client: TestClient, pack_id: str) -> dict[str, Any]:
        """Download a pack and read its evidence document."""
        import zipfile
        from io import BytesIO

        with zipfile.ZipFile(BytesIO(download(client, pack_id).content)) as archive:
            out: dict[str, Any] = orjson.loads(archive.read(EVIDENCE_NAME))
        return out

    def test_a_regulator_build_does_not_replace_the_customer_pack(self, client: TestClient) -> None:
        customer = build(client, audience="CUSTOMER")
        regulator = build(client, audience="REGULATOR")
        assert customer["pack_id"] != regulator["pack_id"]
        served = self.document(client, customer["pack_id"])
        assert served["audience"] == "CUSTOMER"
        assert served["generated_by"] == "(withheld)"

    def test_a_rebuild_later_leaves_the_earlier_promise_standing(
        self, client: TestClient, clock: ManualClock
    ) -> None:
        first = build(client, as_of_ms=NOW_MS, known_at_ms=NOW_MS)
        clock.advance_ms(60_000)
        second = build(client, as_of_ms=NOW_MS, known_at_ms=NOW_MS)
        assert first["pack_id"] != second["pack_id"]
        assert download(client, first["pack_id"]).headers[DIGEST_HEADER] == first["manifest_digest"]


class TestVoyagePacks:
    """A hull over a window, over HTTP."""

    def test_a_voyage_pack_is_built(self, client: TestClient) -> None:
        row = build(
            client,
            subject_kind="voyage",
            window_start_ms=NOW_MS - 5 * MS_PER_DAY,
            window_end_ms=NOW_MS,
        )
        assert row["subject"]["kind"] == "voyage"
        assert row["subject"]["key"].startswith(f"{HULL}@")

    @pytest.mark.parametrize(
        "extra",
        [
            {"subject_kind": "voyage"},
            {"subject_kind": "voyage", "window_start_ms": NOW_MS},
            {"subject_kind": "voyage", "window_start_ms": NOW_MS, "window_end_ms": NOW_MS - 1},
            {"subject_kind": "vessel", "window_start_ms": 0, "window_end_ms": NOW_MS},
        ],
    )
    def test_a_window_that_does_not_make_sense_is_refused(
        self, client: TestClient, extra: dict[str, Any]
    ) -> None:
        response = client.post(
            "/v1/evidence/packs",
            json={"subject_key": HULL, **extra},
            headers=auth(COMPLIANCE_TOKEN),
        )
        assert response.status_code == 422
