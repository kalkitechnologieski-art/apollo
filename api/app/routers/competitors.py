"""Competitor watchlist.

Separate from leads on purpose: an entity promoted to competitor is excluded from campaign
selection, and the watchlist row is what the collector diffs against on the next poll.
"""

from __future__ import annotations

import re
import time
from typing import Any

from fastapi import APIRouter, Depends, Request

from app.core.errors import ApiError, ErrorCode
from app.core.security import new_id
from app.deps import PROFILE_SESSION_CSRF, PROFILE_SESSION_READ, identity, profile, require_roles, tenant_repo
from app.schemas.leads import CompetitorOut, CompetitorPost
from app.services.ports import TenantRepo

router = APIRouter(prefix="/competitors", tags=["competitors"])

_DOMAIN_RE = re.compile(r"^(?!-)[a-z0-9-]{1,63}(\.(?!-)[a-z0-9-]{1,63})+$")


@router.get("", response_model=list[CompetitorOut], openapi_extra=profile(PROFILE_SESSION_READ))
async def list_competitors(request: Request, principal: Any = Depends(identity),
                           repo: TenantRepo = Depends(tenant_repo)) -> list[CompetitorOut]:
    return [_row(r) for r in await repo.list_competitors()]


@router.post("", response_model=CompetitorOut, status_code=201, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def add_competitor(request: Request, body: CompetitorPost,
                         principal: Any = Depends(require_roles("founder", "operator")),
                         repo: TenantRepo = Depends(tenant_repo)) -> CompetitorOut:
    domain = (body.domain or "").strip().lower().removeprefix("www.")
    if domain and not _DOMAIN_RE.fullmatch(domain):
        raise ApiError(422, ErrorCode.INVALID_BODY, "Domain does not look like a hostname.")
    row = {"id": f"cw_{new_id()[:18]}", "name": body.name.strip()[:180], "domain": domain or None,
           "handle": (body.handle or "").strip()[:120] or None, "watch_reason": body.watch_reason or "",
           "created_at": int(time.time())}
    stored = await repo.add_competitor(row)
    await request.app.state.svc.audit.record(request, action="competitors.add", target=row["id"],
                                             actor=principal.user_id, org8=repo.org8,
                                             meta={"domain": domain or ""})
    return _row(stored or row)


@router.delete("/{watch_id}", response_model=dict, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def remove_competitor(request: Request, watch_id: str,
                            principal: Any = Depends(require_roles("founder", "operator")),
                            repo: TenantRepo = Depends(tenant_repo)) -> dict[str, bool]:
    if not await repo.remove_competitor(watch_id):
        # A foreign tenant's id and a nonsense id get the same answer, and neither says which.
        raise ApiError(404, ErrorCode.NOT_FOUND, "Watched competitor not found.")
    await request.app.state.svc.audit.record(request, action="competitors.remove", target=watch_id,
                                             actor=principal.user_id, org8=repo.org8)
    return {"ok": True}


def _row(row: dict[str, Any]) -> CompetitorOut:
    return CompetitorOut(id=str(row.get("id", ""))[:64], name=str(row.get("name", ""))[:180],
                         domain=(str(row["domain"])[:253] if row.get("domain") else None),
                         handle=(str(row["handle"])[:120] if row.get("handle") else None),
                         watch_reason=(str(row["watch_reason"])[:400] if row.get("watch_reason") else None),
                         created_at=int(row.get("created_at") or 0))
