from datetime import date, datetime
from typing import Optional, Union
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
UTC = ZoneInfo("UTC")


def now_utc() -> datetime:
    """Return the current naive UTC datetime for SQLAlchemy DateTime columns and comparisons."""
    return datetime.now(UTC).replace(tzinfo=None)


def now_ist(aware: bool = False) -> datetime:
    """Return the current datetime in IST (Asia/Kolkata).

    Returns a naive IST datetime by default, or an aware IST datetime when ``aware=True``.
    """
    current = datetime.now(IST)
    return current if aware else current.replace(tzinfo=None)


def to_ist(dt: Optional[Union[datetime, date]]) -> Optional[Union[datetime, date]]:
    """Convert a UTC (or timezone-aware) datetime to IST (Asia/Kolkata)."""
    if not dt or not isinstance(dt, datetime):
        return dt
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(IST)


utc_to_ist = to_ist


def format_datetime_ist(
    dt: Optional[Union[datetime, date]], format_str: str = "%d %b %Y, %H:%M"
) -> str:
    """Format a datetime in IST with 24-hour time representation."""
    if not dt:
        return ""
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        ist_dt = dt.astimezone(IST)
    else:
        ist_dt = dt
    # Automatically map any legacy 12-hour format tokens to 24-hour format
    fmt = format_str.replace("%I:%M %p", "%H:%M").replace("%I:%M", "%H:%M")
    return ist_dt.strftime(fmt)
