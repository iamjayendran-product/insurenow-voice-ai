"""What "today" means. The server may run in UTC, but callers are in India: between midnight and
5:30 am IST the UTC date is still yesterday, which would make "today" wrong. Use the caller's zone."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone, tzinfo

DEFAULT_TIMEZONE = "Asia/Kolkata"
_IST = timezone(timedelta(hours=5, minutes=30), "IST")


def _zone(name: str) -> tzinfo:
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - no tz database in a slim image, or an unknown name
        return _IST if name == DEFAULT_TIMEZONE else timezone.utc


def local_today(tz_name: str = DEFAULT_TIMEZONE) -> date:
    return datetime.now(_zone(tz_name)).date()
