"""Translate timestamps into dates in the listener’s calendar."""
import datetime as dt
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def zone(name):
    try:
        return ZoneInfo(name) if name else None
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return None


def day_at(timestamp, timezone):
    return dt.datetime.fromtimestamp(timestamp, zone(timezone)).date().isoformat()
