"""GET /plans: the admin console's plan catalogue read.

The route is control-plane only (platform_admin). The mapping is pinned here
because the wire names (`plan_id`, `seats`, `daily_*_cap`) intentionally differ
from the DDL column names (`code`, `seat_cap`, `*_daily_cap`), and `plan_id`
must be the plan code the approve payload resolves via `plan_for_code`.
"""

from __future__ import annotations

from app.core.config import Settings
from app.main import create_app
from app.routers.org import _plan
from app.schemas.org import PlanOut


def test_plan_mapping_uses_code_and_caps() -> None:
    row = {
        "id": "11111111-0000-4000-8000-000000000001",
        "code": "standard",
        "name": "Standard",
        "seat_cap": 5,
        "cold_email_daily_cap": 100,
        "whatsapp_daily_cap": 10,
        "automation_allowed": 1,
        "retention_days": 365,
        "feature_flags": "{}",
        "active": 1,
    }
    out = _plan(row)
    assert isinstance(out, PlanOut)
    assert out.plan_id == "standard"
    assert out.name == "Standard"
    assert out.seats == 5
    assert out.daily_cold_email_cap == 100
    assert out.daily_whatsapp_cap == 10
    assert out.retention_days == 365
    assert out.price_paise is None


def test_plan_mapping_tolerates_missing_and_none_values() -> None:
    out = _plan({"code": "trial", "name": None})
    assert out.plan_id == "trial"
    assert out.seats == 0
    assert out.daily_cold_email_cap == 0
    assert out.retention_days == 0


def test_plans_route_requires_a_session() -> None:
    settings = Settings.for_tests(KALKI_DB_PORT=1, KALKI_REDIS_URL="redis://127.0.0.1:1/0")
    app = create_app(settings)
    paths = {getattr(r, "path", "") for r in app.routes}
    assert "/api/v1/plans" in paths
    from starlette.testclient import TestClient

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get("/api/v1/plans")
    # A bare app has no started session store, so identity fails closed (503)
    # instead of 401; either way the anonymous call is refused, never served.
    assert resp.status_code in (401, 403, 503)

