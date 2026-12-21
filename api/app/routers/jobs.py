"""Job status: the other half of every 202.

CONTRACT §4 makes `202 + {"job_id"}` the only answer an async operation may give, and `deps.accepted`
builds the `status_url` from one constant so an answer can never point at a route that does not exist.
This is that route.

Two decisions are worth their weight in the file:

* **The tenant handle is not opened here.** A job lives in redis under `k:<org8>:job:<id>`, not in
  SQL, so `Depends(tenant_repo)` would open a per-org pool on every 2-second status poll — the exact
  churn the pool cap exists to prevent — and buy nothing. Isolation comes from the same place it does
  everywhere: `org8` is read from the authenticated session row, never from the request, so the key an
  attacker can name is only the key their own org owns.
* **One answer for every kind of absence.** A job that never existed, a job whose seven-day TTL has
  passed, and a job belonging to another org are the same 404 with the same message. A status poll that
  distinguishes them is an oracle for "did that other tenant run something", and job ids leak in URLs,
  logs and support tickets.
"""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Depends, Path, Request

from app.core.errors import ApiError, ErrorCode
from app.deps import PROFILE_SESSION_READ, identity, profile, services_of
from app.schemas.common import ID_PATTERN
from app.schemas.ops import JobOut

router = APIRouter(prefix="/jobs", tags=["jobs"])

_ID_RE = re.compile(ID_PATTERN)
# The worker writes these; anything else is a version skew, and a status endpoint that invents a state
# is worse than one that admits it cannot read the record.
_STATES = frozenset({"queued", "running", "done", "failed", "sniped_oom", "unknown"})


@router.get("/{job_id}", response_model=JobOut, openapi_extra=profile(PROFILE_SESSION_READ))
async def job_status(request: Request, principal: Any = Depends(identity),
                     job_id: str = Path(pattern=ID_PATTERN)) -> JobOut:
    """Where a submitted job stands. Read-only: nothing here can start, retry or cancel anything."""
    svc = services_of(request)
    org8 = principal.org8
    if org8 is None:
        # A control-scope session has no job keyspace to read. Answered as a missing job rather than
        # as a permission problem, because the difference is itself a fact about the caller's session.
        raise ApiError(404, ErrorCode.NOT_FOUND, "No job with that id is recorded for this organisation.")
    record = await svc.jobs.get(org8=org8, job_id=job_id)
    if not isinstance(record, dict):
        raise ApiError(404, ErrorCode.NOT_FOUND, "No job with that id is recorded for this organisation.")
    return _out(record, fallback_id=job_id)


def _out(record: dict[str, Any], *, fallback_id: str) -> JobOut:
    """Shape a stored record defensively.

    The record is written by a different process, possibly an older one. Anything unusable becomes the
    honest default rather than a 500: `unknown` state, zero progress, no detail.
    """
    state = str(record.get("state") or "")
    detail = record.get("detail")
    stored = str(record.get("job_id") or "")
    return JobOut(
        # The stored id wins over the path id so a caller cannot be shown a status row under a key it
        # did not ask with — unless it is unusable, in which case the (validated) path id is echoed.
        job_id=stored if _ID_RE.fullmatch(stored) else fallback_id,
        kind=str(record.get("kind") or "")[:64],
        state=state if state in _STATES else "unknown",
        created_at=_epoch(record.get("created_at")),
        updated_at=_epoch(record.get("updated_at")),
        progress=_progress(record.get("progress")),
        detail=dict(detail) if isinstance(detail, dict) else {},
    )


def _epoch(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _progress(value: Any) -> int:
    try:
        return max(0, min(100, int(value)))
    except (TypeError, ValueError):
        return 0
