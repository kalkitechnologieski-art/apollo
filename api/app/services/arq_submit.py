"""Job submission. The gateway never runs collection, enrichment or sends — it queues them.

Job names are the wire contract with the worker build and must match `worker/settings.py`
exactly; they are listed in openapi-notes.md so a rename is a deliberate two-sided change.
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
# a job that silently never runs, so they live in one frozen tuple that tests can assert.
JOB_POLL_SIGNALS = "poll_signals"
JOB_ENRICH_ENTITY = "enrich_entity"
JOB_ENRICH_BULK = "enrich_bulk"
JOB_VERIFY_CONTACT = "verify_contacts"
JOB_CRM_SYNC = "crm_pull"
JOB_CRM_RECONCILE = "crm_reconcile"
JOB_CRM_PUSH = "crm_push_lead"
JOB_SESSION_VERIFY = "session_verify"
JOB_NOVNC_START = "novnc_start"
JOB_SESSION_PAUSE = "session_pause"
JOB_CANARY_PROBE = "canary_probe"
JOB_SPLINK_RUN = "splink_run"
JOB_TAP_EXECUTE = "tap_execute"
JOB_SENDBACK = frozenset({JOB_POLL_SIGNALS, JOB_ENRICH_ENTITY, JOB_ENRICH_BULK, JOB_VERIFY_CONTACT,
                          JOB_CRM_SYNC, JOB_CRM_RECONCILE, JOB_CRM_PUSH, JOB_SESSION_VERIFY, JOB_NOVNC_START,
                          JOB_SESSION_PAUSE, JOB_CANARY_PROBE, JOB_SPLINK_RUN, JOB_TAP_EXECUTE})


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
        if job not in JOB_SENDBACK:
            raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "That job is not registered with the worker.")
        queue_id = job_id or f"j_{new_id()[:20]}"
        try:
            pool = await self._get()
            # `job_id` is namespaced by org on the worker side; here the org travels in the
            # payload so the worker can build `k:<org8>:...` keys without trusting a prefix.
            await pool.enqueue_job(job, org8, args, job_id=queue_id)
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
        if job not in JOB_SENDBACK:
            raise ApiError(503, ErrorCode.SERVICE_UNAVAILABLE, "That job is not registered with the worker.")
        queue_id = job_id or f"j_{new_id()[:20]}"
        self.submissions.append({"job": job, "org8": org8, "args": args, "job_id": queue_id})
        return queue_id

    def for_org(self, org8: str) -> list[dict[str, Any]]:
        return [s for s in self.submissions if s["org8"] == org8]
