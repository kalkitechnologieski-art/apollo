"""The drift guard `app/deps.py` promises.

Route-level security here is declared twice on purpose: once as a real `Depends(...)` that the
framework enforces, once in `openapi_extra` as the machine-readable profile the console and the audit
of the API surface are built from. Two sources of one truth means they can disagree, and the way they
disagree is always the same bad story — the declaration says "session+csrf" while the handler quietly
stopped requiring either, and every functional test still passes because the test author already had a
session cookie. These tests assert the two agree for every route in the build.

Four proofs, in the order `deps.py` lists them:

1. the declared profile matches the guards actually attached to the route (and the reverse: a route
   with a guard and no declaration is the same defect wearing a different hat);
2. every `202` points its `status_url` at a route that exists;
3. nothing is mounted outside `API_PREFIX` except a written-down allowlist;
4. the application imports and runs its whole startup with no database and no redis reachable, and
   answers `/ops/health` with names instead of a traceback.

Plus the arithmetic that started this: the number of `@router.*` decorators in `app/routers/` must be
mounted, so a router file that was never included fails here rather than in production.
"""

from __future__ import annotations

import inspect
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi import Depends, FastAPI
from fastapi.routing import APIRoute
from starlette.testclient import TestClient

from app import deps
from app.core.config import Settings
from app.deps import (API_PREFIX, JOB_STATUS_PATH, PROFILE_ADMIN, PROFILE_ANON_ORIGIN, PROFILE_PUBLIC,
                      PROFILE_SIGNED, PROFILE_SESSION_CSRF, PROFILE_SESSION_READ, accepted)
from app.main import ROUTERS, create_app
from app.schemas.common import JobAccepted

ROUTERS_DIR = Path(inspect.getfile(deps)).parent / "routers"

# FastAPI's own diagnostic surface. Not under the prefix because the edge never forwards it, and only
# ever built when `Settings.env == "development"` — publishing the guard table to a public origin would
# be handing over a map of which routes changed their minds.
NON_API_ALLOWLIST = frozenset({"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"})

# Callables that mean "this route asked who you are". A class-based guard (`require_roles(...)`) is
# matched by its type name, since the dependency object is an instance.
SESSION_GUARDS = frozenset({"identity", "optional_identity", "tenant_repo", "require_roles",
                            "require_control_role"})
# What each declared profile must reach through the dependency tree. Empty means "must reach nothing".
REQUIRED: dict[str, frozenset[str]] = {
    PROFILE_SESSION_READ: frozenset({"identity"}),
    PROFILE_SESSION_CSRF: frozenset({"identity"}),
    PROFILE_ADMIN: frozenset({"require_control_role"}),
    PROFILE_ANON_ORIGIN: frozenset({"anonymous_mutation"}),
    PROFILE_SIGNED: frozenset(),
    PROFILE_PUBLIC: frozenset(),
}
# What each declared profile must NOT reach. A signed machine callback that also requires a session is
# not signed, and a public route with a session guard is not public.
FORBIDDEN: dict[str, frozenset[str]] = {
    PROFILE_SESSION_READ: frozenset(),
    PROFILE_SESSION_CSRF: frozenset({"optional_identity"}),
    PROFILE_ADMIN: frozenset({"optional_identity"}),
    PROFILE_ANON_ORIGIN: SESSION_GUARDS,
    PROFILE_SIGNED: SESSION_GUARDS,
    PROFILE_PUBLIC: SESSION_GUARDS | frozenset({"anonymous_mutation", "enforce_idempotency"}),
}
KNOWN_PROFILES = frozenset(REQUIRED)
# Substrings the two profile rules look for in a handler's source. Named constants so the search
# strings are not written inline where a reader (or a formatter) has to guess where a paren ends.
CALL_ACCEPTED = "accepted" + "("
CALL_VERIFY = "verify_inbound" + "("
#: The response fields that identify a staged-tap 202 (see the exemption in the 202 test).
STAGED_TAP_FIELDS = frozenset({"tap_id", "body_sha256", "sends"})


