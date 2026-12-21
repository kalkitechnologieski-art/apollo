"""Shared request/response models.

Every model forbids unknown fields: a silent typo in a tenant-facing write is how data ends up
somewhere nobody will ever read it again.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ORG8_PATTERN = r"^[a-z0-9]{8}$"
UUID_PATTERN = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"

# The address shape, declared once. These models used `EmailStr`, which pulls in a validator package
# the service has never declared in `requirements.txt` — so an image built from this file 500s at
# import time on every schema that touched it, and the only thing the extra dependency bought was
# DNS MX lookups at request time, which this gateway must never do (a request path that resolves
# third-party names is a request path an attacker can make slow). The shape below is the same one
# `routers/auth.py` re-checks after lowercasing, anchored at both ends and case-insensitive:
# anchored because pydantic's default engine *searches* an unanchored pattern, case-insensitive
# because a person types "Ravi@Company.In" and the account is the lowercase one.
EMAIL_PATTERN = r"(?i)^[a-z0-9._%+-]+@[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$"
EMAIL_MAX_LEN = 160


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True,
                              regex_engine="python-re")


class JobAccepted(ApiModel):
    """CONTRACT §4: every async op answers 202 with a job id, nothing else."""

    job_id: str = Field(pattern=ID_PATTERN)
    state: Literal["queued"] = "queued"
    status_url: str = Field(max_length=200)


class PageMeta(ApiModel):
    limit: int = Field(ge=1, le=500)
    offset: int = Field(ge=0, le=1_000_000)
    total: int = Field(ge=0)


class ErrorBody(ApiModel):
    code: str
    message: str
    request_id: str = Field(pattern=r"^[0-9a-f]{8,32}$")
    details: dict[str, Any] | None = None


class ErrorResponse(ApiModel):
    error: ErrorBody


TapAction = Literal["crm.sync", "crm.push_lead", "campaign.email", "campaign.official", "enrich.bulk",
                    "leads.verify", "browser.session_start"]
Lane = Literal["email", "official", "manual"]


def paging(limit: int = 50, offset: int = 0) -> tuple[int, int]:
    return max(1, min(limit, 500)), max(0, offset)
