"""SSE stream.

Isolation is structural: a subscriber joins `k:<org8>:ev:<event>` for the org *its session row
names*, and no other channel. There is no wildcard subscription and no org argument on the request,
so a cross-tenant leak would require the subscribe call itself to be wrong.

Two resource rules for a 480 MB box: a comment heartbeat every 15 s keeps proxies from retiring the
connection, and a hard wall-clock ceiling means a client that forgets to close cannot pin a worker
forever. `Retry: 3000` tells the browser to come back after a drop.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, Request
from starlette.responses import StreamingResponse

from app.core.errors import ApiError, ErrorCode
from app.deps import PROFILE_SESSION_READ, budget, identity, profile, services_of
from app.services.redis_store import ALL_EVENTS, channel

router = APIRouter(tags=["stream"])

RETRY_MS = 3000


@router.get("/stream", openapi_extra=profile(PROFILE_SESSION_READ))
async def stream(request: Request, principal: Any = Depends(identity)) -> StreamingResponse:
    svc = services_of(request)
    await budget(request, principal)
    org8 = principal.org8
    if not org8:
        raise ApiError(403, ErrorCode.NO_ACTIVE_ORG,
                       "This session has no organisation to stream. Switch organisation or impersonate one.")
    names = [channel(org8, event) for event in ALL_EVENTS]
    subscriptions = [svc.pubsub.subscribe(name) for name in names]
    return StreamingResponse(_pump(request, svc, org8, subscriptions), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no",
                                      "Content-Encoding": "identity", "Retry": str(RETRY_MS)},
                             background=_closer(subscriptions))


async def _pump(request: Request, svc: Any, org8: str, subs: list[Any]) -> AsyncIterator[str]:
    """`retry:` first, then events, then a comment heartbeat whenever the org has been quiet."""
    out: asyncio.Queue[tuple[str, dict[str, Any] | None]] = asyncio.Queue(maxsize=64)
    readers = [asyncio.create_task(_read(sub, out)) for sub in subs]
    deadline = time.monotonic() + svc.settings.sse_max_seconds
    beat = svc.settings.sse_heartbeat_s
    yield f"retry: {RETRY_MS}\n\n"
    try:
        while time.monotonic() < deadline:
            if await request.is_disconnected():
                return
            try:
                event, payload = await asyncio.wait_for(out.get(), timeout=beat)
            except asyncio.TimeoutError:
                yield f": ka {int(time.time())}\n\n"
                continue
            if payload is None:
                continue
            yield _frame(event, payload)
    finally:
        for task in readers:
            task.cancel()


async def _read(sub: Any, out: asyncio.Queue) -> None:
    try:
        async for message in sub.messages():
            name = str(message.get("event") or sub.channel.rsplit(":", 1)[-1])
            out.put_nowait((name, dict(message)))
    except asyncio.CancelledError:
        raise
    except Exception:
        # A dead subscriber must not take the response down: the client reconnects on its own.
        return


def _frame(event: str, payload: dict[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "event"}
    safe = event if event in ALL_EVENTS else "job_update"
    return f"event: {safe}\ndata: {json.dumps(body, separators=(',', ':'), default=str)}\n\n"


def _closer(subs: list[Any]) -> Any:
    from starlette.background import BackgroundTask  # noqa: PLC0415

    async def close() -> None:
        for sub in subs:
            try:
                await sub.close()
            except Exception:
                pass

    return BackgroundTask(close)