@pytest.fixture(scope="module")
def app() -> FastAPI:
    """Assembled exactly as `uvicorn app.main:app` assembles it, minus the environment.

    Ports no service on this host can answer, so the whole suite doubles as the proof that a dead
    database cannot turn routing, validation or the guards into a 500.
    """
    return create_app(Settings.for_tests(KALKI_DB_PORT=1, KALKI_REDIS_URL="redis://127.0.0.1:1/0"))


@pytest.fixture(scope="module")
def api_routes(app: FastAPI) -> list[APIRoute]:
    return [route for route in app.routes if isinstance(route, APIRoute)]


def guard_names(route: APIRoute) -> set[str]:
    """Every guard callable reachable from the route, sub-dependencies included."""
    found: set[str] = set()
    for call in _walk(route.dependant):
        name = getattr(call, "__name__", None) or type(call).__name__
        found.add(name)
    return found


def _walk(dependant: Any) -> Iterator[Any]:
    for sub in dependant.dependencies:
        yield sub.call
        yield from _walk(sub)


def declared_profile(route: APIRoute) -> str | None:
    extra = route.openapi_extra or {}
    value = extra.get("x-kalki-auth")
    return value if isinstance(value, str) else None


def drift(route: APIRoute) -> list[str]:
    """Every way one route's declaration and its guards disagree. Empty list means the route is honest."""
    problems: list[str] = []
    profile = declared_profile(route)
    names = guard_names(route)
    if profile is None:
        problems.append("no x-kalki-auth declaration")
        if names & SESSION_GUARDS:
            problems.append(f"guards {sorted(names & SESSION_GUARDS)} with no declaration")
        return problems
    if profile not in KNOWN_PROFILES:
        problems.append(f"unknown profile {profile!r}")
        return problems
    missing = REQUIRED[profile] - names
    if missing:
        problems.append(f"declares {profile} but never runs {sorted(missing)}")
    leaked = FORBIDDEN[profile] & names
    if leaked:
        problems.append(f"declares {profile} but runs {sorted(leaked)}")
    if profile == PROFILE_SESSION_CSRF and set(route.methods) <= deps.READ_METHODS:
        problems.append("declares csrf on a read-only method")
    if profile == PROFILE_SESSION_READ and not set(route.methods) <= deps.READ_METHODS:
        problems.append("declares a session read but accepts a mutation")
    if profile == PROFILE_SIGNED:
        problems.extend(_signed_source_problems(route))
    unexplained = names - SESSION_GUARDS - {"anonymous_mutation", "enforce_idempotency", "budget",
                                          "services_of", "read_body"}
    if unexplained and profile != PROFILE_PUBLIC:
        problems.append(f"guards outside the profile vocabulary: {sorted(unexplained)}")
    return problems


def _signed_source_problems(route: APIRoute) -> list[str]:
    """A machine callback has no session dependency to point at, so its gate is a named verifier call.

    `openapi_extra` for `signed-request` claims "the HMAC is what authorises this request". The only
    thing that can prove the claim on a route with no `Depends` is that the handler actually calls the
    verifier — so the claim is checked against the handler's source, and a handler that drops the call
    fails this suite even though every functional test still passes.
    """
    try:
        source = inspect.getsource(route.endpoint)
    except (OSError, TypeError):  # pragma: no cover - every handler here is a real module-level def
        return ["signed route has no readable source to prove its verifier"]
    if "verify_inbound(" not in source:
        return ["declares signed-request but never calls the HMAC verifier"]
    return []


# -- 1. declaration vs guards ----------------------------------------------------------------


@pytest.mark.security
def test_every_route_declares_a_profile_that_matches_its_guards(api_routes: list[APIRoute]) -> None:
    assert api_routes, "no routes were mounted at all"
    broken = [(f"{sorted(route.methods)} {route.path}", drift(route)) for route in api_routes]
    bad = [(where, problems) for where, problems in broken if problems]
    assert not bad, "route security declaration drift:\n" + "\n".join(
        f"  {where}: {'; '.join(problems)}" for where, problems in bad)


