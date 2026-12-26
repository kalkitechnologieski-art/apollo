"""Mounted-route proof for POST /ops/canary-probe + /ops/splink-run.

A bare test app has no started stores, so identity fails closed (401/403/503)
rather than serving; either way the routes must exist (never 404) and must
refuse anonymous callers. Authenticated behaviour is covered by the container
suite's live probe of /ops/health sharing the same probe() path.
"""

from __future__ import annotations

from app.core.config import Settings
from app.main import create_app
from starlette.testclient import TestClient


def _client() -> TestClient:
    return TestClient(create_app(Settings.for_tests()), raise_server_exceptions=False)


def test_canary_probe_route_mounted_and_refuses_anonymous() -> None:
    resp = _client().post("/api/v1/ops/canary-probe")
    assert resp.status_code in (401, 403, 503)
    assert resp.status_code != 404


def test_splink_run_route_mounted_and_refuses_anonymous() -> None:
    resp = _client().post("/api/v1/ops/splink-run")
    assert resp.status_code in (401, 403, 503)
    assert resp.status_code != 404
