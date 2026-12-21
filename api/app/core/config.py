"""Boot-time configuration.

All-or-nothing: a half-configured control plane is worse than a crashed one, because it
serves traffic with the wrong secrets. `Settings.load()` therefore raises `ConfigError`
whose message is *only* the name of the missing/invalid variable — never a value, never a
concatenation of the env, never a hint about what the value should have looked like.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Mapping, Sequence
from urllib.parse import urlsplit

_ORIGIN_RE = re.compile(r"^https://[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+(:\d{1,5})?$")
# An identifier, not a fragment of SQL: no quote, no space, no backtick, no semicolon, no comment
# marker. The underscore is legal and required — every schema in this deployment is named with one
# (`kalki_control`, `kalki_t_<org8>`), so the previous form rejected the only value the check below
# then demanded, and `Settings.load` could never succeed for any host at all.
_SCHEMA_LABEL_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")


class ConfigError(RuntimeError):
    """Carries env variable *names* only. Do not attach causes or values to it."""

    def __init__(self, names: Sequence[str]) -> None:
        self.names: tuple[str, ...] = tuple(sorted(set(names)))
        super().__init__(", ".join(self.names))


def _secret(env: Mapping[str, str], name: str, problems: list[str], *, min_len: int = 32) -> str:
    value = env.get(name, "")
    if len(value) < min_len:
        problems.append(name)
        return ""
    # Control characters in a secret mean a copy/paste through a YAML or .env layer ate
    # part of it. That produces a "working" key that silently differs per environment.
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        problems.append(name)
        return ""
    return value


def _plain(env: Mapping[str, str], name: str, problems: list[str], *, max_len: int = 255) -> str:
    value = env.get(name, "").strip()
    if not value or len(value) > max_len:
        problems.append(name)
        return ""
    return value


def _port(env: Mapping[str, str], name: str, problems: list[str], default: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        problems.append(name)
        return default
    if not 1 <= value <= 65535:
        problems.append(name)
        return default
    return value


def _posnum(env: Mapping[str, str], name: str, problems: list[str], default: float, *, integer: bool = False,
            maximum: float = 86_400):
    raw = env.get(name, "").strip()
    if not raw:
        return int(default) if integer else default
    try:
        value = float(raw)
    except ValueError:
        problems.append(name)
        return int(default) if integer else default
    if not value > 0 or value > maximum:
        problems.append(name)
        return int(default) if integer else default
    return int(value) if integer else value


@dataclass(frozen=True)
class Settings:
    env: str
    jwt_secret: str
    envelope_key: str
    capability_secret: str
    webhook_secret: str
    tenant_db_secret: str
    db_host: str
    db_port: int
    db_user: str
    db_password: str
    db_name: str
    provision_user: str
    provision_password: str
    tenant_db_host: str
    tenant_db_port: int
    redis_url: str
    allowed_origins: tuple[str, ...]
    cookie_secure: bool
    insecure_cookie_reason: str
    control_pool_min: int
    control_pool_max: int
    tenant_pool_max: int
    tenant_pool_idle_s: float
    tenant_reaper_s: float
    access_ttl_s: int
    refresh_ttl_s: int
    impersonation_ttl_s: int
    auth_ip_per_min: int
    auth_account_per_15min: int
    org_per_min: int
    lockout_base_s: int
    lockout_max_s: int
    request_body_limit: int
    bulk_body_limit: int
    sse_heartbeat_s: float
    sse_max_seconds: float
    pwned_file: str
    provision_dir: str
    pin_db: str
    #: Platform CRM endpoint (CONTRACT §7: one EspoCRM for the deployment). Empty means the CRM lane
    #: is not configured here, which the API says out loud instead of failing every call with a 409
    #: that reads like the tenant misconfigured something.
    crm_base_url: str
    #: White-label messaging connector (adapter: services/connect_zernio.py). An empty key means the
    #: lane is off and `/connect/{capability}/start` answers 501, exactly as before the adapter
    #: existed; the base is the API root (`https://…/v2`), never an origin with a query.
    zernio_api_key: str
    zernio_api_base: str
    smtp: SmtpSettings | None
    cold_email_per_day: int
    whatsapp_per_day: int
    whatsapp_per_hour: int
    whatsapp_min_gap_s: int
    send_window: tuple[int, int]

    # --- cookie names (CONTRACT §3; not negotiable) -------------------------------
    COOKIE_ACCESS: str = field(default="__Host-kalki_at", init=False, repr=False, compare=False)
    COOKIE_REFRESH: str = field(default="__Host-kalki_rt", init=False, repr=False, compare=False)
    COOKIE_CSRF: str = field(default="__Host-kalki_csrf", init=False, repr=False, compare=False)

    def __repr__(self) -> str:  # never a secret, ever
        return f"<Settings env={self.env} origins={len(self.allowed_origins)} db={self.db_name}>"

    __str__ = __repr__

    def safe_dump(self) -> dict[str, object]:
        """What /ops/health is allowed to say."""
        return {
            "env": self.env,
            "cookie_names": [self.COOKIE_ACCESS, self.COOKIE_REFRESH, self.COOKIE_CSRF],
            "cookie_secure": self.cookie_secure,
            "origins": list(self.allowed_origins),
            "access_ttl_s": self.access_ttl_s,
            "refresh_ttl_s": self.refresh_ttl_s,
            "impersonation_ttl_s": self.impersonation_ttl_s,
            "tenant_pool_max": self.tenant_pool_max,
            "limits": {
                "auth_ip_per_min": self.auth_ip_per_min,
                "auth_account_per_15min": self.auth_account_per_15min,
                "org_per_min": self.org_per_min,
                "cold_email_per_day": self.cold_email_per_day,
                "whatsapp_per_day": self.whatsapp_per_day,
            },
        }

    @classmethod
    def load(cls, source: Mapping[str, str] | None = None) -> "Settings":
        env: Mapping[str, str] = os.environ if source is None else source
        problems: list[str] = []

        jwt_secret = _secret(env, "KALKI_JWT_SECRET", problems)
        envelope_key = _secret_key(env, "KALKI_ENVELOPE_KEY", problems)
        capability_secret = _secret(env, "KALKI_CAPABILITY_SECRET", problems)
        webhook_secret = _secret(env, "KALKI_WEBHOOK_SECRET", problems)
        tenant_db_secret = _secret(env, "KALKI_TENANT_DB_SECRET", problems)

        db_host = _plain(env, "KALKI_DB_HOST", problems)
        db_password = _secret(env, "KALKI_DB_PASSWORD", problems, min_len=8)
        db_user = env.get("KALKI_DB_USER", "").strip() or "kalki_api"
        if db_user != "kalki_api":
            # The control-plane role is `kalki_api` (CONTRACT §2). Anything else means the
            # gateway is being started with a privileged account and the tenant boundary
            # stops being structural.
            problems.append("KALKI_DB_USER")
        db_name = env.get("KALKI_DB_NAME", "").strip() or "kalki_control"
        if not _SCHEMA_LABEL_RE.fullmatch(db_name) or db_name != "kalki_control":
            problems.append("KALKI_DB_NAME")
        db_port = _port(env, "KALKI_DB_PORT", problems, 3306)
        provision_user = env.get("KALKI_PROVISION_USER", "").strip()
        provision_password = env.get("KALKI_PROVISION_PASSWORD", "")
        if provision_user and provision_user == db_user:
            # DDL and traffic must not share an account: provisioning is its own grant.
            problems.append("KALKI_PROVISION_USER")
        if env.get("KALKI_ENV", "production").strip().lower() in ("production", "staging") and not provision_password:
            problems.append("KALKI_PROVISION_PASSWORD")
        tenant_db_host = env.get("KALKI_TENANT_DB_HOST", "").strip() or db_host
        tenant_db_port = _port(env, "KALKI_TENANT_DB_PORT", problems, db_port)

        redis_url = env.get("KALKI_REDIS_URL", "").strip()
        if not redis_url or len(redis_url) > 512 or not redis_url.startswith(("redis://", "rediss://", "unix://")):
            problems.append("KALKI_REDIS_URL")

        origins_raw = env.get("KALKI_ALLOWED_ORIGINS", "").strip()
        origins = tuple(o.strip().rstrip("/") for o in origins_raw.split(",") if o.strip())
        if not origins or any(not _ORIGIN_RE.fullmatch(o) for o in origins):
            # http origins are only ever legal in the local-dev escape hatch below.
            if env.get("KALKI_ENV", "production").strip().lower() != "development":
                problems.append("KALKI_ALLOWED_ORIGINS")
            origins = tuple(o for o in origins if o) or ("https://app.kalki.local",)

        identity_env = env.get("KALKI_ENV", "production").strip().lower()
        if identity_env not in {"production", "staging", "development", "test"}:
            problems.append("KALKI_ENV")

        cookie_secure = identity_env != "development"
        reason = ""
        if env.get("KALKI_ALLOW_INSECURE_COOKIES", "").strip() == "1":
            if identity_env == "production":
                problems.append("KALKI_ALLOW_INSECURE_COOKIES")
            else:
                cookie_secure = False
                reason = "KALKI_ALLOW_INSECURE_COOKIES=1 — __Host- cookies dropped to kalki_* for local http only"

        smtp = _smtp(env, problems, production=identity_env in {"production", "staging"})

        # Tunables are resolved into a dict *before* the gate below, so a malformed number is
        # still named in the refusal. Evaluating them inside `cls(...)` would append to
        # `problems` after the raise and silently boot on a default.
        opts: dict[str, object] = {
            "env": identity_env,
            "jwt_secret": jwt_secret,
            "envelope_key": envelope_key,
            "capability_secret": capability_secret,
            "webhook_secret": webhook_secret,
            "tenant_db_secret": tenant_db_secret,
            "db_host": db_host,
            "db_port": db_port,
            "db_user": db_user,
            "db_password": db_password,
            "db_name": db_name,
            "provision_user": provision_user,
            "provision_password": provision_password,
            "tenant_db_host": tenant_db_host,
            "tenant_db_port": tenant_db_port,
            "redis_url": redis_url,
            "allowed_origins": origins,
            "cookie_secure": cookie_secure,
            "insecure_cookie_reason": reason,
            "smtp": smtp,
            "pwned_file": env.get("KALKI_PWNED_FILE", "").strip() or "/srv/kalki/app/data/pwned-prefixes.txt",
            "provision_dir": env.get("KALKI_PROVISION_DIR", "").strip() or "/opt/kalki/db/provision",
            "pin_db": env.get("KALKI_PIN_DB", "").strip() or "/var/lib/kalki/geo/pins.sqlite3",
            "crm_base_url": _crm_base(env, problems),
            "zernio_api_key": env.get("KALKI_ZERNIO_API_KEY", "").strip(),
            "zernio_api_base": _connector_base(env, problems),
        }
        for key, name, default, as_int in (
            ("control_pool_min", "KALKI_CONTROL_POOL_MIN", 1, True),
            ("control_pool_max", "KALKI_CONTROL_POOL_MAX", 6, True),
            ("tenant_pool_max", "KALKI_TENANT_POOL_MAX", 8, True),
            ("tenant_pool_idle_s", "KALKI_TENANT_POOL_IDLE_S", 120, False),
            ("tenant_reaper_s", "KALKI_TENANT_REAPER_S", 30, False),
            ("access_ttl_s", "KALKI_ACCESS_TTL_S", 900, True),
            ("refresh_ttl_s", "KALKI_REFRESH_TTL_S", 604_800, True),
            ("impersonation_ttl_s", "KALKI_IMPERSONATION_TTL_S", 1800, True),
            ("auth_ip_per_min", "KALKI_AUTH_IP_PER_MIN", 10, True),
            ("auth_account_per_15min", "KALKI_AUTH_ACCOUNT_PER_15MIN", 5, True),
            ("org_per_min", "KALKI_ORG_PER_MIN", 20, True),
            ("lockout_base_s", "KALKI_LOCKOUT_BASE_S", 900, True),
            ("lockout_max_s", "KALKI_LOCKOUT_MAX_S", 3600, True),
            ("request_body_limit", "KALKI_BODY_LIMIT", 16_384, True),
            ("bulk_body_limit", "KALKI_BULK_BODY_LIMIT", 131_072, True),
            ("sse_heartbeat_s", "KALKI_SSE_HEARTBEAT_S", 15, False),
            ("sse_max_seconds", "KALKI_SSE_MAX_S", 1800, False),
            ("cold_email_per_day", "KALKI_COLD_EMAIL_PER_DAY", 100, True),
            ("whatsapp_per_day", "KALKI_WHATSAPP_PER_DAY", 10, True),
            ("whatsapp_per_hour", "KALKI_WHATSAPP_PER_HOUR", 2, True),
            ("whatsapp_min_gap_s", "KALKI_WHATSAPP_MIN_GAP_S", 1800, True),
        ):
            # The 86,400 ceiling is right for seconds-shaped tunables but NOT for the contract's
            # own 7-day refresh TTL (604800) or the 128 KB bulk body limit (131072) — capping them
            # there rejected the Config defaults themselves and refused every boot that set them.
            limit = {"refresh_ttl_s": 604_800, "bulk_body_limit": 1_000_000}.get(key, 86_400)
            opts[key] = _posnum(env, name, problems, default, integer=as_int, maximum=limit)
        start = _posnum(env, "KALKI_SEND_WINDOW_START", problems, 9, integer=True)
        end = _posnum(env, "KALKI_SEND_WINDOW_END", problems, 23, integer=True)
        if not 0 <= start < end <= 24:
            problems.extend(["KALKI_SEND_WINDOW_START", "KALKI_SEND_WINDOW_END"])
        opts["send_window"] = (start, end)

        if int(opts["access_ttl_s"]) > 3600 or int(opts["refresh_ttl_s"]) <= int(opts["access_ttl_s"]):
            # 15 min access / 7 d refresh is the CONTRACT §3 law. An access token that outlives
            # its own revocation budget, or a refresh shorter than the access it renews, means
            # somebody typed the wrong number into the deployment.
            problems.extend(["KALKI_ACCESS_TTL_S", "KALKI_REFRESH_TTL_S"])

        if problems:
            # Names only. This is the whole boot contract: refuse loudly, reveal nothing.
            raise ConfigError(problems)

        return cls(**opts)

    @classmethod
    def for_tests(cls, **over: object) -> "Settings":
        """Deterministic, obviously-throwaway settings. Never used with a real DB."""
        base: dict[str, str] = {
            "KALKI_ENV": "test",
            "KALKI_JWT_SECRET": "test-" + "a" * 40,
            "KALKI_ENVELOPE_KEY": "64" + "b" * 62,
            "KALKI_CAPABILITY_SECRET": "test-" + "c" * 40,
            "KALKI_WEBHOOK_SECRET": "test-" + "d" * 40,
            "KALKI_TENANT_DB_SECRET": "test-" + "e" * 40,
            "KALKI_DB_HOST": "127.0.0.1",
            "KALKI_DB_PASSWORD": "test-only",
            "KALKI_REDIS_URL": "redis://127.0.0.1:6379/0",
            "KALKI_ALLOWED_ORIGINS": "https://app.kalki.test",
            "KALKI_SSE_HEARTBEAT_S": "0.05",
            "KALKI_TENANT_POOL_IDLE_S": "5",
            "KALKI_TENANT_REAPER_S": "0.05",
        }
        return cls.load({**base, **{k: str(v) for k, v in over.items()}})


def _secret_key(env: Mapping[str, str], name: str, problems: list[str]) -> str:
    """The envelope key is hex (32 bytes) or a long passphrase; both hash to AES-256."""
    value = env.get(name, "")
    if len(value) < 32 or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        problems.append(name)
        return ""
    return value


def _crm_base(env: Mapping[str, str], problems: list[str]) -> str:
    """The platform CRM endpoint: an https origin with no path, or nothing at all.

    The path is refused because the client appends ``/api/v1/...`` itself — a base that already carries
    one produces ``/crm/api/v1/...`` and the resulting 404 reads as a CRM outage rather than as a
    misconfigured variable. An empty value is not a problem: it is the documented state where this
    deployment has no CRM, and ``CrmHttp`` answers that as itself.
    """
    raw = env.get("KALKI_CRM_BASE_URL", "").strip().rstrip("/")
    if not raw:
        return ""
    parts = urlsplit(raw)
    if parts.scheme != "https" or not parts.netloc or parts.path or parts.query or parts.fragment:
        problems.append("KALKI_CRM_BASE_URL")
        return ""
    return raw


def _connector_base(env: Mapping[str, str], problems: list[str]) -> str:
    """The connector API root: https, a host, and an optional path (`/v2`), never a query.

    Unlike the CRM base this one *carries* a path, because the API root is versioned (`…/v2`) and the
    adapter appends `/profiles`, `/connections` and `/accounts` to it. Blank means the default root, so
    an operator who sets only the key does not also have to remember the URL.
    """
    default = "https://api.zernio.com/v2"
    raw = env.get("KALKI_ZERNIO_API_BASE", "").strip().rstrip("/")
    if not raw:
        return default
    parts = urlsplit(raw)
    if parts.scheme != "https" or not parts.netloc or parts.query or parts.fragment or parts.username:
        problems.append("KALKI_ZERNIO_API_BASE")
        return default
    return raw


def _smtp(env: Mapping[str, str], problems: list[str], *, production: bool) -> SmtpSettings | None:
    keys = ("KALKI_SMTP_HOST", "KALKI_SMTP_PORT", "KALKI_SMTP_USER", "KALKI_SMTP_PASSWORD", "KALKI_SMTP_FROM")
    present = [k for k in keys if env.get(k, "").strip()]
    if not present:
        if production:
            # Outbound mail is how an operator learns their org was approved; an unconfigured
            # production gateway would queue requests it can never service.
            problems.extend(keys)
        return None
    if len(present) != len(keys):
        problems.extend(k for k in keys if k not in present)
        return None
    host = env["KALKI_SMTP_HOST"].strip()
    user = env["KALKI_SMTP_USER"].strip()
    password = env["KALKI_SMTP_PASSWORD"]
    sender = env["KALKI_SMTP_FROM"].strip()
    port = _port(env, "KALKI_SMTP_PORT", problems, 587)
    if not re.fullmatch(r"^[^\s@]+@[a-z0-9.-]+$", sender, re.I):
        problems.append("KALKI_SMTP_FROM")
    if len(password) < 8:
        problems.append("KALKI_SMTP_PASSWORD")
    return SmtpSettings(host=host, port=port, user=user, password=password, sender=sender)


@dataclass(frozen=True)
class SmtpSettings:
    host: str
    port: int
    user: str
    password: str
    sender: str

    def __repr__(self) -> str:
        return f"<SmtpSettings host={self.host} port={self.port} user={self.user}>"

    __str__ = __repr__