@pytest.mark.security
def test_the_guard_actually_detects_a_dropped_dependency() -> None:
    """A drift check that cannot fail is not a check.

    The scenario `deps.py` names — "a handler that dropped its `Depends(identity)` while claiming
    `session+csrf`" — is rebuilt here as a throwaway route and must be reported. Without this, a bug in
    `drift()` would silently green-light every real route.
    """
    probe = FastAPI()

    @probe.post("/x", openapi_extra=deps.profile(PROFILE_SESSION_CSRF))
    async def honest(request: Any = None, who: Any = Depends(deps.identity)) -> dict[str, str]:
        return {"ok": "yes"}

    @probe.post("/y", openapi_extra=deps.profile(PROFILE_SESSION_CSRF))
    async def stripped(request: Any = None) -> dict[str, str]:
        return {"ok": "yes"}

    routes = {route.path: route for route in probe.routes if isinstance(route, APIRoute)}
    assert drift(routes["/x"]) == []
    assert "never runs" in " ".join(drift(routes["/y"]))


@pytest.mark.security
def test_signed_profile_without_a_verifier_is_refused() -> None:
    probe = FastAPI()

    @probe.post("/callback", openapi_extra=deps.profile(PROFILE_SIGNED))
    async def unsigned(body: dict[str, Any]) -> dict[str, bool]:
        return {"ok": True}

    route = next(r for r in probe.routes if isinstance(r, APIRoute))
    assert "never calls the HMAC verifier" in " ".join(drift(route))


# -- 2. every 202 points at a route that exists -----------------------------------------------


def _resolve(app: FastAPI, path: str) -> APIRoute | None:
    """Match against the routes the app actually holds.

    Starlette 0.41's ``APIRouter`` has no ``.resolve``; a scope-based lookup here would test an API
    that does not exist rather than the routing the deployment uses.
    """
    for route in app.routes:
        if isinstance(route, APIRoute) and "GET" in (route.methods or set()):
            match = route.path_regex.match(path)
            if match:
                return route
    return None


def test_job_status_path_from_the_helper_resolves_to_a_real_route(app: FastAPI) -> None:
    answer = accepted("j_0123456789abcdef")
    assert isinstance(answer, JobAccepted)
    assert answer.status_url == f"{JOB_STATUS_PATH}j_0123456789abcdef"
    route = _resolve(app, answer.status_url)
    assert route is not None, f"status_url {answer.status_url} matches no route"
    assert route.path == f"{API_PREFIX}/jobs/{{job_id}}"


@pytest.mark.security
def test_every_async_answer_goes_through_the_one_helper(api_routes: list[APIRoute]) -> None:
    """A 202 handler that builds its own body could point `status_url` anywhere, including nowhere.

    `accepted()` is the only sanctioned way to answer async, so a 202 route either declares
    `JobAccepted` or its source has to name the helper.

    The anonymous lane is checked differently, and the difference is the security property, not an
    exemption: `/auth/request-access` must answer word-for-word the same whether the address exists or
    not, so it may not hand back a job handle at all — an id the caller could poll is an existence
    oracle. What is enforced there is that the model is *incapable* of carrying one: every field
    defaulted, nothing the handler could fill in conditionally.
    """
    offenders: list[str] = []
    for route in api_routes:
        if route.status_code != 202:
            continue
        if (route.openapi_extra or {}).get("x-kalki-auth") == PROFILE_ANON_ORIGIN:
            model = route.response_model
            revealable = [name for name, f in (model.model_fields.items() if model else [])
                          if f.is_required()]
            if revealable:
                offenders.append(f"{route.path}: anonymous 202 can return {revealable}")
            continue
        if route.response_model is JobAccepted:
            continue
        # The staged-tap answer is the one 202 that is not a job: nothing has been queued, the
        # owner has to approve the tap first, and the response model's job is to say exactly that
        # (`tap_id` + the granted digest + `sends=False`). It is recognised by that shape rather
        # than by path so a second staging route inherits the same rule.
        if STAGED_TAP_FIELDS <= set(getattr(route.response_model, "model_fields", {}) or {}):
            continue
        try:
            source = inspect.getsource(route.endpoint)
        except (OSError, TypeError):  # pragma: no cover
            offenders.append(f"{route.path}: unreadable source")
            continue
        if CALL_ACCEPTED not in source:
            offenders.append(f"{route.path}: 202 with neither JobAccepted nor accepted()")
    assert not offenders, "unbound async answers: " + "; ".join(offenders)


