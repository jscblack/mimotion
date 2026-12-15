from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def get_beijing_time() -> datetime:
    """Return current datetime in Asia/Shanghai timezone."""
    return datetime.now(SHANGHAI_TZ)


def format_now(dt: datetime | None = None) -> str:
    """Format a datetime (defaulting to current Beijing time) as YYYY-MM-DD HH:MM:SS."""
    target = dt.astimezone(SHANGHAI_TZ) if dt is not None else get_beijing_time()
    return target.strftime("%Y-%m-%d %H:%M:%S")


def get_beijing_date_str(dt: datetime | None = None) -> str:
    """Return YYYY-MM-DD date string in Asia/Shanghai timezone."""
    target = dt.astimezone(SHANGHAI_TZ) if dt is not None else get_beijing_time()
    return target.strftime("%Y-%m-%d")


def get_timestamp_ms(dt: datetime | None = None) -> str:
    """Return millisecond epoch timestamp string in Asia/Shanghai timezone."""
    target = dt.astimezone(SHANGHAI_TZ) if dt is not None else get_beijing_time()
    return "%.0f" % (target.timestamp() * 1000)
