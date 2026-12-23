"""`/inbox` — the thread list, the receipt feed, the conversation patch, and the staged reply.

Three properties hold across every route here:

* **The org is the session's.** Rows are read and written through a `TenantRepo` minted from the
  principal; a conversation id from another tenant is simply absent and answers 404, never a 403
  that confirms it exists.
* **The patch is an allowlist, not a filter.** `ConversationPatchIn` inherits `extra="forbid"`,
  so `unread_count`, `entity_id` or `org_id` in a body is a 422 before any statement runs; the
  handler only ever names `status`, `assigned_to` and the read receipt.
* **A reply is staged, not sent.** `POST /{id}/messages` builds the same canonical grant body the
  worker will re-check, stages a tap (or redeems an approved one), and writes a durable outbox
  event. No provider is called from this process.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, Path, Query, Request

from app.core.errors import ApiError, ErrorCode
from app.core.db import utcnow
from app.deps import (API_PREFIX, PROFILE_SESSION_CSRF, PROFILE_SESSION_READ, enforce_idempotency, identity,
                      profile, require_roles, services_of, tenant_repo)
from app.schemas.messaging import (ConversationOut, ConversationPatchIn, ConversationReplyIn, ConversationStatus,
                                   EventOut, InboxOut, MessagePageOut, OutreachStagedOut, PolicyOut)
from app.services import taps as tap_flow
from app.services.messaging_store import (REPLY_OPERATION, REPLY_PATH_PREFIX, TAP_LANE, build_store,
                                          grant_digest, outreach_context, refusal_error, reply_grant_body,
                                          shape_model, target_of)

router = APIRouter(prefix="/inbox", tags=["inbox"])
log = logging.getLogger("kalki.inbox")

TAPS_URL = f"{API_PREFIX}/taps"
APPROVE_HINT = ("Approve the tap in the console (/api/v1/taps), then repeat this exact request with "
                "the X-Kalki-Capability header the approval returned.")


@router.get("", response_model=InboxOut, openapi_extra=profile(PROFILE_SESSION_READ))
async def list_inbox(request: Request, principal: Any = Depends(identity),
                     repo: TenantRepo = Depends(tenant_repo),
                     status: ConversationStatus | None = Query(default=None),
                     unread: bool | None = Query(default=None),
                     channel: Literal["whatsapp", "email", "call"] | None = Query(default=None),
                     cursor: str | None = Query(default=None, max_length=200),
                     limit: int = Query(default=50, ge=1, le=100)) -> InboxOut:
    """One cursor page, newest activity first. `unread=true` narrows to threads with a badge,
    `unread=false` to threads whose badge is clear; absent means no narrow at all."""
    store = build_store(services_of(request), repo)
    page = await store.conversation_page(status=status, channel=channel, unread=unread,
                                         cursor=cursor, limit=limit)
    counts = await store.conversation_counts(status=status, channel=channel, unread=unread)
    return InboxOut(items=[shape_model(ConversationOut, row) for row in page["items"]],
                    total=counts["total"], limit=limit, offset=0, unread_total=counts["unread"],
                    status_source="conversations", next_cursor=page["next_cursor"],
                    has_more=page["has_more"])


@router.get("/{conversation_id}/messages", response_model=MessagePageOut,
            openapi_extra=profile(PROFILE_SESSION_READ))
async def list_messages(request: Request,
                        conversation_id: str = Path(min_length=1, max_length=64,
                                                    pattern=r"^[A-Za-z0-9_-]{1,64}$"),
                        principal: Any = Depends(identity),
                        repo: TenantRepo = Depends(tenant_repo),
                        cursor: str | None = Query(default=None, max_length=200),
                        limit: int = Query(default=50, ge=1, le=200)) -> MessagePageOut:
    """The receipt/inbound feed, oldest first, resumable by cursor. 404 for a foreign thread."""
    store = build_store(services_of(request), repo)
    if await store.get_conversation(conversation_id) is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Conversation not found.")
    page = await store.event_page(conversation_id, cursor=cursor, limit=limit)
    return MessagePageOut(items=[shape_model(EventOut, row) for row in page["items"]], limit=limit,
                          next_cursor=page["next_cursor"], has_more=page["has_more"])


@router.post("/{conversation_id}/messages", response_model=OutreachStagedOut, status_code=202,
             openapi_extra=profile(PROFILE_SESSION_CSRF), dependencies=[Depends(enforce_idempotency)])
async def reply(request: Request,
                conversation_id: str = Path(min_length=1, max_length=64,
                                            pattern=r"^[A-Za-z0-9_-]{1,64}$"),
                body: ConversationReplyIn = ...,
                principal: Any = Depends(require_roles("founder", "operator")),
                repo: TenantRepo = Depends(tenant_repo)) -> OutreachStagedOut:
    """Stage a free-form reply. The service window, consent, caps and binding are all checked first."""
    svc = services_of(request)
    store = build_store(svc, repo)
    conversation = await store.get_conversation(conversation_id)
    if conversation is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Conversation not found.")
    context = await outreach_context(
        svc, store, entity_id=str(conversation.get("entity_id") or ""), template_name="",
        variables=[], template_required=False,
        window_expires_at=int(conversation.get("window_expires_at") or 0))
    policy = context["policy"]
    if not policy.get("allowed"):
        raise refusal_error(policy)

    grant_body = reply_grant_body(conversation_id=conversation_id,
                                  entity_id=str(conversation.get("entity_id") or ""), text=body.text)
    digest = grant_digest(grant_body)
    path = f"{REPLY_PATH_PREFIX}{conversation_id}/messages"
    capability = (request.headers.get(tap_flow.CAPABILITY_HEADER) or "").strip()
    now = int(time.time())

    if capability:
        if not _provider_configured(svc):
            raise ApiError(503, ErrorCode.PROVIDER_NOT_CONFIGURED,
                           "No outbound messaging lane is configured for this deployment, so the "
                           "approved tap cannot be executed. It was not consumed.",
                           details={"lane": TAP_LANE, "tap": "unchanged"})
        consumed = await tap_flow.redeem(request, svc, repo, capability=capability,
                                         action=REPLY_OPERATION, path=path, body=grant_body)
        tap_id = str(consumed.get("id") or "")
        await store.record_outbox("job_update", tap_id,
                                  {"tap_id": tap_id, "state": "consumed", "lane": TAP_LANE, "at": now})
        await svc.audit.record(request, action="inbox.reply.dispatch", target=tap_id,
                               actor=principal.user_id, org8=repo.org8,
                               meta={"conversation": conversation_id, "digest": digest[:16]})
        return OutreachStagedOut(
            tap_id=tap_id, state="dispatched", status_url=TAPS_URL, body_sha256=digest,
            action=REPLY_OPERATION, path=path, expires_at=int(consumed.get("expires_at") or 0),
            sends=False, next="The tap is consumed and the worker owns delivery.", policy=PolicyOut(**policy))

    existing = await store.find_by_digest(digest, REPLY_OPERATION)
    if existing is not None and str(existing.get("status")) in ("staged", "approved"):
        row, reused = existing, True
    else:
        tap_id = tap_flow.new_tap_id()
        row = await store.stage(
            tap_id=tap_id, operation=REPLY_OPERATION, path=path, digest=digest,
            entity_id=str(conversation.get("entity_id") or ""), campaign_id=None,
            recipient_preview=_recipient_preview(conversation, context["entity"]), now=now)
        await store.record_outbox("tap_request", tap_id,
                                  {"tap_id": tap_id, "action": REPLY_OPERATION, "lane": TAP_LANE, "at": now,
                                   "note": body.note[:400]})
        reused = False
    await svc.audit.record(request, action="inbox.reply.stage", outcome="pending",
                           target=str(row.get("id") or ""), actor=principal.user_id, org8=repo.org8,
                           meta={"conversation": conversation_id, "digest": digest[:16], "reused": reused,
                                 "note": body.note[:400]})
    return OutreachStagedOut(
        tap_id=str(row.get("id") or ""), state="staged", status_url=TAPS_URL, body_sha256=digest,
        action=REPLY_OPERATION, path=path, expires_at=int(row.get("expires_at") or 0), reused=reused,
        sends=False, next=APPROVE_HINT, policy=PolicyOut(**policy))


@router.patch("/{conversation_id}", response_model=ConversationOut,
              openapi_extra=profile(PROFILE_SESSION_CSRF))
async def patch_conversation(request: Request,
                             conversation_id: str = Path(min_length=1, max_length=64,
                                                         pattern=r"^[A-Za-z0-9_-]{1,64}$"),
                             body: ConversationPatchIn = ...,
                             principal: Any = Depends(require_roles("founder", "operator")),
                             repo: TenantRepo = Depends(tenant_repo)) -> ConversationOut:
    """Status, assignee and the read receipt — the whole allowlist, and nothing else.

    `read=false` is refused rather than ignored: unread is a fact about inbound messages, not a
    switch a rep flips, and the two triggers in 003 are its only honest authors.
    """
    svc = services_of(request)
    store = build_store(svc, repo)
    if await store.get_conversation(conversation_id) is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Conversation not found.")
    if body.read is False:
        raise ApiError(422, ErrorCode.INVALID_BODY,
                       "read can only be true; unread is maintained by inbound events.",
                       details={"fields": ["read"]})
    assigned: str | None = None
    if "assigned_to" in body.model_fields_set and body.assigned_to is not None:
        members = await svc.control.list_members(repo.org_id)
        if not any(str(member.get("user_id") or "") == body.assigned_to for member in members):
            raise ApiError(404, ErrorCode.NOT_FOUND, "No such member in this organisation.")
        assigned = body.assigned_to
    changed: list[str] = []
    if body.status is not None:
        closed_at = utcnow() if body.status == "closed" else None
        await store.patch_conversation(conversation_id, status=body.status, closed_at=closed_at)
        changed.append("status")
    if "assigned_to" in body.model_fields_set:
        await store.assign_conversation(conversation_id, assigned)
        changed.append("assigned_to")
    if body.read:
        await store.mark_conversation_read(conversation_id)
        changed.append("read")
    row = await store.get_conversation(conversation_id)
    if row is None:  # raced with a delete; the id is gone, not forbidden
        raise ApiError(404, ErrorCode.NOT_FOUND, "Conversation not found.")
    await svc.audit.record(request, action="inbox.patch", target=conversation_id,
                           actor=principal.user_id, org8=repo.org8, meta={"fields": changed})
    return shape_model(ConversationOut, row)


# --------------------------------------------------------------------------------------


def _provider_configured(svc: Any) -> bool:
    return bool(getattr(svc, "extras", {}).get("outreach_provider"))


def _recipient_preview(conversation: dict[str, Any], entity: dict[str, Any] | None) -> str:
    number = target_of(entity)
    name = str((entity or {}).get("name") or conversation.get("entity_id") or "")[:60]
    return f"{name} · +{'•' * 4}{number[-4:]}" if number else name


__all__ = ["router"]