# -- 3. nothing outside the prefix -------------------------------------------------------------


def test_no_route_is_mounted_outside_the_api_prefix(api_routes: list[APIRoute]) -> None:
    outside = sorted({route.path for route in api_routes if not route.path.startswith(f"{API_PREFIX}/")})
    assert not outside, f"routes outside {API_PREFIX} (the edge only forwards /api/*): {outside}"


def test_the_whole_mounted_surface_stays_prefixable_or_allowlisted(app: FastAPI) -> None:
    strays = sorted({getattr(route, "path", "") for route in app.routes
                     if getattr(route, "path", "") and not route.path.startswith(API_PREFIX)
                     and route.path not in NON_API_ALLOWLIST})
    assert not strays, f"unlisted non-API routes: {strays}"


def test_every_router_object_in_the_manifest_is_mounted(api_routes: list[APIRoute]) -> None:
    """The include list is the only thing between a written router and a route nobody can reach."""
    mounted = {id(route) for route in api_routes}
    expected = sum(len(router.routes) for router, _label in ROUTERS)
    assert len(mounted) == expected, (
        f"{expected} routes in the manifest, {len(mounted)} mounted")


def test_decorator_count_is_the_mounted_count(api_routes: list[APIRoute]) -> None:
    """Every `@router.<verb>` in `app/routers/*.py` must appear in the app.

    Counted from the source rather than from an import, so a router file that fails to import, or a
    router object that was never handed to `include_router`, shows up as a mismatch instead of a skip.
    This is the arithmetic behind "the api has never been able to boot": nothing else in the tree can
    notice that a finished, decorated router simply was not mounted.
    """
    decorator = re.compile(r"^@\w+\.(get|post|patch|put|delete|head|options)\(", re.M)
    declared = {path.name: len(decorator.findall(path.read_text(encoding="utf-8")))
                for path in sorted(ROUTERS_DIR.glob("*.py"))}
    total = sum(declared.values())
    assert total, "no route decorators found at all: the source glob is wrong"
    assert total == len(api_routes), (
        f"declared {total} decorated routes ({declared}) but {len(api_routes)} are mounted")


def test_ops_and_jobs_are_mounted_where_the_contract_says(api_routes: list[APIRoute]) -> None:
    paths = {route.path for route in api_routes}
    assert f"{API_PREFIX}/ops/health" in paths
    assert f"{API_PREFIX}/jobs/{{job_id}}" in paths


# -- 4. boots with nothing reachable -----------------------------------------------------------


