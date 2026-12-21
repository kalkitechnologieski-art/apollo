"""Time, the way this business actually runs.

Two facts drive this module:

* The owner is in India and the caps are *his* caps. IST is UTC+5:30 with no
  daylight saving, so a fixed offset is exact — and using a tz database lookup that
  can fail inside a slim container would be a worse dependency than a constant.
* Day boundaries must be IST, not UTC. A "100 per day" cap that rolls at 18:30 IST
  silently permits 200 sends across one working day and starves the next. Every cap
  key in ``redis_keys`` is derived from ``ist_day()`` for exactly that reason.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass
from typing import Final

#: CONTRACT §8.2: WhatsApp/cold outreach runs 09:00-23:00 IST. A lead contacted at
#: 07:40 is a complaint, and on a number pool it is also a quality downgrade.
SEND_WINDOW_START_HOUR: Final[int] = 9
SEND_WINDOW_END_HOUR: Final[int] = 23

IST_OFFSET_SECONDS: Final[int] = 5 * 3600 + 30 * 60
IST: Final[_dt.timezone] = _dt.timezone(_dt.timedelta(seconds=IST_OFFSET_SECONDS), "IST")

SECONDS_PER_DAY: Final[int] = 86400
#: Redis TTLs for day-scoped keys: 25 h. Twenty-four would be enough if our clock
#: were perfect; a container whose clock jumps a minute at an NTP step must not be
#: able to reopen a spent quota.
DAY_CAP_TTL_SECONDS: Final[int] = 90000


def now_ist(when: _dt.datetime | None = None) -> _dt.datetime:
    """Wall-clock IST, always timezone-aware."""
    if when is None:
        return _dt.datetime.now(tz=IST)
    if when.tzinfo is None:
        return when.replace(tzinfo=_dt.timezone.utc).astimezone(IST)
    return when.astimezone(IST)


def ist_date(when: _dt.datetime | None = None) -> _dt.date:
    return now_ist(when).date()


def ist_day(when: _dt.datetime | None = None) -> str:
    """``YYYY-MM-DD`` in IST — the canonical day key."""
    return now_ist(when).strftime("%Y-%m-%d")


def ist_day_compact(when: _dt.datetime | None = None) -> str:
    """``YYYYMMDD`` — for idempotency keys where a dash would be ambiguous."""
    return now_ist(when).strftime("%Y%m%d")


def ist_month(when: _dt.datetime | None = None) -> str:
    """``YYYY-MM`` — the archive partition (CONTRACT §2 ``dt=``)."""
    return now_ist(when).strftime("%Y-%m")


def ist_hour(when: _dt.datetime | None = None) -> int:
    return now_ist(when).hour


def hour_key(when: _dt.datetime | None = None) -> str:
    """``YYYYMMDDHH`` for the per-hour cap (<=2/hour per CONTRACT §8.2)."""
    return now_ist(when).strftime("%Y%m%d%H")


def seconds_until_ist_midnight(when: _dt.datetime | None = None) -> int:
    local = now_ist(when)
    nxt = _dt.datetime.combine(local.date() + _dt.timedelta(days=1), _dt.time.min, tzinfo=IST)
    return max(1, int((nxt - local).total_seconds()))


@dataclass(frozen=True, slots=True)
class WindowState:
    inside: bool
    reason: str
    seconds_to_open: int
    now_hour: int

    def as_dict(self) -> dict[str, int | bool | str]:
        return {
            "inside": self.inside,
            "reason": self.reason,
            "seconds_to_open": self.seconds_to_open,
            "hour_ist": self.now_hour,
        }


def send_window(when: _dt.datetime | None = None) -> WindowState:
    """Is 09:00-23:00 IST open right now?

    The end bound is exclusive: 23:00:00 is already too late, because a message
    "queued at 22:59" lands on a screen at 23:01. This is the reading the owner
    stated, and it is the one that keeps a boundary minute from becoming a complaint.
    """
    local = now_ist(when)
    hour = local.hour
    if hour < SEND_WINDOW_START_HOUR:
        opening = local.replace(hour=SEND_WINDOW_START_HOUR, minute=0, second=0, microsecond=0)
        return WindowState(
            inside=False,
            reason="before_window",
            seconds_to_open=int((opening - local).total_seconds()),
            now_hour=hour,
        )
    if hour >= SEND_WINDOW_END_HOUR:
        tomorrow = (local + _dt.timedelta(days=1)).replace(
            hour=SEND_WINDOW_START_HOUR, minute=0, second=0, microsecond=0
        )
        return WindowState(
            inside=False,
            reason="after_window",
            seconds_to_open=int((tomorrow - local).total_seconds()),
            now_hour=hour,
        )
    return WindowState(inside=True, reason="", seconds_to_open=0, now_hour=hour)


def remaining_window_seconds(when: _dt.datetime | None = None) -> int:
    """Seconds left in today's window — a job uses this to size a batch it can finish."""
    local = now_ist(when)
    if not send_window(local).inside:
        return 0
    closing = local.replace(hour=SEND_WINDOW_END_HOUR, minute=0, second=0, microsecond=0)
    return max(0, int((closing - local).total_seconds()))


def day_bounds(when: _dt.datetime | None = None) -> tuple[_dt.datetime, _dt.datetime]:
    local = now_ist(when)
    start = _dt.datetime.combine(local.date(), _dt.time.min, tzinfo=IST)
    return start, start + _dt.timedelta(days=1)


def is_month_end(when: _dt.datetime | None = None) -> bool:
    local = now_ist(when)
    return (local + _dt.timedelta(days=1)).day == 1
