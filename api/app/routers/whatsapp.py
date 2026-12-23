"""`/whatsapp` — the sending account and the template mirror, and nothing that sends.

The provider token is the one thing this surface must never leak. It is written once (sealed by
`CredentialVault`, the same AES-256-GCM envelope the rest of the control plane uses) and read back
never: no response model on this router has a field for it, and the account is reported by tail only,
because a console needs "…3210" to recognise a number and has no use for the whole MSISDN.

What a caller may not do here is as important as what they may:

* a caller cannot make a binding `connected`. `chk_binding_connected_complete` demands a
  provider-verified number and `connected_at`; this route has neither, so it writes/updates a
  `pending` row and says so. Connecting is the browser callback's job (`/connect/callback`).
* a caller cannot overwrite a live credential. `org_credentials.uq_credentials_live` allows one
  unrevoked row per (org, provider, kind); rotating is revoke-then-write (DELETE here, then POST),
  which is also the audit story.
* a caller cannot address another tenant. Every statement is built by a store whose `org_id` came
  from the session's `TenantRepo`; no request field names an organisation.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.core.errors import ApiError, ErrorCode
from app.core.security import new_id
from app.deps import (PROFILE_SESSION_CSRF, PROFILE_SESSION_READ, enforce_idempotency, identity, profile,
                      require_roles, services_of, tenant_repo)
from app.schemas.messaging import (BindingDeleteOut, BindingOut, BindingStateOut, BindingWriteIn, CredentialPublic,
                                   TemplateListOut, TemplateOut, TemplateStatus)
from app.services.messaging_store import (CREDENTIAL_KIND, build_store, effective_limits, is_duplicate,
                                          org_limits, shape_model)
from app.services.ports import TenantRepo
from app.services.wa_verifier import normalize_e164

router = APIRouter(prefix="/whatsapp", tags=["whatsapp"])
log = logging.getLogger("kalki.whatsapp")

LIVE_STATUSES = ("connected", "degraded")


@router.get("/binding", response_model=BindingStateOut, openapi_extra=profile(PROFILE_SESSION_READ))
async def get_binding(request: Request, principal: Any = Depends(identity),
                      repo: TenantRepo = Depends(tenant_repo)) -> BindingStateOut:
    """The org's sending account, masked. `phone_tail` is the only part of the number that travels."""
    svc = services_of(request)
    return await _state(svc, build_store(svc, repo))


@router.post("/binding", response_model=BindingStateOut, openapi_extra=profile(PROFILE_SESSION_CSRF),
             dependencies=[Depends(enforce_idempotency)])
async def write_binding(request: Request, body: BindingWriteIn,
                        principal: Any = Depends(require_roles("founder")),
                        repo: TenantRepo = Depends(tenant_repo)) -> BindingStateOut:
    """Create or update the account row; seal a supplied secret; never promote it to `connected`.

    The secret is a `SecretStr` in the model and is sealed before a row exists. What comes back is
    the same masked state GET returns.
    """
    svc = services_of(request)
    store = build_store(svc, repo)
    existing = await store.live_binding() or await store.latest_binding()
    if existing is not None and str(existing.get("status")) in LIVE_STATUSES:
        # A live account is the one the provider confirmed. Re-pointing its number or key from a
        # request body would make the verified row say something nobody verified.
        raise ApiError(409, ErrorCode.CONFLICT,
                       "A live sending account is already bound. Revoke it first "
                       "(DELETE /whatsapp/binding), then write the replacement.",
                       details={"binding_id": str(existing.get("id") or "")[:64]})
    credential_id = str(existing.get("credential_ref") or "") if existing else ""
    sealed_id = ""
    try:
        if body.credential is not None:
            live = [c for c in await store.live_credentials()
                    if str(c.get("kind") or "") == CREDENTIAL_KIND and not c.get("revoked_at")]
            if live:
                # Rotation is explicit: revoke the old row, then write. Silently replacing would leave
                # a binding pointing at a key that no longer decrypts and no audit entry saying why.
                raise ApiError(409, ErrorCode.CONFLICT,
                               "A live messaging credential already exists for this organisation. "
                               "Revoke it first (DELETE /whatsapp/binding), then write the new one.",
                               details={"credential_id": str(live[0].get("id") or "")[:64]})
            sealed = await store.seal_credential(
                label=(body.label or body.display_name or "WhatsApp sending account"),
                payload=body.credential.get_secret_value(), actor=principal.user_id)
            credential_id = sealed_id = str(sealed.get("id") or "")

        phone = ""
        if body.phone:
            normalized = normalize_e164(body.phone)
            if not normalized:
                raise ApiError(422, ErrorCode.INVALID_BODY, "phone must be a valid E.164 number.",
                               details={"fields": ["phone"]})
            phone = normalized.lstrip("+")

        if existing is None:
            row = await store.create_binding({
                "id": new_id(), "binding_kind": body.binding_kind, "wa_account_ref": body.account_ref,
                "phone_number_ref": body.phone_number_ref, "phone_e164": phone or None,
                "display_name": body.display_name, "limit_tier": body.limit_tier,
                "credential_ref": credential_id or None,
                "webhook_state": body.webhook_state or "unverified"}, actor=principal.user_id)
        else:
            row = await store.update_binding(str(existing["id"]), {
                "display_name": body.display_name or None, "limit_tier": body.limit_tier,
                "wa_account_ref": body.account_ref, "phone_number_ref": body.phone_number_ref or None,
                "phone_e164": phone or None, "credential_ref": credential_id or None,
                "webhook_state": body.webhook_state})
            if row is None:
                raise ApiError(404, ErrorCode.NOT_FOUND, "Binding not found.")
    except ApiError:
        if sealed_id:
            await _quiet_revoke(store, sealed_id)
        raise
    except Exception as exc:
        if sealed_id:
            await _quiet_revoke(store, sealed_id)
        if is_duplicate(exc):
            raise ApiError(409, ErrorCode.CONFLICT,
                           "That account reference is already bound for this organisation.") from exc
        raise
    await svc.audit.record(request, action="whatsapp.binding.write", target=str(row.get("id") or ""),
                           actor=principal.user_id, org8=repo.org8,
                           meta={"credential": bool(credential_id), "kind": body.binding_kind})
    return await _state(svc, store)