def test_the_application_imports_with_no_environment_at_all() -> None:
    """`import app.main` must not read `KALKI_*`, open a socket, or decide anything about a host.

    Run in a child interpreter with the variables stripped: an in-process test cannot prove that the
    module-level `app = create_app()` is side-effect free, because this process already imported it.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("KALKI_")}
    child = ("from fastapi.routing import APIRoute;"
             "import app.main as m;"
             "print(len([r for r in m.app.routes if isinstance(r, APIRoute)]))")
    result = subprocess.run([sys.executable, "-c", child], capture_output=True, text=True, env=env,
                            cwd=str(Path(inspect.getfile(deps)).parent.parent), timeout=180)
    assert result.returncode == 0, f"import failed: {result.stderr[-1200:]}"
    mounted = result.stdout.strip()
    assert mounted.isdigit() and int(mounted) > 0, (mounted, result.stderr[-400:])


@pytest.mark.security
def test_startup_and_health_survive_a_dead_database_and_a_dead_cache() -> None:
    app = create_app(Settings.for_tests(KALKI_DB_PORT=1, KALKI_REDIS_URL="redis://127.0.0.1:1/0"))
    with TestClient(app, raise_server_exceptions=False) as client:
        assert app.state.svc is not None, "lifespan did not build the container"
        assert app.state.svc.started, "startup must finish even when every dependency is unreachable"
        response = client.get("/api/v1/ops/health")
        assert response.status_code == 503, "an unreachable control plane must not answer 200"
        body = response.json()
        assert set(body) == {"ok", "state", "version", "request_id", "checks", "limits"}
        assert body["ok"] is False
        assert body["state"] in {"degraded", "starting"}
        assert body["checks"]["control"] == "down"
        assert body["checks"]["redis"] == "down"
        assert len(body["request_id"]) == 8
        # A guard that reports its own presence: the checks map is a fixed vocabulary, never a
        # driver message.
        assert all(value in {"up", "down", "inconsistent", "on-demand", "fresh", "stale", "unknown",
                            "ready", "absent", "not-started", "not-wired"}
                   for value in body["checks"].values())
        assert not _secret_shaped(response.text)


def test_health_and_job_reads_need_no_session_for_health_and_one_for_jobs() -> None:
    app = create_app(Settings.for_tests(KALKI_DB_PORT=1, KALKI_REDIS_URL="redis://127.0.0.1:1/0"))
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/api/v1/ops/health").status_code in {200, 503}
        unauthenticated = client.get("/api/v1/jobs/j_abc123")
        assert unauthenticated.status_code == 401
        assert unauthenticated.json()["error"]["code"] == "unauthenticated"
        # One answer for every kind of absence, and never a 403 that confirms the id exists.
        assert client.get("/api/v1/no-such-path").status_code == 404


def test_error_shape_and_security_headers_on_every_response() -> None:
    app = create_app(Settings.for_tests(KALKI_DB_PORT=1, KALKI_REDIS_URL="redis://127.0.0.1:1/0"))
    with TestClient(app, raise_server_exceptions=False) as client:
        for method, path in (("GET", "/api/v1/ops/health"), ("GET", "/api/v1/jobs/x"),
                             ("POST", "/api/v1/auth/login"), ("GET", "/api/v1/missing")):
            response = client.request(method, path, json={})
            low = {k.lower() for k in response.headers}
            assert {"x-request-id", "cache-control", "x-content-type-options", "x-frame-options",
                    "content-security-policy", "referrer-policy"} <= low, (path, response.headers)
            assert response.headers["x-frame-options"] == "DENY"
            assert "no-store" in response.headers["cache-control"]


def test_body_ceiling_refuses_before_the_handler_runs() -> None:
    """`deps.read_body` only covers two routes; the ceiling has to cover the other fifty."""
    settings = Settings.for_tests(KALKI_DB_PORT=1, KALKI_REDIS_URL="redis://127.0.0.1:1/0",
                                 KALKI_BODY_LIMIT=256)
    app = create_app(settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        declared = client.post("/api/v1/auth/login",
                               headers={"origin": settings.allowed_origins[0]},
                               content=b'{"identifier": "' + b"x" * 4096 + b'"}')
        assert declared.status_code == 413, declared.text
        assert declared.json()["error"]["code"] == "payload_too_large"
        # A lying Content-Length: the declared check passes, the counted one does not.
        lying = client.post("/api/v1/auth/login", headers={"origin": settings.allowed_origins[0],
                                                           "content-length": "8"},
                            content=b'{"identifier": "' + b"y" * 4096 + b'"}')
        assert lying.status_code in {400, 413}, lying.text
        assert lying.json()["error"]["code"] in {"payload_too_large", "invalid_body"}


def _secret_shaped(text: str) -> bool:
    lowered = text.lower()
    tells = ("password", "secret", "dsn", "mysql+", "aiomysql", "Traceback", "SELECT ", "token=",
             "authorization", "cookie")
    return any(tell in lowered for tell in tells)
