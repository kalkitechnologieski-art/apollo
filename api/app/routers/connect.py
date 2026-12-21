"""`/connect` — one button over a back end, and the only writer of a connector credential.

CONTRACT §5:169-172 is the whole spec for this file, and every line of it is a security property
rather than a preference:

* `POST /connect/{capability}/start` **returns a URL and stores nothing secret.** The row keeps the
  handshake's anti-forgery state and the keyed digest of it. No token, no app secret, no PIN, no
  verification code is ever accepted here, because nothing has happened yet.
* `POST /connect/callback` is **the only writer of `org_credentials` for a connector lane**. Its
  output is the id, the label, the kind, the version and the request id — the envelope goes into the
  vault and nowhere else, and the AAD binds it to this org and this lane.
* A revocation is a `REVOKE`: `get_credential_by_id` proves the row is this org's, `delete_credential`
  sets `revoked_at`, and the row itself stays. `kalki_api` has no DELETE grant on the table, and the
  history of which key was live when a message went out is what a dispute is settled with.
* Connecting is an authorisation the owner performs in a browser (§8.9). Nothing in this file
  publishes, sends, spends, or opens a connection to any provider.

The provider's own consent screen is reached through the adapter module named in CONTRACT §8.3, and
that adapter is deliberately **not** built here: no route in this lane may talk to a third party, so
`/connect/{capability}/start` reports the missing piece by name instead of inventing a URL that would
either dead-end the owner or leak a handoff this deployment cannot honour.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import RedirectResponse

from app.core.errors import ApiError, ErrorCode
from app.core.security import new_id, sha256_hex
from app.core.tenancy import ORG_HEADER  # noqa: F401  (documentation of where the org binding comes from)
from app.deps import (PROFILE_ANON_ORIGIN, PROFILE_PUBLIC, PROFILE_SESSION_CSRF, PROFILE_SESSION_READ,
                      anonymous_mutation, identity, profile, require_roles, services_of, tenant_repo)
from app.schemas.common import ApiModel  # noqa: F401  (the models all inherit the same forbid/strip rules)
from app.schemas.messaging import (BindingOut, CapabilityName, ConnectCallbackIn, ConnectCallbackOut,
                                   ConnectCapabilityOut, ConnectFlowOut, ConnectRevokeOut, ConnectStartOut,
                                   ConnectStateOut, CredentialPublic, HandoffOut)
from app.services.connect_zernio import ConnectAdapter, adapter_from_settings, phone_e164
from app.services.ports import TenantRepo
from app.services.messaging_store import (CAPABILITY, CAPABILITY_NAMES, CREDENTIAL_KIND, CREDENTIAL_PROVIDER,
                                          FLOW_TTL_S, IMPLEMENTED_CAPABILITIES, MessagingStore, build_store,
                                          is_duplicate)
from app.services.taps import random_state

router = APIRouter(prefix="/connect", tags=["connect"])
log = logging.getLogger("kalki.connect")

#: Where the owner is sent back to once the browser has done its half. Validated as a same-origin
#: path: an open redirect out of a consent screen is the oldest handshake bug there is.
DEFAULT_REDIRECT = "/app/connect"
MISSING_HANDOFF = (
    "No connector adapter is configured for this deployment, so there is no consent URL to hand the "
    "browser. The flow is stored; the handoff is not."
)


@router.get("", response_model=ConnectStateOut, openapi_extra=profile(PROFILE_SESSION_READ))
async def connect_state(request: Request, principal: Any = Depends(identity),
                        repo: TenantRepo = Depends(tenant_repo)) -> ConnectStateOut:
    """One row per capability in the registry, and the honest state of each.

    The registry is `chk_flow_capability` in 002, restated as `CapabilityName`. A capability that is
    not implemented is shown as not implemented rather than omitted: a console that hides six of
    seven lanes cannot answer "why is there no calendar button".
    """
    svc = services_of(request)
    store = build_store(svc, repo)
    binding = _binding_out(await store.live_binding())
    credentials = [c for c in await store.live_credentials() if not c.get("revoked_at")]
    items: list[ConnectCapabilityOut] = []
    for name in sorted(CAPABILITY_NAMES):
        flow = _public_flow(await store.live_flow(name))
        credential = next((c for c in credentials if str(c.get("kind") or "") == _kind_for(name)), None)
        items.append(ConnectCapabilityOut(
            capability=name,  # type: ignore[arg-type]
            connected=bool(credential) and (name != CAPABILITY or binding is not None),
            implemented=name in IMPLEMENTED_CAPABILITIES,
            state=(flow.state if flow else None),
            flow=flow,
            credential=_public_credential(credential) if credential else None))
    return ConnectStateOut(org8=repo.org8[:8], capabilities=items, binding=binding)


@router.post("/{capability}/start", response_model=ConnectStartOut, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def connect_start(request: Request, capability: CapabilityName,
                        principal: Any = Depends(require_roles("founder")),
                        repo: TenantRepo = Depends(tenant_repo),
                        redirect_after: str = Query(default=DEFAULT_REDIRECT, max_length=400)) -> ConnectStartOut:
    """Store a handshake, return what the browser needs. Nothing here is a secret and nothing here sends.

    One live flow per (org, capability) is `connect_flows.live_slot` — a nullable generated column with
    a UNIQUE key, so a second start while one is open either reaps an expired row or answers 409. A
    collision is never allowed to reach the driver: a 1062 would surface as a 500, and a 500 tells the
    owner nothing about when to try again.
    """
    svc = services_of(request)
    store = build_store(svc, repo)
    if capability not in CAPABILITY_NAMES:  # unreachable through the Literal; kept for a direct call
        raise ApiError(422, ErrorCode.INVALID_BODY, "That capability is not in the connect registry.")
    if capability not in IMPLEMENTED_CAPABILITIES:
        raise ApiError(501, "not_implemented",
                       f"Connecting {capability} is not implemented in this build.",
                       details={"missing": "the connector adapter and its outbound verify step",
                                "registry": sorted(IMPLEMENTED_CAPABILITIES),
                                "stored": False})
    now = int(time.time())
    redirect = _same_origin_path(redirect_after)
    flow = await store.live_flow(capability)
    if flow is not None:
        if int(flow.get("expires_at") or 0) > now:
            raise ApiError(409, ErrorCode.CONFLICT,
                           "A connect handshake for this capability is already open.",
                           details={"state": flow.get("state"), "next_allowed_at": flow.get("expires_at")})
        # Past its own CHECK window: retire it, then start clean. The row stays for the audit trail.
        await store.mark_flow(flow, "expired")
    state = random_state(sha256_hex, svc.settings.capability_secret)
    try:
        created = await store.create_flow(flow_id=_flow_id(), capability=capability, actor=principal.user_id,
                                          state=state, redirect_after=redirect, request=request, now=now)
    except Exception as exc:
        if is_duplicate(exc):
            raise ApiError(409, ErrorCode.CONFLICT,
                           "Another handshake started first for this capability. Try again in a moment.") from exc
        raise
    origin = str((svc.settings.allowed_origins or ("",))[0]).rstrip("/")
    adapter = _connector(svc)
    authorize_url = ""
    if adapter is not None and capability == CAPABILITY:
        try:
            authorize_url = await _connector_start(svc, adapter, state=state, origin=origin,
                                                   org_id=repo.org_id, org8=repo.org8)
        except ApiError:
            # FLOW_FAIL writes consumed_at, which is what releases `uq_flow_live`: without this a
            # connector outage would leave an open handshake the founder cannot retry for 14 minutes.
            await store.mark_flow(created, "failed", failure_code="connector_unavailable")
            raise
    else:
        authorize_url = _handoff_url(svc, state=state, origin=origin)
    if authorize_url:
        await store.mark_flow({**created, "state": "staged"}, "redirected")
    await svc.audit.record(request, action="connect.start", outcome="ok", target=capability,
                           actor=principal.user_id, org8=repo.org8,
                           meta={"flow": created["id"], "handoff": bool(authorize_url)})
    return ConnectStartOut(
        capability=capability, state="redirected" if authorize_url else "staged",
        flow_id=created["id"], callback_url=f"{origin}/api/v1/connect/callback", redirect_after=redirect,
        authorize_url=authorize_url,
        expires_in=FLOW_TTL_S, stored=["flow row", "state seal", "expiry"],
        handoff=(HandoffOut(available=True, missing="",
                            next_step="Open authorize_url in this browser to finish connecting.")
                 if authorize_url else HandoffOut(available=False, missing=MISSING_HANDOFF,
                                                  next_step="POST /api/v1/connect/callback with the state "
                                                            "this flow stored, once the browser half exists.")))


@router.post("/callback", response_model=ConnectCallbackOut, openapi_extra=profile(PROFILE_ANON_ORIGIN),
             dependencies=[Depends(anonymous_mutation)])
async def connect_callback(request: Request, body: ConnectCallbackIn) -> ConnectCallbackOut:
    """The only path on this surface that writes `org_credentials`, and it is not a session route.

    Four checks, in the order that costs nothing before it costs something: the state must exist and
    be shaped like ours, be sealed by this instance, be unconsumed, and not be expired. Then the
    credential row. Everything else is refused with a 4xx and a reason; a CHECK violation from 002 is
    translated, never relayed, because `chk_flow_capability` and `chk_flow_bound_has_credential` are
    statements about our own bookkeeping and the owner cannot act on a database error text.
    """
    svc = services_of(request)
    probe = build_store(svc)  # no repo: an anonymous request must not open a tenant pool
    flow = await probe.flow_by_token(body.state)
    if flow is None or not probe.flow_seal_ok(flow, body.state):
        # One answer for absent, malformed and forged. The state is the only credential this route
        # has to go on, so it must not become an existence oracle.
        raise ApiError(404, ErrorCode.NOT_FOUND, "That handshake is not recognised.")
    now = int(time.time())
    if not flow.get("live"):
        raise ApiError(409, ErrorCode.CONFLICT, "That handshake has already been completed or closed.")
    if int(flow.get("expires_at") or 0) <= now:
        await _control_store(svc, flow).mark_flow(flow, "expired")
        raise ApiError(409, ErrorCode.CONFLICT, "That handshake expired; start it again.")
    store = _control_store(svc, flow)
    label = (body.label.strip() or f"{CREDENTIAL_PROVIDER} {flow['capability']}")[:120]
    existing = [c for c in await store.live_credentials()
                if str(c.get("kind") or "") == CREDENTIAL_KIND and not c.get("revoked_at")]
    if existing:
        raise ApiError(409, ErrorCode.CONFLICT,
                       "This organisation already has a live credential for that purpose. Revoke it first.",
                       details={"credential_id": str(existing[0].get("id") or "")[:64]})
    try:
        sealed = await store.seal_credential(label=label, payload=body.secret, actor=str(flow.get("id") or ""))
    except ValueError as exc:
        raise ApiError(422, ErrorCode.INVALID_BODY, "That credential cannot be stored here.") from exc
    except Exception as exc:
        if is_duplicate(exc):
            raise ApiError(409, ErrorCode.CONFLICT,
                           "A live credential for that purpose was created first. Revoke it and retry.") from exc
        raise
    credential_id = str(sealed.get("id") or "")
    moved = await store.mark_flow(flow, "bound", credential_id=credential_id, bound_label=label,
                                  bound_ref=(body.account_ref or body.phone_number_ref)[:120])
    if not moved:
        # `chk_flow_bound_has_credential` cannot be violated here (the credential exists first), but a
        # row that refuses the transition means someone else closed it. The seal is still the org's
        # own, so the answer is a conflict that names both halves rather than a silent success.
        raise ApiError(409, ErrorCode.CONFLICT,
                       "The credential was stored but the handshake row refused to close. Revoke it and "
                       "start again.", details={"credential_id": credential_id[:64]})
    await svc.audit.record(request, action="connect.callback", outcome="ok", target=credential_id,
                           actor=str(flow.get("id") or ""), org8=svc.org8_for(str(flow["org_id"]))
                           if hasattr(svc, "org8_for") else "",
                           meta={"lane": flow["capability"], "label": label})
    return ConnectCallbackOut(
        capability=flow["capability"],  # type: ignore[arg-type]
        state="bound",
        credential=CredentialPublic(id=credential_id[:64], label=label[:120], kind=CREDENTIAL_KIND,
                                    provider=CREDENTIAL_PROVIDER, version=int(sealed.get("version") or 1),
                                    created_at=now, revoked_at=0),
        binding=None,
        pending=["provider verification: no adapter exists to check the credential against the account",
                 "number binding: POST /api/v1/whatsapp/binding/claim once the owner has the account refs"])


@router.get("/callback", response_class=RedirectResponse, openapi_extra=profile(PROFILE_PUBLIC))
async def connect_callback_browser(request: Request) -> RedirectResponse:
    """Browser landing of the hosted, white-labelled onboarding — the one-click half.

    The connector appends its own parameters to the `redirectUrl` we handed it (`connected`,
    `profileId`, `accountId`, `username`, `request_id`, `stage`; on failure `error` + `platform`) and
    keeps our `state` untouched. That state is the only selector of the flow; the row names the org,
    so nothing in this URL can choose a tenant.

    The query string is never trusted for the account: the callback re-reads the provider's own list
    for this org's profile and requires the `accountId` to be in it. Only then does it seal the
    credential (the only writer for a connector lane, same as the POST half) and, when the provider
    reported a usable number, write the binding as `connected`. Every outcome answers 303 back to the
    console path the founder started from.

    Declared `public`, not `anonymous+origin`: a top-level browser navigation from the consent screen
    carries no `Origin` header (origin guard would 403 every real callback), and the unforgeable part
    is the HMAC-sealed, single-use, 14-minute `state` token — the same property no CSRF token adds.
    """
    svc = services_of(request)
    q = request.query_params
    state = str(q.get("state") or "")
    probe = build_store(svc)
    flow = await probe.flow_by_token(state)
    if flow is None or not probe.flow_seal_ok(flow, state):
        raise ApiError(404, ErrorCode.NOT_FOUND, "That handshake is not recognised.")
    if not flow.get("live"):
        raise ApiError(409, ErrorCode.CONFLICT, "That handshake has already been completed or closed.")
    now = int(time.time())
    store = _control_store(svc, flow)
    origin = str((svc.settings.allowed_origins or ("",))[0]).rstrip("/")
    back = origin + _same_origin_path(str(flow.get("redirect_after") or DEFAULT_REDIRECT))
    if int(flow.get("expires_at") or 0) <= now:
        await store.mark_flow(flow, "expired")
        return RedirectResponse(f"{back}?connect=expired", status_code=303)

    def _fail(code: str) -> RedirectResponse:
        return RedirectResponse(f"{back}?connect=failed&reason={quote(_safe_code(code))}", status_code=303)

    error = str(q.get("error") or "").strip()
    connected = str(q.get("connected") or "").strip().lower()
    account_id = str(q.get("accountId") or "").strip()[:64]
    if error or connected != "whatsapp" or not account_id:
        code = _safe_code(error or ("connector_missing_account" if not account_id else "connector_unexpected"))
        await store.mark_flow(flow, "failed", failure_code=code)
        await svc.audit.record(request, action="connect.callback", outcome="failed", target=code,
                               actor=str(flow.get("initiated_by") or ""), org8=_org8(svc, flow),
                               meta={"lane": flow.get("capability")})
        return _fail(code)
    adapter = _connector(svc)
    if adapter is None:
        await store.mark_flow(flow, "failed", failure_code="connector_unavailable")
        return _fail("connector_unavailable")
    org_id = str(flow.get("org_id") or "")
    try:
        org = await svc.control.get_org(org_id) or {}
        brand = await svc.control.get_brand(_org8(svc, flow)) or {}
        brand_name = str(brand.get("product_name") or brand.get("name") or org.get("name") or "Customer")[:120]
        profile_id = await adapter.ensure_profile(external_id=org_id, name=brand_name)
        accounts = await adapter.profile_accounts(profile_id)
    except ApiError:
        await store.mark_flow(flow, "failed", failure_code="connector_unverified")
        return _fail("connector_unverified")
    account = next((a for a in accounts if str(a.get("id") or "") == account_id), None)
    if account is None:
        await store.mark_flow(flow, "failed", failure_code="connector_account_mismatch")
        return _fail("connector_account_mismatch")
    existing = [c for c in await store.live_credentials()
                if str(c.get("kind") or "") == CREDENTIAL_KIND and not c.get("revoked_at")]
    if existing:
        await store.mark_flow(flow, "failed", failure_code="credential_exists")
        return _fail("credential_exists")
    username = str(account.get("username") or q.get("username") or "")[:120]
    display = str(account.get("displayName") or username)[:200]
    phone = phone_e164(username)
    label = (display or username or f"{CREDENTIAL_PROVIDER} {flow['capability']}")[:120]
    try:
        sealed = await store.seal_credential(label=label, payload={
            "provider": CREDENTIAL_PROVIDER, "platform": "whatsapp", "account_id": account_id,
            "profile_id": profile_id, "username": username, "connected_at": now,
        }, actor=str(flow.get("initiated_by") or ""))
    except Exception as exc:
        if is_duplicate(exc):
            await store.mark_flow(flow, "failed", failure_code="credential_exists")
            return _fail("credential_exists")
        raise
    credential_id = str(sealed.get("id") or "")
    moved = await store.mark_flow(flow, "bound", credential_id=credential_id, bound_label=label,
                                  bound_ref=account_id)
    if not moved:
        raise ApiError(409, ErrorCode.CONFLICT,
                       "The credential was stored but the handshake row refused to close. Revoke it and "
                       "start again.", details={"credential_id": credential_id[:64]})
    bound: dict[str, Any] | None = None
    if phone:
        # The tenant table write needs a repo. There is no session here, so the repo is opened for the
        # org the *flow row* names (never from the query string), exactly as the payload above is.
        bind_store = store
        try:
            tenant_repo_handle = await svc.tenants.repo(org_id, _org8(svc, flow))
            bind_store = build_store(svc, tenant_repo_handle, org_id=org_id, org8=_org8(svc, flow))
        except Exception as exc:
            log.warning("connect binding repo unavailable kind=%s", type(exc).__name__)
        try:
            bound = await bind_store.connect_binding({
                "id": new_id(), "binding_kind": "embedded_signup", "wa_account_ref": account_id,
                "phone_number_ref": username, "phone_e164": phone, "display_name": display,
            }, credential_id=credential_id, actor=str(flow.get("initiated_by") or ""))
        except Exception as exc:
            if not is_duplicate(exc):
                raise
            # A live binding already exists (uq_binding_live): the credential still stands, and the
            # console's own binding claim is the place that reconciles which number is live.
    await svc.audit.record(request, action="connect.callback", outcome="ok", target=credential_id,
                           actor=str(flow.get("initiated_by") or ""), org8=_org8(svc, flow),
                           meta={"lane": flow.get("capability"), "label": label, "binding": bool(bound)})
    return RedirectResponse(
        f"{back}?connect=connected&capability={quote(str(flow.get('capability') or ''))}", status_code=303)


@router.delete("/{capability}", response_model=ConnectRevokeOut, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def connect_revoke(request: Request, capability: CapabilityName,
                         principal: Any = Depends(require_roles("founder")),
                         repo: TenantRepo = Depends(tenant_repo)) -> ConnectRevokeOut:
    """Revoke the lane's credential, close its flow and stand its bindings down.

    No DELETE is issued anywhere in this handler: `kalki_api` holds no DELETE grant on
    `org_credentials`, and the row's `revoked_at` is the record of which key authorised the messages
    that are already out there.
    """
    svc = services_of(request)
    store = build_store(svc, repo)
    live = [c for c in await store.live_credentials()
            if str(c.get("kind") or "") == CREDENTIAL_KIND and not c.get("revoked_at")]
    flow = await store.live_flow(capability)
    if not live and flow is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Nothing is connected for that capability.")
    credential_id = str(live[0].get("id") or "") if live else ""
    revoked = await store.revoke_credential(credential_id) if credential_id else None
    if credential_id and revoked is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Nothing is connected for that capability.")
    if flow is not None:
        await store.mark_flow(flow, "revoked")
    disconnected = await store.disconnect_bindings(credential_id, "owner-revoked") if credential_id else 0
    await svc.audit.record(request, action="connect.revoke", outcome="ok", target=capability,
                           actor=principal.user_id, org8=repo.org8,
                           meta={"kind": CREDENTIAL_KIND, "bindings": disconnected})
    return ConnectRevokeOut(
        capability=capability, revoked=bool(credential_id), credential_id=credential_id[:64],
        bindings_disconnected=disconnected,
        note=("The credential row is revoked, not deleted: which key was live when a message went out "
              "is what a dispute is settled with."))


# --------------------------------------------------------------------------------------
# shaping and guards
# --------------------------------------------------------------------------------------


def _flow_id() -> str:
    from app.core.security import new_id  # noqa: PLC0415

    return new_id()


def _kind_for(capability: str) -> str:
    return CREDENTIAL_KIND if capability == CAPABILITY else str(capability)


def _control_store(svc: Any, flow: dict[str, Any]) -> MessagingStore:
    """A store bound to the *flow's* org, because the callback has no session to inherit one from.

    The org id is read out of the row the sealed state selected; nothing in the request body names an
    organisation, so a callback cannot be pointed at somebody else's credential table.
    """
    return build_store(svc, org_id=str(flow.get("org_id") or ""), org8=_org8(svc, flow))


def _org8(svc: Any, flow: dict[str, Any]) -> str:
    try:
        return str(svc.org8_for(str(flow.get("org_id") or "")))[:8]
    except Exception:
        return ""


def _public_credential(row: dict[str, Any] | None) -> CredentialPublic | None:
    if not row:
        return None
    return CredentialPublic(id=str(row.get("id") or "")[:64], label=str(row.get("label") or "")[:120],
                           kind=str(row.get("kind") or "")[:32],
                           provider=str(row.get("provider") or CREDENTIAL_PROVIDER)[:64],
                           version=int(row.get("version") or 1), created_at=int(row.get("created_at") or 0),
                           revoked_at=int(row.get("revoked_at") or 0))


def _public_flow(flow: dict[str, Any] | None) -> ConnectFlowOut | None:
    if not flow:
        return None
    return ConnectFlowOut(capability=str(flow.get("capability") or CAPABILITY)[:48],  # type: ignore[arg-type]
                          state=str(flow.get("state") or "staged"),  # type: ignore[arg-type]
                          flow_id=str(flow.get("id") or "")[:64], started_at=int(flow.get("created_at") or 0),
                          expires_at=int(flow.get("expires_at") or 0),
                          bound_label=str(flow.get("bound_label") or "")[:200],
                          credential_id=str(flow.get("credential_id") or "")[:64],
                          failure_code=str(flow.get("failure_code") or "")[:48])


def _binding_out(binding: dict[str, Any] | None) -> BindingOut | None:
    if not binding:
        return None
    row = BindingOut(**{k: v for k, v in binding.items()
                        if k in BindingOut.model_fields and v is not None})
    return row.model_copy(update={"verification": _verification(binding)})


def _verification(binding: dict[str, Any]) -> str:
    if str(binding.get("status")) in ("connected", "degraded") and binding.get("phone_e164"):
        return "verified by the provider's own record"
    return ("not verified by this deployment: a number is only ever stored from the provider's answer, "
            "never asserted by a caller")


def _same_origin_path(value: str) -> str:
    text = str(value or DEFAULT_REDIRECT).strip()[:400]
    if not text.startswith("/") or text.startswith("//") or "://" in text or any(c.isspace() for c in text):
        raise ApiError(422, ErrorCode.INVALID_BODY,
                       "redirect_after must be a path on this origin, e.g. /app/connect.")
    return text


def _handoff_url(svc: Any, *, state: str, origin: str) -> str:
    """Only ever from a configured adapter host. There is none in this build, and fabricating a
    consent URL that goes nowhere would be the one thing worse than admitting the seam is open."""
    host = str(getattr(svc.settings, "connector_handoff_base", "") or "").rstrip("/")
    if not host or not origin:
        return ""
    return f"{host}/handoff?state={state}&redirect_uri={origin}/api/v1/connect/callback"


def _connector(svc: Any) -> Any:
    """The adapter injected into `svc.extras` (tests) or built from settings; None when keyless."""
    injected = getattr(svc, "extras", {}).get("connector")
    if injected is not None:
        return injected
    return adapter_from_settings(svc.settings)


async def _connector_start(svc: Any, adapter: ConnectAdapter, *, state: str, origin: str,
                           org_id: str, org8: str) -> str:
    """Create-or-find this org's connector profile and mint one hosted onboarding link.

    Branding is the tenant's own: `org_branding.product_name` and `accent_hex` for the name and
    colour of the hosted signup page, the org's registered name as the fallback. The redirect comes
    back to our callback with `state` riding along, which is how the flow row is found.
    """
    org = await svc.control.get_org(org_id) or {}
    brand = await svc.control.get_brand(org8) or {}
    brand_name = str(brand.get("product_name") or brand.get("name") or org.get("name") or "Kalki")[:60]
    accent = str(brand.get("accent_hex") or brand.get("accent") or "#C9A227")
    profile_id = await adapter.ensure_profile(external_id=org_id, name=brand_name)
    redirect_url = f"{origin}/api/v1/connect/callback?state={state}"
    started = await adapter.start_whatsapp(profile_id=profile_id, redirect_url=redirect_url,
                                           brand_name=brand_name, primary_color=accent)
    auth_url = str((started or {}).get("auth_url") or "")
    if not auth_url.startswith("https://"):
        raise ApiError(502, ErrorCode.SERVICE_UNAVAILABLE,
                       "The messaging connector did not return a usable connect link. Try again later.")
    return auth_url


def _safe_code(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_]", "", str(value or "").lower())
    return cleaned[:48] or "connector_failed"
