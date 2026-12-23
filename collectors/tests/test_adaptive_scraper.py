"""Unit tests for AdaptiveFetcher, CircuitBreaker, CompetitorScheduler, DeadLetterQueue & publisher."""

from __future__ import annotations

import asyncio
import json

from collectors.adaptive_scraper import (
    GLOBAL_LIVE_EVENTS_CHANNEL,
    AdaptiveFetcher,
    CircuitBreaker,
    CompetitorScheduler,
    DeadLetterQueue,
    FetchResult,
    compute_backoff_s,
    org_signal_dot_channel,
    publish_signal_event,
)


class TestAdaptiveFetcher:
    def test_rejects_invalid_url_and_uses_injected_transport(self) -> None:
        async def _run() -> None:
            fetcher = AdaptiveFetcher()
            bad = await fetcher.fetch("ftp://example.com")
            assert bad.ok is False
            assert bad.error == "invalid_url"

            def _transport(url: str, mode: str, timeout: float) -> FetchResult:
                return FetchResult(
                    url=url, ok=True, status_code=200, mode=mode, backend="mock", body="<h1>ok</h1>"  # type: ignore[arg-type]
                )

            ok = await AdaptiveFetcher(transport=_transport).fetch(
                "https://example.in/profile", mode="stealthy"
            )
            assert ok.ok is True
            assert ok.status_code == 200
            assert ok.mode == "stealthy"

        asyncio.run(_run())

    def test_detect_backends_shape(self) -> None:
        detected = AdaptiveFetcher.detect_backends()
        assert set(detected) == {"scrapling_fetcher", "scrapling_stealthy", "curl_cffi"}
        assert all(isinstance(v, bool) for v in detected.values())


class TestCircuitBreaker:
    def test_closed_open_half_open_recovery(self) -> None:
        now = [100.0]
        cb = CircuitBreaker(
            account_id="ig-acct-1",
            failure_threshold=3,
            recovery_timeout_s=60.0,
            clock=lambda: now[0],
        )
        assert cb.allow_request() is True
        cb.record_failure(status_code=500)
        cb.record_failure(status_code=502)
        assert cb.state == "CLOSED"
        cb.record_failure(status_code=503)
        assert cb.state == "OPEN"
        assert cb.allow_request() is False

        now[0] += 61.0
        assert cb.allow_request() is True
        assert cb.state == "HALF_OPEN"
        cb.record_success()
        assert cb.state == "CLOSED"
        assert cb.consecutive_failures == 0

    def test_http_429_and_checkpoint_trip_immediately(self) -> None:
        cb1 = CircuitBreaker(account_id="a1", failure_threshold=5)
        cb1.record_failure(status_code=429)
        assert cb1.state == "OPEN"

        cb2 = CircuitBreaker(account_id="a2", failure_threshold=5)
        cb2.record_failure(checkpoint=True)
        assert cb2.state == "OPEN"


class TestCompetitorScheduler:
    def test_orders_hyper_hot_before_warm_before_cold(self) -> None:
        now = [1000.0]
        sched = CompetitorScheduler(clock=lambda: now[0])
        sched.register("cold-1", "https://c.example", tier="cold")
        sched.register("warm-1", "https://w.example", tier="warm")
        sched.register("hot-1", "https://h.example", tier="hyper_hot")

        due = sched.due_targets()
        assert [t.target_id for t in due] == ["hot-1", "warm-1", "cold-1"]

        sched.mark_polled("hot-1")
        assert [t.target_id for t in sched.due_targets()] == ["warm-1", "cold-1"]

        now[0] += 120.0
        assert next(t.target_id for t in sched.due_targets()) == "hot-1"


class TestDeadLetterQueueAndPublisher:
    def test_dlq_backoff_and_max_attempts(self) -> None:
        assert compute_backoff_s(1, base_s=10, cap_s=100) == 10.0
        assert compute_backoff_s(2, base_s=10, cap_s=100) == 20.0
        assert compute_backoff_s(10, base_s=10, cap_s=100) == 100.0

        now = [500.0]
        dlq = DeadLetterQueue(base_backoff_s=10.0, default_max_attempts=2, clock=lambda: now[0])

        async def _run() -> None:
            item = await dlq.enqueue("enrich_profile", {"entity_id": "e1"}, "timeout", attempt=1)
            assert item is not None
            assert dlq.pending_count() == 1
            assert await dlq.pop_ready() is None

            now[0] += 11.0
            popped = await dlq.pop_ready()
            assert popped is not None and popped.payload["entity_id"] == "e1"

            dropped = await dlq.enqueue("enrich_profile", {"entity_id": "e1"}, "timeout", attempt=3)
            assert dropped is None
            assert dlq.dropped_count == 1

        asyncio.run(_run())

    def test_publish_signal_event_routes_to_org_channel_and_stream(self) -> None:
        published: list[tuple[str, str]] = []
        streams: list[tuple[str, dict]] = []

        class _FakeRedis:
            async def publish(self, channel: str, message: str) -> int:
                published.append((channel, message))
                return 1

            async def xadd(self, key: str, fields: dict, maxlen: int = 1000, approximate: bool = True) -> str:
                streams.append((key, fields))
                return "1-0"

        async def _run() -> None:
            res = await publish_signal_event(
                _FakeRedis(),
                "a1b2c3d4",
                {"signal_id": "s1", "platform": "instagram"},
                stream_key="k:a1b2c3d4:st:signals",
                also_publish_global=True,
            )
            assert res["stream_id"] == "1-0"
            assert res["channels"] == [
                org_signal_dot_channel("a1b2c3d4"),
                GLOBAL_LIVE_EVENTS_CHANNEL,
            ]
            assert len(published) == 2
            decoded = json.loads(published[0][1])
            assert decoded["org8"] == "a1b2c3d4"
            assert decoded["event"] == "signal_dot"
            assert streams[0][0] == "k:a1b2c3d4:st:signals"

        asyncio.run(_run())
