"""Organisation administration — the super-admin's queue and the owner's own standing numbers.

Two routers in one module because CONTRACT §5 splits the surface by *who* is allowed to see it:
`/orgs/*` is control-plane (platform_admin, cross-org, never reachable from inside an impersonation)
and `/org/*` is tenant-plane (the founder of exactly one org, addressed through their session). The
split is not cosmetic: the same handler under both guards would let a founder's cookie enumerate the
fleet, and a platform admin's control session has no tenant handle to read `organization_settings`
with in the first place.

Three properties this file holds and the tests prove:

* **Approval is one statement.** `chk_orgs_approval` requires `approved_at`/`approved_by` whenever
  `status <> 'pending'`, so a two-step "set status, then stamp the evidence" opens a window in which
  the database would reject its own row. `set_org_status("active", actor=...)` writes all three
  columns in one UPDATE, and it refuses to run without an actor.
* **Nothing secret-shaped leaves.** `/org/credentials` is the manual-seal lane for a key the owner
  pastes: the plaintext goes into the envelope and nowhere else. Responses carry id/label/kind/
  version, the audit row carries the same, and `vault.preview`'s two visible characters are the most
  any list UI is ever shown.
* **Caps belong to the DDL, not to this file.** `put_settings` clamps every bound (100 cold email is
  FINAL, spacing >= 1800 s, hourly <= daily) and raises `ValueError` for a value it will not store.
  Re-implementing those numbers here would create a second authority that can disagree with the first.

`automation_enabled` is deliberately **not** writable from here. It is plan-gated by a trigger
(`plans.automation_allowed`), so exposing it as a checkbox would offer the client a control that the
database refuses, and the refusal would arrive as a 500-shaped surprise rather than as a stated
policy. `SettingsOut` reports it; changing it means changing the plan.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response

from app.core.errors import ApiError, ErrorCode
from app.core.security import hash_token, new_id, random_token
from app.deps import (PROFILE_ADMIN, PROFILE_SESSION_CSRF, PROFILE_SESSION_READ, identity, profile,
                     require_control_role, require_roles, request_ip)
from app.schemas.org import (ApproveRequest, BrandOut, BrandPut, CredentialOut, CredentialPost,
                             ImpersonateOut, ImpersonateRequest, InviteOut, InvitePage, InvitePost,
                             InviteRowOut, MemberOut, OrgOut, OrgRequestOut, PlanOut, PlansPage, SettingsOut, SettingsPut,
                             SuspendRequest)

orgs_router = APIRouter(prefix="/orgs", tags=["platform"])
org_router = APIRouter(prefix="/org", tags=["org"])
plans_router = APIRouter(tags=["platform"])

#: `chk_org_requests_status` (001-control.sql:329) — the queue filter cannot name a state the row
#: cannot hold, or a typo in a query string reads as "the queue is empty".
_REQUEST_STATES = frozenset({"pending", "approved", "rejected", "abandoned"})


# --------------------------------------------------------------------------------------
# control plane
# --------------------------------------------------------------------------------------


@orgs_router.get("", response_model=list[OrgOut], openapi_extra=profile(PROFILE_ADMIN))
async def list_orgs(request: Request, principal: Any = Depends(require_control_role())) -> list[OrgOut]:
    """The whole fleet. `members` counts *active* memberships, so a revoked seat is not sold twice."""
    rows = await request.app.state.svc.control.list_orgs()
    return [_org(r) for r in rows]


@plans_router.get("/plans", response_model=PlansPage, openapi_extra=profile(PROFILE_ADMIN))
async def list_plans(request: Request, principal: Any = Depends(require_control_role())) -> PlansPage:
    """The plan catalogue the admin console offers when approving an organisation."""
    rows = await request.app.state.svc.control.list_plans()
    return PlansPage(items=[_plan(r) for r in rows], total=len(rows))


@orgs_router.get("/requests", response_model=list[OrgRequestOut], openapi_extra=profile(PROFILE_ADMIN))
async def list_requests(request: Request, status: str = "pending",
                        principal: Any = Depends(require_control_role())) -> list[OrgRequestOut]:
    """The self-serve sign-up queue.

    `POST /auth/request-access` has always written `org_requests`, and nothing in the build used to read
    it: the owner's half of "request, then super-admin approves" was missing, which is why a signed-up
    client sees a spinner and no account.

    Deciding lives on `POST /orgs/{org_id}/approve` rather than a route keyed by the request id, because
    `org_requests` has no `org_id` column: the queue row is recovered from the founder's email through
    their membership (`pending_request_for_org`), which is the same pair the request was hashed from. The
    consequence worth knowing is that the queue can only name a tenant that already has a row and a
    founder, which is exactly what a self-serve request now creates.
    """
    if status not in _REQUEST_STATES:
        raise ApiError(422, ErrorCode.INVALID_BODY, "status must be pending, approved, rejected or abandoned.")
    rows = await request.app.state.svc.control.list_org_requests(status)
    return [OrgRequestOut(id=str(r.get("id", ""))[:64], email=str(r.get("email", ""))[:160],
                          org_name=str(r.get("org_name") or r.get("company") or "")[:160],
                          status=str(r.get("status", "pending")), domain=str(r.get("domain", ""))[:253],
                          created_at=int(r.get("created_at") or 0)) for r in rows]


@orgs_router.post("/{org_id}/approve", response_model=OrgOut, openapi_extra=profile(PROFILE_ADMIN))
async def approve_org(org_id: str, body: ApproveRequest, request: Request,
                      principal: Any = Depends(require_control_role())) -> OrgOut:
    """Activate an org and pick the plan that caps it, convergently.

    Approving an already-active org is a no-op that answers 200 rather than an error: the queue is
    clicked by a human who may have double-tapped, and a red failure on the second tap teaches the
    operator not to trust the green one.
    """
    svc = request.app.state.svc
    org = await svc.control.get_org(org_id)
    if org is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Organisation not found.")
    plan = await svc.control.plan_for_code(body.plan_id)
    if plan is None:
        raise ApiError(422, ErrorCode.INVALID_BODY, f"No plan named {body.plan_id!r}.")
    org8 = str(org.get("org8") or "")
    if org.get("status") != "active":
        async with svc.control.tx():
            # The settings row is what makes the org serviceable at all (`plan_id NOT NULL`, the caps,
            # the send window), so it is written before the status flips: an active org with no
            # settings row answers every tenant read as if it were misconfigured.
            await svc.control.put_settings(org8, {"plan_id": str(plan["id"]), "updated_by": principal.user_id})
            await svc.control.set_org_status(str(org["id"]), "active", actor=principal.user_id)
            # Close the queue row in the same transaction. Approving a tenant and leaving its request
            # `pending` makes the next operator click approve twice on a live customer, and the row is the
            # only record of who was told yes and when.
            queue = await svc.control.pending_request_for_org(str(org["id"]), str(org.get("name") or ""))
            if queue:
                await svc.control.set_org_request_status(str(queue["id"]), "approved",
                                                         reviewer=principal.user_id, reason="Approved.")
        await svc.audit.record(request, action="orgs.approve", target=str(org["id"]),
                               actor=principal.user_id, org8=org8, meta={"plan": body.plan_id})
    fresh = await svc.control.get_org(org_id) or org
    return _org(fresh)


@orgs_router.post("/{org_id}/suspend", response_model=OrgOut, openapi_extra=profile(PROFILE_ADMIN))
async def suspend_org(org_id: str, body: SuspendRequest, request: Request,
                      principal: Any = Depends(require_control_role())) -> OrgOut:
    """Status plus session kill. A suspended org whose users keep working is not suspended."""
    svc = request.app.state.svc
    org = await svc.control.get_org(org_id)
    if org is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Organisation not found.")
    org8 = str(org.get("org8") or "")
    if org.get("status") != "suspended":
        async with svc.control.tx():
            await svc.control.set_org_status(str(org["id"]), "suspended")
            # org_id, not org8, because the schema names nothing in this statement.
            await svc.control.revoke_org_sessions(org8, "org-suspended")
        await svc.audit.record(request, action="orgs.suspend", target=str(org["id"]),
                              actor=principal.user_id, org8=org8, meta={"reason": body.reason[:200]})
    return _org(await svc.control.get_org(org_id) or org)


@orgs_router.post("/{org_id}/impersonate", response_model=ImpersonateOut,
                  openapi_extra=profile(PROFILE_ADMIN))
async def impersonate_org(org_id: str, body: ImpersonateRequest, request: Request, response: Response,
                          principal: Any = Depends(require_control_role())) -> ImpersonateOut:
    """A bounded child session, minted only from a control session that is not itself a child.

    `require_control_role` already refuses an impersonated caller, so the envelope cannot nest. The
    child carries the *granted* tenant role, never `platform_admin`: seeing a client's screen means
    being held to what that client's operators can do, including the origin+CSRF rule on every write.
    """
    svc = request.app.state.svc
    org = await svc.control.get_org(org_id)
    if org is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Organisation not found.")
    if org.get("status") != "active":
        raise ApiError(409, ErrorCode.ORG_PENDING if org.get("status") == "pending" else ErrorCode.ORG_SUSPENDED,
                       "Only an active organisation can be entered.")
    org8 = str(org.get("org8") or "")
    ttl = int(svc.settings.impersonation_ttl_s)
    minted = await svc.sessions.mint(user=principal.user, org8=org8, role=body.role,
                                     ip=request_ip(request), user_agent=request.headers.get("user-agent", "")[:200],
                                     kind="impersonation", parent_jti=principal.jti, access_ttl=ttl)
    response.headers["Cache-Control"] = "no-store"
    for header in svc.sessions.cookie_headers(minted, max_age_access=ttl):
        response.headers.append("set-cookie", header)
    await svc.audit.record(request, action="orgs.impersonate", target=str(org["id"]),
                           actor=principal.user_id, org8=org8,
                           meta={"role": body.role, "reason": body.reason[:200], "child_jti": minted["at_jti"]})
    return ImpersonateOut(impersonating=org8, role=body.role, expires_in=ttl, parent_jti=principal.jti)


@orgs_router.post("/{org_id}/abandon-impersonation", response_model=dict,
                   openapi_extra=profile(PROFILE_SESSION_CSRF))
async def abandon_impersonation(org_id: str, request: Request, response: Response,
                                principal: Any = Depends(identity)) -> dict[str, bool]:
    """End the child session the caller is standing in.

    Guarded by `identity` rather than `require_control_role` on purpose: the control-role dependency
    rejects impersonated sessions, and this is the one control-adjacent act an impersonated session
    *must* be able to take, or the only way out is to wait for the TTL. `org_id` is checked against
    the session's own org so the route cannot be used to end someone else's child session.
    """
    svc = request.app.state.svc
    if not principal.is_impersonation:
        raise ApiError(409, ErrorCode.CONFLICT, "This session is not an impersonation.")
    org = await svc.control.get_org(org_id)
    org8 = str((org or {}).get("org8") or "")
    if not org8 or org8 != principal.org8:
        raise ApiError(404, ErrorCode.NOT_FOUND, "That organisation is not the one being impersonated.")
    await svc.sessions.revoke(principal.jti, "impersonation-abandoned")
    parent = str(principal.parent_jti or "")
    if parent:
        await svc.sessions.revoke(parent, "impersonation-parent-closed")
    response.headers["Cache-Control"] = "no-store"
    for header in svc.sessions.clear_headers():
        response.headers.append("set-cookie", header)
    await svc.audit.record(request, action="orgs.abandon_impersonation", target=org_id,
                           actor=principal.user_id, org8=org8)
    return {"ok": True}


# --------------------------------------------------------------------------------------
# tenant plane
# --------------------------------------------------------------------------------------


@org_router.get("/settings", response_model=SettingsOut, openapi_extra=profile(PROFILE_SESSION_READ))
async def get_settings(request: Request, principal: Any = Depends(identity)) -> SettingsOut:
    """The owner's standing numbers, which is also where the console learns why it is quiet:
    `automation_enabled = 0` means the scheduler is refusing to collect, by design, until someone
    with a plan that allows it turns the switch on."""
    return _settings(await _read_settings(request, principal))


@org_router.put("/settings", response_model=SettingsOut, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def put_settings(request: Request, body: SettingsPut,
                       principal: Any = Depends(require_roles("founder"))) -> SettingsOut:
    svc = request.app.state.svc
    current = await _read_settings(request, principal)
    if body.lanes and body.lanes != list(current.get("lanes") or []):
        # `lanes` is derived from `plans.feature_flags`; there is no lanes column. Accepting an echo
        # keeps the console's round-trip working and refusing a real change keeps it honest.
        raise ApiError(422, ErrorCode.INVALID_BODY,
                       "Lanes follow the organisation's plan. Ask for a plan change instead.")
    try:
        row = await svc.control.put_settings(str(principal.org8), {
            "caps": {"cold_email": body.cold_email_per_day, "whatsapp": body.whatsapp_per_day,
                     "whatsapp_hourly": body.whatsapp_per_hour, "min_spacing": body.whatsapp_min_gap_s},
            "timezone": body.timezone,
            "send_window_ist": current.get("send_window_ist"),
            "updated_by": principal.user_id,
        })
    except ValueError as exc:
        raise ApiError(422, ErrorCode.INVALID_BODY, str(exc)) from exc
    await svc.audit.record(request, action="org.settings.put", target=str(principal.org8),
                           actor=principal.user_id, org8=str(principal.org8),
                           meta={"caps": row.get("caps"), "timezone": row.get("timezone")})
    return _settings(row)


@org_router.get("/brand", response_model=BrandOut, openapi_extra=profile(PROFILE_SESSION_READ))
async def get_brand(request: Request, principal: Any = Depends(identity)) -> BrandOut:
    return _brand(await _read_brand(request, principal))


@org_router.put("/brand", response_model=BrandOut, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def put_brand(request: Request, body: BrandPut,
                    principal: Any = Depends(require_roles("founder"))) -> BrandOut:
    svc = request.app.state.svc
    values = {"name": body.name, "accent": body.accent, "wordmark": body.wordmark,
              "logo_data_url": body.logo_data_url}
    try:
        row = await svc.control.put_brand(str(principal.org8), {**values, "updated_by": principal.user_id})
    except ValueError as exc:
        raise ApiError(422, ErrorCode.INVALID_BODY, str(exc)) from exc
    # The logo is a data URL, so its length is the only thing worth auditing; never its content.
    await svc.audit.record(request, action="org.brand.put", target=str(principal.org8),
                           actor=principal.user_id, org8=str(principal.org8),
                           meta={"name": body.name, "logo_bytes": len(body.logo_data_url)})
    return _brand(row if row and row.get("org8") else {**values, "org8": str(principal.org8)})


@org_router.get("/credentials", response_model=list[CredentialOut],
                openapi_extra=profile(PROFILE_SESSION_READ))
async def list_credentials(request: Request, principal: Any = Depends(identity)) -> list[CredentialOut]:
    """Live seals only. Revoked rows stay in the table — which key was live when a send went out is
    what a dispute is settled with — but a list that shows dead keys invites a client to believe one."""
    rows = await request.app.state.svc.control.list_credentials(str(principal.org8))
    return [_credential(r) for r in rows if not r.get("revoked_at")]


@org_router.post("/credentials", response_model=CredentialOut, status_code=201,
                 openapi_extra=profile(PROFILE_SESSION_CSRF))
async def add_credential(request: Request, body: CredentialPost,
                         principal: Any = Depends(require_roles("founder"))) -> CredentialOut:
    """Manual seal for a secret the owner pastes, bypassing the connect handshake.

    The connect callback stays the normal writer of `org_credentials`; this is the lane for the
    account that has no handshake (a client's own SMTP key, a CRM token handed over offline).
    """
    svc = request.app.state.svc
    org8 = str(principal.org8)
    credential_id = new_id()
    label = body.label.strip()[:120]
    try:
        sealed = svc.vault.seal_credential(org8=org8, credential_id=credential_id, kind=body.kind,
                                           label=label, secret=body.secret)
    except ValueError as exc:
        raise ApiError(422, ErrorCode.INVALID_BODY, "That secret is not storable here.") from exc
    try:
        row = await svc.control.add_credential({"id": credential_id, "org8": org8, "org_id": principal.org_id,
                                                "kind": body.kind, "label": label, "version": 1,
                                                "sealed": sealed, "created_by": principal.user_id})
    except Exception as exc:
        # `uq_credentials_live` collides when a live seal for this lane already exists, and a driver
        # message can carry the org id, so the client gets the policy and not the SQL.
        if _is_duplicate(exc):
            raise ApiError(409, ErrorCode.CONFLICT,
                           "This already has a live credential for that purpose. Replace it instead.") from exc
        raise
    await svc.audit.record(request, action="org.credential.add", target=credential_id,
                           actor=principal.user_id, org8=org8, meta={"kind": body.kind, "label": label})
    return _credential({**row, "org8": org8, "created_at": int(time.time())})


@org_router.delete("/credentials/{credential_id}", response_model=dict,
                   openapi_extra=profile(PROFILE_SESSION_CSRF))
async def revoke_credential(credential_id: str, request: Request,
                            principal: Any = Depends(require_roles("founder"))) -> dict[str, bool]:
    svc = request.app.state.svc
    if not await svc.control.delete_credential(str(principal.org8), credential_id):
        # Absent, revoked, or another org's: one answer, and it does not say which.
        raise ApiError(404, ErrorCode.NOT_FOUND, "Credential not found.")
    await svc.audit.record(request, action="org.credential.revoke", target=credential_id,
                           actor=principal.user_id, org8=str(principal.org8))
    return {"ok": True}


@org_router.get("/members", response_model=list[MemberOut], openapi_extra=profile(PROFILE_SESSION_READ))
async def list_members(request: Request, principal: Any = Depends(require_roles("founder", "operator"))) -> list[MemberOut]:
    rows = await request.app.state.svc.control.list_members(str(principal.org_id))
    return [MemberOut(user_id=str(r.get("user_id", ""))[:36], email=str(r.get("email", ""))[:160],
                      display_name=str(r.get("display_name", ""))[:120], role=str(r.get("role", ""))[:16],
                      status=str(r.get("status", ""))[:12], mfa=bool(r.get("mfa"))) for r in rows]


@org_router.post("/invites", response_model=InviteOut, status_code=201,
                 openapi_extra=profile(PROFILE_SESSION_CSRF))
async def create_invite(request: Request, body: InvitePost,
                        principal: Any = Depends(require_roles("founder"))) -> InviteOut:
    """An invitation is a membership grant with an unbounded delivery path, so the bearer token is
    hashed like every other credential, expires in the caller's window, and never appears here: it
    travels by mail, and this response only says where to accept it."""
    svc = request.app.state.svc
    token = random_token(32)
    expires_at = int(time.time()) + max(1, body.days) * 86_400
    try:
        row = await svc.control.create_invite({"id": new_id(), "token_hash": hash_token(token),
                                               "org_id": str(principal.org_id), "email": body.email,
                                               "role": body.role, "invited_by": principal.user_id,
                                               "expires_at": expires_at})
    except ValueError as exc:
        raise ApiError(422, ErrorCode.INVALID_BODY, str(exc)) from exc
    await svc.audit.record(request, action="org.invite", target=str((row or {}).get("id", "")),
                           actor=principal.user_id, org8=str(principal.org8),
                           meta={"email_domain": body.email.split("@")[-1][:60], "role": body.role})
    return InviteOut(invite_id=str((row or {}).get("id", ""))[:64], email=body.email, role=body.role,
                     expires_at=expires_at, accept_url_path="/verify")


@org_router.get("/invites", response_model=InvitePage, openapi_extra=profile(PROFILE_SESSION_READ))
async def list_invites(request: Request, principal: Any = Depends(require_roles("founder", "operator")),
                       limit: int = Query(default=50, ge=1, le=200),
                       offset: int = Query(default=0, ge=0, le=100_000)) -> InvitePage:
    """This organisation's invitations, newest first.

    The status is derived from the row's own timestamps (accepted beats revoked beats expired), so
    the console cannot show "Pending" for a link that was already spent or pulled.
    """
    rows = await request.app.state.svc.control.list_invites(str(principal.org_id), limit, offset)
    now = int(time.time())
    items: list[InviteRowOut] = []
    for row in rows:
        expires_at = int(row.get("expires_at") or 0)
        status = ("accepted" if row.get("accepted_at") else
                  "revoked" if row.get("revoked_at") else
                  "expired" if expires_at <= now else "pending")
        items.append(InviteRowOut(invite_id=str(row.get("id", ""))[:64], email=str(row.get("email", ""))[:320],
                                  role=str(row.get("role", ""))[:16], status=status,
                                  created_at=int(row.get("created_at") or 0), expires_at=expires_at))
    return InvitePage(items=items)


# --------------------------------------------------------------------------------------
# shape helpers
# --------------------------------------------------------------------------------------


async def _read_settings(request: Request, principal: Any) -> dict[str, Any]:
    row = await request.app.state.svc.control.get_settings(_org8(principal))
    if row is None:
        raise ApiError(409, ErrorCode.CONFLICT,
                       "This organisation has no settings row yet. Provisioning has not finished.")
    return row


async def _read_brand(request: Request, principal: Any) -> dict[str, Any]:
    row = await request.app.state.svc.control.get_brand(_org8(principal))
    if row is None:
        raise ApiError(409, ErrorCode.CONFLICT,
                       "This organisation has no branding row yet. Provisioning has not finished.")
    return row


def _org8(principal: Any) -> str:
    org8 = str(principal.org8 or "")
    if not org8:
        raise ApiError(403, ErrorCode.NO_ACTIVE_ORG, "No tenant is active for this session.")
    return org8


def _plan(row: dict[str, Any]) -> PlanOut:
    return PlanOut(plan_id=str(row.get("code", ""))[:48], name=str(row.get("name", ""))[:120],
                   seats=int(row.get("seat_cap") or 0),
                   daily_cold_email_cap=int(row.get("cold_email_daily_cap") or 0),
                   daily_whatsapp_cap=int(row.get("whatsapp_daily_cap") or 0),
                   retention_days=int(row.get("retention_days") or 0))


def _org(row: dict[str, Any]) -> OrgOut:
    return OrgOut(id=str(row.get("id", "")), org8=str(row.get("org8", "")),
                  name=str(row.get("name", ""))[:160], status=str(row.get("status", "pending")),
                  plan_id=(str(row["plan_id"])[:36] if row.get("plan_id") else None),
                  members=int(row.get("members") or 0), created_at=int(row.get("created_at") or 0))


def _settings(row: dict[str, Any]) -> SettingsOut:
    return SettingsOut(org8=str(row.get("org8", "")), display_name=str(row.get("display_name") or row.get("name") or ""),
                       timezone=str(row.get("timezone") or "Asia/Kolkata"),
                       send_window_ist=str(row.get("send_window_ist") or ""),
                       caps={k: int(v or 0) for k, v in (row.get("caps") or {}).items()},
                       lanes=[str(v)[:32] for v in (row.get("lanes") or [])][:16],
                       updated_at=int(row.get("updated_at") or 0))


def _brand(row: dict[str, Any]) -> BrandOut:
    return BrandOut(org8=str(row.get("org8", "")), name=str(row.get("name") or row.get("display_name") or "")[:80],
                    logo_data_url=(str(row["logo_data_url"])[:200_000] if row.get("logo_data_url") else None),
                    accent=(str(row["accent"])[:7] if row.get("accent") else None),
                    wordmark=(str(row["wordmark"])[:40] if row.get("wordmark") else None))


def _credential(row: dict[str, Any]) -> CredentialOut:
    return CredentialOut(id=str(row.get("id", ""))[:64], label=str(row.get("label", ""))[:120],
                         kind=str(row.get("kind", ""))[:32], version=int(row.get("version") or 1),
                         created_at=int(row.get("created_at") or 0))


def _is_duplicate(exc: Exception) -> bool:
    """One live seal per (org, provider, kind) is `uq_credentials_live`; everything else re-raises."""
    return "1062" in str(exc) or type(exc).__name__ in ("IntegrityError", "ProgrammingError")
