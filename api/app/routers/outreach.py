"""`/outreach` — preview what a template says, then *stage* permission to say it. Never send.

Two routes, one law (CONTRACT §8.1):

* `POST /outreach/preview` is a pure read. It resolves the lead, the mirrored template, the consent
  row, the live binding and the caps, renders the exact body, and returns the digest a tap would be
  granted against. Nothing is written: no counter is bumped, no tap row exists afterwards.
* `POST /outreach/send` stages a tap (or, when the owner already approved one, consumes it and hands
  the work to the worker through the outbox). It does not call any messaging provider, and this
  process has no adapter that could.

The provider check is deliberately before the capability is redeemed: a deployment with no
outbound lane must refuse without burning the owner's single-use approval.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, Request

from app.core.errors import ApiError, ErrorCode
from app.core.security import sha256_hex
from app.deps import (API_PREFIX, PROFILE_SESSION_CSRF, enforce_idempotency, identity, profile, require_roles,
                      services_of, tenant_repo)
from app.schemas.messaging import (BindingOut, ConsentOut, GrantOut, OutreachPreviewIn, OutreachPreviewOut,
                                   OutreachSendIn, OutreachStagedOut, PolicyOut, TemplateOut)
from app.services import taps as tap_flow
from app.services.messaging_store import (PLACEHOLDER_RE, SEND_OPERATION, SEND_PATH, TAP_LANE, Refusal,
                                          build_store, grant_digest, outreach_context, refusal_error,
                                          render_body, send_grant_body, shape_model, target_of, with_refusal)
from app.services.ports import TenantRepo

router = APIRouter(prefix="/outreach", tags=["outreach"])
log = logging.getLogger("kalki.outreach")

#: Where a staged tap can be read back. `/taps` is the mounted list route; there is no per-id GET, so
#: pointing at a `/taps/{id}` that does not exist would be the exact lie the contract test forbids.
TAPS_URL = f"{API_PREFIX}/taps"
APPROVE_HINT = ("Approve the tap in the console (/api/v1/taps), then repeat this exact request with "
                "the X-Kalki-Capability header the approval returned.")


@router.post("/preview", response_model=OutreachPreviewOut, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def preview(request: Request, body: OutreachPreviewIn,
                  principal: Any = Depends(identity),
                  repo: TenantRepo = Depends(tenant_repo)) -> OutreachPreviewOut:
    """Render exactly what would be approved, and the digest that approval would bind.

    A POST because the variables make the answer too long for a query string, not because it writes:
    every statement this handler causes is a SELECT, and the test suite asserts that.
    """
    svc = services_of(request)
    store = build_store(svc, repo)
    context = await outreach_context(
        svc, store, entity_id=body.entity_id, template_name=body.template_name,
        language=body.language, variables=body.variables)
    render = render_body((context["template"] or {}).get("body_preview"), body.variables)
    policy = _with_render_check(context["policy"], render)
    grant_body = send_grant_body(entity_id=body.entity_id, campaign_id=body.campaign_id,
                                 template_name=body.template_name, language=body.language,
                                 variables=body.variables)
    return _preview_answer(context, render, policy, grant_digest(grant_body), grant_body)


@router.post("/send", response_model=OutreachStagedOut, status_code=202,
             openapi_extra=profile(PROFILE_SESSION_CSRF), dependencies=[Depends(enforce_idempotency)])
async def send(request: Request, body: OutreachSendIn,
               principal: Any = Depends(require_roles("founder", "operator")),
               repo: TenantRepo = Depends(tenant_repo)) -> OutreachStagedOut:
    """Stage the exact send for an owner's tap. The only 202 in this lane, and nothing runs in it.

    Without a capability the answer is the staged tap (idempotent by body digest: the same act is
    never staged twice). With one, the provider lane is checked first, then the capability is
    redeemed and a worker job is recorded in the outbox. The gateway never sends.
    """
    svc = services_of(request)
    store = build_store(svc, repo)
    context = await outreach_context(
        svc, store, entity_id=body.entity_id, template_name=body.template_name,
        language=body.language, variables=body.variables)
    render = render_body((context["template"] or {}).get("body_preview"), body.variables)
    policy = _with_render_check(context["policy"], render)
    if not policy.get("allowed"):
        raise refusal_error(policy)

    grant_body = send_grant_body(entity_id=body.entity_id, campaign_id=body.campaign_id,
                                 template_name=body.template_name, language=body.language,
                                 variables=body.variables)
    digest = grant_digest(grant_body)
    capability = (request.headers.get(tap_flow.CAPABILITY_HEADER) or "").strip()
    now = int(time.time())

    if capability:
        if not _provider_configured(svc):
            # Before redemption: a 503 that consumed the approval would be worse than no attempt.
            raise ApiError(503, ErrorCode.PROVIDER_NOT_CONFIGURED,
                           "No outbound messaging lane is configured for this deployment, so the "
                           "approved tap cannot be executed. It was not consumed.",
                           details={"lane": TAP_LANE, "tap": "unchanged"})
        consumed = await tap_flow.redeem(request, svc, repo, capability=capability,
                                         action=SEND_OPERATION, path=SEND_PATH, body=grant_body)
        tap_id = str(consumed.get("id") or "")
        await store.record_outbox("job_update", tap_id,
                                  {"tap_id": tap_id, "state": "consumed", "lane": TAP_LANE, "at": now})
        await svc.audit.record(request, action="outreach.dispatch", target=tap_id,
                               actor=principal.user_id, org8=repo.org8,
                               meta={"digest": digest[:16], "template": body.template_name})
        return OutreachStagedOut(
            tap_id=tap_id, state="dispatched", status_url=TAPS_URL, body_sha256=digest,
            action=SEND_OPERATION, path=SEND_PATH, expires_at=int(consumed.get("expires_at") or 0),
            reused=False, sends=False,
            next="The tap is consumed and the worker owns delivery; this process never sends.",
            policy=PolicyOut(**policy))

    existing = await store.find_by_digest(digest, SEND_OPERATION)
    if existing is not None and str(existing.get("status")) in ("staged", "approved"):
        row, reused = existing, True
    else:
        tap_id = tap_flow.new_tap_id()
        row = await store.stage(
            tap_id=tap_id, operation=SEND_OPERATION, path=SEND_PATH, digest=digest,
            entity_id=body.entity_id, campaign_id=body.campaign_id,
            recipient_preview=_recipient_preview(context["entity"]), now=now)
        await store.record_outbox("tap_request", tap_id,
                                  {"tap_id": tap_id, "action": SEND_OPERATION, "lane": TAP_LANE, "at": now,
                                   "note": body.note[:400]})
        reused = False
    await svc.audit.record(request, action="outreach.stage", outcome="pending",
                           target=str(row.get("id") or ""), actor=principal.user_id, org8=repo.org8,
                           meta={"digest": digest[:16], "template": body.template_name, "reused": reused,
                                 "note": body.note[:400]})
    return OutreachStagedOut(
        tap_id=str(row.get("id") or ""), state="staged", status_url=TAPS_URL, body_sha256=digest,
        action=SEND_OPERATION, path=SEND_PATH, expires_at=int(row.get("expires_at") or 0),
        reused=reused, sends=False, next=APPROVE_HINT, policy=PolicyOut(**policy))


# --------------------------------------------------------------------------------------


def _provider_configured(svc: Any) -> bool:
    """Whether a downstream lane exists to execute an approved tap.

    Injected by the composition root (`extras`), never guessed from a URL: this build has no
    provider, and the route says so with a stable code instead of redeeming an approval it cannot
    honour. The gateway itself never calls the provider, configured or not.
    """
    return bool(getattr(svc, "extras", {}).get("outreach_provider"))


def _with_render_check(policy: dict[str, Any], render: str) -> dict[str, Any]:
    """The mirror said N variables, but the body still has a placeholder after substitution.

    That is a hole in the message (e.g. a template with `{{4}}` and `variable_count=3`), and it is
    refused with the same code the count mismatch uses rather than sent half-rendered.
    """
    if PLACEHOLDER_RE.search(render):
        return with_refusal(policy, Refusal(
            "template_variables",
            "The mirrored template still has an unfilled placeholder after this request's "
            "substitutions; refusing rather than sending a message with a hole in it."))
    return policy


def _preview_answer(context: dict[str, Any], render: str, policy: dict[str, Any], digest: str,
                    grant_body: dict[str, Any]) -> OutreachPreviewOut:
    entity = context["entity"]
    consent = context["consent"]
    binding = context["binding"]
    return OutreachPreviewOut(
        target=_target(entity),
        template=shape_model(TemplateOut, context["template"]) if context["template"] else None,
        render=render, render_sha256=sha256_hex(render),
        consent=(shape_model(ConsentOut, consent,
                             target_tail=(str(consent.get("target_e164"))[-4:]
                                          if consent.get("target_e164") else None))
                 if consent else None),
        binding=(shape_model(BindingOut, binding, verification=(
            "verified by the provider's own record"
            if str(binding.get("status")) in ("connected", "degraded") and binding.get("phone_tail")
            else "not verified by this deployment: a number is only stored from the provider's answer"))
            if binding else None),
        grant=GrantOut(action=SEND_OPERATION, method="POST", path=SEND_PATH, lane=TAP_LANE,
                       body_sha256=digest, canonical_body=grant_body,
                       expires_in=int(context["limits"]["tap_ttl"])),
        policy=PolicyOut(**policy), staged=False, sends=False)


def _target(entity: dict[str, Any] | None) -> dict[str, Any]:
    """The lead as a preview may show it: tail only, never the full MSISDN."""
    number = target_of(entity)
    return {"entity_id": str((entity or {}).get("id") or ""),
            "name": str((entity or {}).get("name") or "")[:120],
            "phone_tail": number[-4:] if number else "",
            "reachable": bool(number),
            "suppressed": bool(str((entity or {}).get("suppression_reason") or "").strip())}


def _recipient_preview(entity: dict[str, Any] | None) -> str:
    number = target_of(entity)
    name = str((entity or {}).get("name") or "")[:60]
    return f"{name} · +{'•' * 4}{number[-4:]}" if number else name


__all__ = ["router"]
