"""Job submission. The gateway never runs collection, enrichment or sends — it queues them.

Job names are the wire contract with the worker build and must match `worker/jobs.py`
JOB_FUNCTIONS exactly; they are listed in openapi-notes.md so a rename is a deliberate
two-sided change.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from app.core.errors import ApiError, ErrorCode
from app.core.security import new_id
from app.services.redis_store import channel

log = logging.getLogger("kalki.arq")

# Contract with the worker build. Renaming one here without renaming it there turns a 202 into
# a job that silently never runs, so they live in one frozen set that tests can assert.
JOB_POLL_SIGNALS = "poll_signals"
JOB_ENRICH_ONE = "enrich_one"
JOB_ENRICH_BULK = "enrich_bulk"
JOB_VERIFY_LEADS = "verify_leads"
JOB_CRM_SYNC_RECONCILE = "crm_sync_reconcile"
JOB_CANARY_PROBE = "canary_probe"

# The console still exposes these routes, but the worker build registers no function for them.
# They stay named here so a submission is refused with a 501 that says so, instead of a 202
# whose job id never leaves `queued`.
JOB_SESSION_VERIFY = "session_verify"
JOB_NOVNC_START = "novnc_start"
JOB_SESSION_PAUSE = "session_pause"
JOB_TAP_EXECUTE = "tap_execute"

#: Positional parameters each worker function declares after `ctx`, keyed by wire name. ARQ
#: calls `fn(ctx, *args)`, so `submit` expands exactly these keys of the caller's args dict, in
#: this order. `worker/jobs.py` is the source of truth and the contract test parses both files.
JOB_POSITIONAL_ARGS: dict[str, tuple[str, ...]] = {
    JOB_POLL_SIGNALS: (),
    JOB_ENRICH_BULK: ("limit",),
    JOB_VERIFY_LEADS: ("entity_ids",),
    JOB_CRM_SYNC_RECONCILE: (),
    JOB_CANARY_PROBE: (),
}

#: Every name the gateway can hand to ARQ with a complete argument list.
JOB_SUPPORTED = frozenset(JOB_POSITIONAL_ARGS)
#: Known to the API surface, absent from the worker build: submit answers 501, never 202.
JOB_UNIMPLEMENTED = frozenset({JOB_SESSION_VERIFY, JOB_NOVNC_START, JOB_SESSION_PAUSE, JOB_TAP_EXECUTE})
#: The worker has the function, but the gateway has no value for a required parameter.
#: `enrich_one` is keyed by an `enrichment_jobs.id`; the api only reads that table today, so
#: queueing one would take the worker's lock and then answer `not_found`.
JOB_UNQUEUEABLE = frozenset({JOB_ENRICH_ONE})


def require_supported(job: str) -> None:
    """Refuse a job the worker cannot run, *before* the caller mutates a row or spends a tap.

    `submit` repeats this check; the early call exists for handlers whose side effect happens
    before the queue call, so a 501 can never leave a session flipped or a capability consumed.
    """
    if job in JOB_UNIMPLEMENTED:
        raise ApiError(501, ErrorCode.JOB_NOT_IMPLEMENTED,
                       "The worker build does not implement this job yet.", details={"job": job})
    if job in JOB_UNQUEUEABLE:
        raise ApiError(501, ErrorCode.JOB_NOT_IMPLEMENTED,
                       "The gateway cannot supply this job's arguments yet.", details={"job": job})
    if job not in JOB_SUPPORTED:
        raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "That job is not registered with the worker.")


def _payload(job: str, args: dict[str, Any]) -> tuple[Any, ...]:
    """Expand a caller's args dict into the worker's positional parameters, in signature order."""
    names = JOB_POSITIONAL_ARGS.get(job, ())
    missing = [name for name in names if args.get(name) is None]
    if missing:
        raise ApiError(422, ErrorCode.INVALID_BODY, "The job is missing a required argument.",
                       details={"fields": missing})
    return tuple(args[name] for name in names)


async def submit_and_record(svc: Any, job: str, *, org8: str, kind: str, args: dict[str, Any],
                            meta: dict[str, Any] | None = None) -> str:
    """Queue a named job, then record it as `queued` under the org's own keyspace.

    Both halves matter: an unrecorded job answers 202 with an id that 404s on the status poll, and
    a recorded job that never reached the queue is a spinner that never ends. The publish is
    best-effort by design — a dropped toast is not a reason to fail a submission the worker
    already owns.
    """
    job_id = await svc.arq.submit(job, org8=org8, args=args)
    at = int(time.time())
    await svc.jobs.create(org8=org8, job_id=job_id, kind=kind, meta=dict(meta or {}), at=at)
    await svc.pubsub.publish(channel(org8, "job_update"),
                             {"job_id": job_id, "kind": kind, "state": "queued", "at": at})
    return job_id


class ArqPool:
    """Lazy ARQ pool. Created on first submit so boot never depends on Redis."""

    def __init__(self, redis_url: str, *, factory: Any = None) -> None:
        self._url = redis_url
        self._factory = factory
        self._pool: Any = None

    async def _get(self) -> Any:
        if self._pool is None:
            if self._factory is not None:
                self._pool = await self._factory()
            else:
                from arq import create_pool  # noqa: PLC0415
                from arq.connections import RedisSettings  # noqa: PLC0415

                self._pool = await create_pool(RedisSettings.from_dsn(self._url), default_job_timeout=900)
        return self._pool

    async def submit(self, job: str, *, org8: str, args: dict[str, Any], job_id: str | None = None) -> str:
        require_supported(job)
        payload = _payload(job, args)
        queue_id = job_id or f"j_{new_id()[:20]}"
        try:
            pool = await self._get()
            # ARQ calls the worker function as fn(ctx, *args): ctx is the worker's own, org8 is
            # the envelope every job takes, and `payload` is exactly the parameters its signature
            # declares (worker/jobs.py is the source of truth for that list).
            await pool.enqueue_job(job, org8, *payload, job_id=queue_id)
        except ApiError:
            raise
        except Exception as exc:
            log.warning("submit failed job=%s kind=%s", job, type(exc).__name__)
            raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "The job queue is unavailable.") from exc
        return queue_id

    async def close(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            closer = getattr(pool, "close", None) or getattr(pool, "aclose", None)
            if closer is not None:
                result = closer()
                if hasattr(result, "__await__"):
                    await result


class QueueOnlyArq:
    """Dev/test gateway: records what would have run. Performs no I/O of any kind."""

    def __init__(self) -> None:
        self.submissions: list[dict[str, Any]] = []

    async def submit(self, job: str, *, org8: str, args: dict[str, Any], job_id: str | None = None) -> str:
        require_supported(job)
        payload = _payload(job, args)
        queue_id = job_id or f"j_{new_id()[:20]}"
        self.submissions.append({"job": job, "org8": org8, "args": args, "payload": payload,
                                 "job_id": queue_id})
        return queue_id

    def for_org(self, org8: str) -> list[dict[str, Any]]:
        return [s for s in self.submissions if s["org8"] == org8]
