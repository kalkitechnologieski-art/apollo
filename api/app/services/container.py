"""The service container. Routers reach everything through `request.app.state.svc`.

Built once at lifespan start (real) or per-test (fakes). Holding it in one object is what lets a
negative security test swap the whole persistence layer for dicts and still exercise the real
routing, cookie, CSRF, tenancy and tap code paths — which is the only way those proofs mean
anything.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from app.core.audit import AuditWriter
from app.core.config import Settings
from app.core.ratelimit import RateLimiter
from app.core.security import BreachList, Envelope, TokenService
from app.core.tenancy import TenantAccess, Tenancy
from app.services.ports import (ArqGateway, ControlRepo, CrmClient, Dedupe, Idempotency, JobStore, Mailer,
                                PinIndex, Provisioner, PubSub)
from app.services.credentials import CredentialVault
from app.services.session_service import SessionService
from app.services.taps import CapabilityEngine


@dataclass
class Services:
    settings: Settings
    control: ControlRepo
    tenants: TenantAccess
    tokens: TokenService
    envelope: Envelope
    tenancy: Tenancy
    limiter: RateLimiter
    audit: AuditWriter
    breach: BreachList
    mailer: Mailer
    provisioner: Provisioner
    arq: ArqGateway
    jobs: JobStore
    dedupe: Dedupe
    idempotency: Idempotency
    pubsub: PubSub
    pins: PinIndex
    crm: CrmClient
    sessions: SessionService
    vault: CredentialVault
    caps: CapabilityEngine
    # org uuid -> schema label. A function, not a table: the label is derived, so it can never
    # disagree with the id and a caller cannot hand in a label it made up.
    org8_for: Callable[[str], str]
    started: bool = False
    started_at: float = 0.0
    extras: dict[str, Any] = field(default_factory=dict)
