"""Unit tests for SearXNG client pacing / retry / budget (no network)."""

import unittest
from collections import Counter

from client import (
    BudgetExhausted,
    Pacing,
    SearxClient,
    SearxError,
    backoff_delay,
)


class FakeClock:
    def __init__(self):
        self.now = 0.0
        self.slept: list[float] = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def ok_transport(params, calls=None):
    if calls is not None:
        calls.append(params)
    return {"results": [], "unresponsive_engines": [["brave", "too many requests"]]}


class PacingTest(unittest.TestCase):
    def test_first_request_no_wait(self):
        fc = FakeClock()
        pacing = Pacing(2.0, clock=fc.clock, sleep=fc.sleep)
        self.assertEqual(pacing.wait(), 0.0)
        self.assertEqual(fc.slept, [])

    def test_second_request_padded_to_interval(self):
        fc = FakeClock()
        pacing = Pacing(2.0, clock=fc.clock, sleep=fc.sleep)
        pacing.wait()
        fc.now += 0.5  # half a second spent on the first request
        slept = pacing.wait()
        self.assertEqual(slept, 1.5)
        self.assertEqual(fc.slept, [1.5])

    def test_no_sleep_when_already_late(self):
        fc = FakeClock()
        pacing = Pacing(2.0, clock=fc.clock, sleep=fc.sleep)
        pacing.wait()
        fc.now += 5.0
        self.assertEqual(pacing.wait(), 0.0)
        self.assertEqual(fc.slept, [])


class BackoffTest(unittest.TestCase):
    def test_exponential_with_cap(self):
        self.assertEqual(backoff_delay(0, base=2.0, cap=15.0), 2.0)
        self.assertEqual(backoff_delay(1, base=2.0, cap=15.0), 4.0)
        self.assertEqual(backoff_delay(2, base=2.0, cap=15.0), 8.0)
        self.assertEqual(backoff_delay(3, base=2.0, cap=15.0), 15.0)
        self.assertEqual(backoff_delay(10, base=2.0, cap=15.0), 15.0)


class SearxClientTest(unittest.TestCase):
    def make(self, transport, **kw):
        fc = FakeClock()
        kwargs = dict(min_interval=2.0, max_retries=2, budget=10,
                      clock=fc.clock, sleep=fc.sleep, transport=transport)
        kwargs.update(kw)
        return SearxClient("http://searx.test:8888", **kwargs), fc

    def test_pacing_between_requests(self):
        client, fc = self.make(lambda p: ok_transport(p))
        client.search("one")
        client.search("two")
        # the second request must have waited >= 2s
        self.assertTrue(fc.slept and fc.slept[-1] >= 2.0, fc.slept)

    def test_retry_then_success(self):
        attempts = Counter()

        def transport(params):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise SearxError("boom", retryable=True)
            return ok_transport(params)

        client, fc = self.make(transport)
        data = client.search("q")
        self.assertIn("results", data)
        self.assertEqual(client.stats["retries"], 2)
        self.assertEqual(client.stats["requests"], 3)  # retries spend budget too
        self.assertEqual(client.stats["errors"], 2)
        self.assertIn(2.0, fc.slept)
        self.assertIn(4.0, fc.slept)

    def test_non_retryable_raises_immediately(self):
        def transport(params):
            raise SearxError("bad request", status=400, retryable=False)

        client, _ = self.make(transport)
        with self.assertRaises(SearxError):
            client.search("q")
        self.assertEqual(client.stats["requests"], 1)
        self.assertEqual(client.stats["retries"], 0)

    def test_retryable_exhausts_retries(self):
        def transport(params):
            raise SearxError("down", retryable=True)

        client, _ = self.make(transport, max_retries=1)
        with self.assertRaises(SearxError):
            client.search("q")
        self.assertEqual(client.stats["requests"], 2)

    def test_budget_is_hard_even_with_retries(self):
        def transport(params):
            raise SearxError("down", retryable=True)

        client, _ = self.make(transport, max_retries=5, budget=2)
        with self.assertRaises(BudgetExhausted):
            client.search("q")
        self.assertEqual(client.stats["requests"], 2)
        self.assertEqual(client.budget_left, 0)

    def test_budget_across_searches(self):
        client, _ = self.make(lambda p: ok_transport(p), budget=2)
        client.search("one")
        client.search("two")
        with self.assertRaises(BudgetExhausted):
            client.search("three")

    def test_unresponsive_aggregated(self):
        client, _ = self.make(lambda p: ok_transport(p))
        client.search("one")
        client.search("two")
        self.assertEqual(client.unresponsive[("brave", "too many requests")], 2)

    def test_params_forwarded(self):
        calls = []
        client, _ = self.make(lambda p: ok_transport(p, calls))
        client.search("q", categories="web", engines="bing", pageno=2)
        self.assertEqual(calls[0]["categories"], "web")
        self.assertEqual(calls[0]["engines"], "bing")
        self.assertEqual(calls[0]["pageno"], "2")
        self.assertEqual(calls[0]["format"], "json")


if __name__ == "__main__":
    unittest.main()