@router.delete("/binding", response_model=BindingDeleteOut, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def delete_binding(request: Request, principal: Any = Depends(require_roles("founder")),
                         repo: TenantRepo = Depends(tenant_repo)) -> BindingDeleteOut:
    """Disconnect the account and revoke its credential. The key row stays, revoked.

    `kalki_api` has no DELETE grant on `org_credentials`, and the row is what settles "which key was
    live when that message went out" later.
    """
    svc = services_of(request)
    store = build_store(svc, repo)
    existing = await store.live_binding() or await store.latest_binding()
    if existing is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "No sending account is bound for this organisation.")
    binding_id = str(existing.get("id") or "")
    credential_id = str(existing.get("credential_ref") or "")
    if credential_id:
        await store.revoke_credential(credential_id)
        disconnected = await store.disconnect_bindings(credential_id, "owner-revoked")
    else:
        disconnected = 0
    if not disconnected:
        disconnected = await store.disconnect_binding(binding_id, "owner-revoked")
    await svc.audit.record(request, action="whatsapp.binding.delete", target=binding_id,
                           actor=principal.user_id, org8=repo.org8,
                           meta={"credential": bool(credential_id), "bindings": disconnected})
    return BindingDeleteOut(
        disconnected=bool(disconnected), binding_id=binding_id[:64], credential_id=credential_id[:64],
        note=("The credential row is revoked, not deleted; the binding is disconnected and sends nothing."
              if credential_id else "The binding is disconnected."))


@router.get("/templates", response_model=TemplateListOut, openapi_extra=profile(PROFILE_SESSION_READ))
async def list_templates(request: Request, principal: Any = Depends(identity),
                         repo: TenantRepo = Depends(tenant_repo),
                         status: TemplateStatus | None = Query(default=None),
                         limit: int = Query(default=100, ge=1, le=200)) -> TemplateListOut:
    """The mirror, read-only. Approval happens on the provider's side; this surface only reports it."""
    store = build_store(services_of(request), repo)
    rows = await store.list_templates(status, limit)
    return TemplateListOut(
        items=[shape_model(TemplateOut, row) for row in rows], source="mirror", writable=False,
        note=("The mirror is written by the connector's template sync. This surface only reads it; "
              "an unapproved template is shown with its status, never silently sent."))


# --------------------------------------------------------------------------------------


async def _state(svc: Any, store: Any) -> BindingStateOut:
    rows = await store.list_bindings(20)
    live = next((row for row in rows if str(row.get("status")) in LIVE_STATUSES), None)
    chosen = live or (rows[0] if rows else None)
    credential = None
    if chosen and chosen.get("credential_ref"):
        credential = next((c for c in await store.live_credentials()
                           if str(c.get("id") or "") == str(chosen["credential_ref"])), None)
    settings = await org_limits(store, svc)
    limits = effective_limits(svc, settings)
    counts: dict[str, int] = {}
    for row in await store.list_templates(None, 200):
        key = str(row.get("status") or "draft")
        counts[key] = counts.get(key, 0) + 1
    note = ("No sending account is bound. Connect one through /connect or POST /whatsapp/binding."
            if chosen is None else
            "A phone number is only ever reported from the provider's own answer; this surface cannot "
            "verify one and never claims to.")
    return BindingStateOut(
        binding=shape_model(BindingOut, chosen, verification=(
            "verified by the provider's own record"
            if chosen and str(chosen.get("status")) in LIVE_STATUSES and chosen.get("phone_tail")
            else "not verified by this deployment: a number is only stored from the provider's answer")
        ) if chosen else None,
        credential=shape_model(CredentialPublic, credential) if credential else None,
        caps={"whatsapp_per_day": limits["daily"], "whatsapp_per_hour": limits["hourly"],
              "min_spacing_seconds": limits["spacing"], "send_window_local": list(limits["window"]),
              "timezone": str(settings.get("timezone") or "Asia/Kolkata"),
              "tap_ttl_seconds": limits["tap_ttl"],
              "binding_limit_tier": str((chosen or {}).get("limit_tier") or ""),
              "binding_limit_daily": (chosen or {}).get("limit_daily"),
              "quality_rating": str((chosen or {}).get("quality_rating") or "")},
        templates=counts, note=note)


async def _quiet_revoke(store: Any, credential_id: str) -> None:
    """Undo a seal whose row could not be written. Logs the type, never the secret or the SQL."""
    try:
        await store.revoke_credential(credential_id)
    except Exception as exc:  # the original error is the one the caller must see
        log.warning("could not revoke an orphaned credential kind=%s", type(exc).__name__)

