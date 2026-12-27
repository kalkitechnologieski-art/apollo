"""Mounted-route proof for GET /ops/demand-analytics.

Bare-app posture (same as test_ops_canary_splink): identity fails closed
without started stores, so the route must refuse anonymous callers and must
never 404. Authenticated numerics are verified live against the tenant DB.
"""

from __future__ import annotations

from app.core.config import Settings
from app.main import create_app
from starlette.testclient import TestClient


def _client() -> TestClient:
    return TestClient(create_app(Settings.for_tests()), raise_server_exceptions=False)


def test_demand_analytics_route_mounted_and_refuses_anonymous() -> None:
    resp = _client().get("/api/v1/ops/demand-analytics")
    assert resp.status_code in (401, 403, 503)
    assert resp.status_code != 404

