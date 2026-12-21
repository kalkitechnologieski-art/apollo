"""Saved segments, suppressions and views.

All three live in one tenant table (`lists_views_suppression`) because they are the same shape:
a named filter someone wants to reuse. Suppression is the load-one: a row in it must survive every
later selection, so `kind` is validated rather than trusted from the client.
"""

from __future__ import annotations

import json
import time
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from app.core.errors import ApiError, ErrorCode
from app.core.security import new_id
from app.deps import PROFILE_SESSION_CSRF, PROFILE_SESSION_READ, identity, profile, require_roles, tenant_repo
from app.schemas.leads import ListOut, ListPost, ViewOut, ViewPost
from app.services.ports import TenantRepo

lists_router = APIRouter(prefix="/lists", tags=["lists"])
views_router = APIRouter(prefix="/views", tags=["lists"])

_VIEW_COLUMNS = ("id", "name", "entity_role", "consumer_score", "enrichment_stage", "crm_stage", "phone", "email",
                 "company", "pin_code", "lat", "lng", "notes", "source_tier", "confidence")


@lists_router.get("", response_model=list[ListOut], openapi_extra=profile(PROFILE_SESSION_READ))
async def get_lists(request: Request, principal: Any = Depends(identity),
                    repo: TenantRepo = Depends(tenant_repo)) -> list[ListOut]:
    return [_lst(r) for r in await repo.list_lists()]


@lists_router.post("", response_model=ListOut, status_code=201, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def post_list(request: Request, body: ListPost,
                    principal: Any = Depends(require_roles("founder", "operator")),
                    repo: TenantRepo = Depends(tenant_repo)) -> ListOut:
    row = {"id": f"lst_{new_id()[:18]}", "name": body.name.strip()[:120], "kind": body.kind,
           "created_at": int(time.time())}
    stored = await repo.create_list(row)
    await request.app.state.svc.audit.record(request, action="lists.create", target=row["id"],
                                             actor=principal.user_id, org8=repo.org8, meta={"kind": body.kind})
    return _lst(stored or row)


@views_router.get("", response_model=list[ViewOut], openapi_extra=profile(PROFILE_SESSION_READ))
async def get_views(request: Request, principal: Any = Depends(identity), repo: TenantRepo = Depends(tenant_repo),
                    kind: str | None = Query(default=None, pattern=r"^(table|map|board)$")) -> list[ViewOut]:
    return [_view(r) for r in await repo.list_views(kind)]


@views_router.post("", response_model=ViewOut, status_code=201, openapi_extra=profile(PROFILE_SESSION_CSRF))
async def post_view(request: Request, body: ViewPost,
                    principal: Any = Depends(require_roles("founder", "operator")),
                    repo: TenantRepo = Depends(tenant_repo)) -> ViewOut:
    # Columns are an allowlist, not a pass-through: a view definition that reaches the SQL layer
    # verbatim turns a saved view into a column-name injection point.
    unknown = [c for c in body.columns if c not in _VIEW_COLUMNS]
    if unknown:
        raise ApiError(422, ErrorCode.INVALID_BODY, "Unknown columns in view definition.",
                       details={"columns": unknown[:8]})
    row = {"id": f"vw_{new_id()[:18]}", "name": body.name.strip()[:120], "kind": body.kind,
           "columns": body.columns, "filters": body.filters, "created_at": int(time.time())}
    stored = await repo.create_view(row)
    await request.app.state.svc.audit.record(request, action="views.create", target=row["id"],
                                             actor=principal.user_id, org8=repo.org8,
                                             meta={"kind": body.kind})
    return _view({**row, **(stored or {})})


def _lst(row: dict[str, Any]) -> ListOut:
    return ListOut(id=str(row.get("id", ""))[:64], name=str(row.get("name", ""))[:120],
                   kind=str(row.get("kind") or "segment"), size=int(row.get("size") or 0),
                   created_at=int(row.get("created_at") or 0))


def _view(row: dict[str, Any]) -> ViewOut:
    return ViewOut(id=str(row.get("id", ""))[:64], name=str(row.get("name", ""))[:120],
                   kind=str(row.get("kind") or "table"), columns=_as_list(row.get("columns_json")
                                                                          or row.get("columns")),
                   filters=_as_dict(row.get("filters_json") or row.get("filters")))


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    return [str(v)[:64] for v in value][:40] if isinstance(value, list) else []


def _as_dict(value: Any) -> dict[str, str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {}
    if not isinstance(value, dict):
        return {}
    return {str(k)[:40]: str(v)[:120] for k, v in list(value.items())[:20]}
