"""Mounted-route proof for GET /map/aggregate (bare-app posture)."""

from __future__ import annotations

from app.core.config import Settings
from app.main import create_app
from starlette.testclient import TestClient


def _client() -> TestClient:
    return TestClient(create_app(Settings.for_tests()), raise_server_exceptions=False)


def test_map_aggregate_route_mounted_and_refuses_anonymous() -> None:
    resp = _client().get("/api/v1/map/aggregate")
    assert resp.status_code in (401, 403, 503)
    assert resp.status_code != 404
