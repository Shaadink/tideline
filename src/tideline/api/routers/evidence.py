"""The evidence endpoints: build a pack, download it, check one (feature M9).

Four operations, and the fourth is the one that makes the other three mean anything.

``POST /v1/evidence/packs`` assembles the evidence, builds the pack and returns its row: the
manifest digest, the key id, the file list, what was withheld and why. The bytes are fetched
separately, so a client can record the digest it was promised before it downloads anything.

``GET /v1/evidence/packs/{id}/download`` returns the zip, with the manifest digest in a header so
a client can check what it received against what it was told without opening the file.

``GET /v1/evidence/key`` publishes the public key and its id. A recipient who pins this key can
tell a genuine pack from one signed by somebody else entirely - which is the one failure that
verification alone cannot report, because a forged pack verifies perfectly under the forger's own
key.

``POST /v1/evidence/verify`` checks an uploaded pack and reports the three failures apart:
contents altered, file list altered, signature not ours. It exists so a customer can verify
without writing code, and it deliberately needs no authentication beyond a tenant token: it reads
the uploaded bytes and nothing of ours.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, File, Response, UploadFile, status

from tideline.api.deps import ContextDep, PrincipalDep, RateDep
from tideline.api.schemas.evidence import PackIn
from tideline.evidence.assemble import content_for_case, content_for_vessel, content_for_voyage
from tideline.evidence.pack import (
    Audience,
    PackError,
    SubjectKind,
    VoyageWindow,
    build_pack,
    verify_pack,
)
from tideline.evidence.store import require
from tideline.workbench.models import Role

router = APIRouter(prefix="/v1/evidence", tags=["evidence"])

#: Who may build or read a pack. An observer may: a regulator share is read-only and a pack is
#: the artefact a regulator is there for. Building one changes no case state.
MAY_EXPORT = (Role.ANALYST, Role.APPROVER, Role.COMPLIANCE, Role.OBSERVER)

#: Only these may hand a pack to somebody outside the tenant's own investigators.
MAY_RELEASE = (Role.COMPLIANCE, Role.APPROVER)

#: The largest upload the verifier will read.
MAX_VERIFY_BYTES = 32 * 1024 * 1024

#: Headers a download carries so a client can check the bytes without opening the file.
DIGEST_HEADER = "X-Tideline-Manifest-Digest"
KEY_HEADER = "X-Tideline-Key-Id"


@router.post("/packs", status_code=status.HTTP_201_CREATED)
def create_pack(
    body: PackIn,
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
) -> dict[str, Any]:
    """Assemble, sign and store an evidence pack, and return what it is.

    Raises:
        PermissionDenied: if the actor may not export, or may not release a pack outside the
            tenant's own investigators. Releasing evidence to a regulator or a customer is a
            compliance act, not a convenience, so it needs a compliance or approver capability
            even though building an internal pack does not.
        CaseNotFound: if a case pack names a case this tenant does not have.
    """
    principal.actor.require(*MAY_EXPORT, action="exporting evidence")
    audience = Audience(body.audience)
    if audience is not Audience.INTERNAL:
        principal.actor.require(
            *MAY_RELEASE, action=f"releasing evidence to a {audience.value.lower()}"
        )
    tenant = principal.actor.tenant_id or principal.actor_id
    as_of = context.now_ms if body.as_of_ms is None else body.as_of_ms
    known = as_of if body.known_at_ms is None else body.known_at_ms

    kind = SubjectKind(body.subject_kind)
    if kind is SubjectKind.VOYAGE:
        assert body.window_start_ms is not None and body.window_end_ms is not None
        content = content_for_voyage(
            context.source,
            window=VoyageWindow(body.subject_key, body.window_start_ms, body.window_end_ms),
            tenant_id=tenant,
            known_at_ms=context.now_ms if body.known_at_ms is None else body.known_at_ms,
            screener=context.screener,
            derived_from=body.derived_from,
        )
    elif kind is SubjectKind.CASE:
        content = content_for_case(
            context.service,
            context.source,
            actor=principal.actor,
            case_id=body.subject_key,
            as_of_ms=as_of,
            known_at_ms=known,
            screener=context.screener,
            derived_from=body.derived_from,
        )
    else:
        content = content_for_vessel(
            context.source,
            vessel_key=body.subject_key,
            tenant_id=tenant,
            as_of_ms=as_of,
            known_at_ms=known,
            screener=context.screener,
            derived_from=body.derived_from,
        )

    pack = build_pack(
        content,
        signer=context.signer,
        generated_at_ms=context.now_ms,
        generated_by=principal.actor_id,
        audience=audience,
        title=body.title or None,
    )
    context.packs.put(pack)
    return pack.to_row()


@router.get("/packs", status_code=status.HTTP_200_OK)
def list_packs(
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
) -> dict[str, Any]:
    """List the packs this tenant has built, newest first."""
    principal.actor.require(*MAY_EXPORT, action="listing evidence packs")
    tenant = principal.actor.tenant_id or principal.actor_id
    found = context.packs.list(tenant)
    return {"total": len(found), "packs": [item.to_row() for item in found]}


@router.get("/packs/{pack_id}", status_code=status.HTTP_200_OK)
def read_pack_row(
    pack_id: str,
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
) -> dict[str, Any]:
    """Return what a pack is, without its bytes."""
    principal.actor.require(*MAY_EXPORT, action="reading an evidence pack")
    tenant = principal.actor.tenant_id or principal.actor_id
    return require(context.packs, pack_id, tenant_id=tenant).to_row()


@router.get("/packs/{pack_id}/download", status_code=status.HTTP_200_OK)
def download_pack(
    pack_id: str,
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
) -> Response:
    """Return the pack's zip bytes.

    The manifest digest and the key id travel in headers as well as inside the file, so a client
    can compare what it received against what it was promised before it trusts the contents.
    """
    principal.actor.require(*MAY_EXPORT, action="downloading an evidence pack")
    tenant = principal.actor.tenant_id or principal.actor_id
    pack = require(context.packs, pack_id, tenant_id=tenant)
    return Response(
        content=pack.zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{pack.filename}"',
            DIGEST_HEADER: pack.digest,
            KEY_HEADER: pack.signature.key_id,
        },
    )


@router.get("/key", status_code=status.HTTP_200_OK)
def signing_key(
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
) -> dict[str, Any]:
    """Publish the public key packs are signed with, so a recipient can pin it.

    Published because verification alone cannot catch the one attack that matters here: a forged
    pack verifies perfectly under the forger's own key. What tells the two apart is the key id,
    and a recipient can only compare it against one they obtained from us directly.
    """
    principal.actor.require(*MAY_EXPORT, action="reading the signing key")
    return context.signer.to_row()


@router.post("/verify", status_code=status.HTTP_200_OK)
async def verify_uploaded_pack(
    context: ContextDep,
    principal: PrincipalDep,
    _rate: RateDep,
    file: Annotated[UploadFile, File()],
) -> dict[str, Any]:
    """Check an uploaded pack and report each failure separately.

    Nothing of ours is consulted: the manifest, the signature and the public key all come out of
    the uploaded file, which is the point - the answer is the same one the recipient would get
    offline. The key id in the answer is what they then compare against the key published at
    ``GET /v1/evidence/key``.

    Raises:
        PackError: if the upload is larger than the cap, or is not a readable pack.
    """
    principal.actor.require(*MAY_EXPORT, action="verifying an evidence pack")
    content = await file.read()
    if len(content) > MAX_VERIFY_BYTES:
        raise PackError(
            "this upload is larger than the verifier will read",
            bytes_offered=len(content),
            limit=MAX_VERIFY_BYTES,
        )
    report = verify_pack(content)
    row = report.to_row()
    row["key_is_ours"] = report.key_id == context.signer.key_id
    if report.verified and not row["key_is_ours"]:
        row["problems"] = [
            *row["problems"],
            "this pack verifies under a key that is not this deployment's signing key",
        ]
    return row
