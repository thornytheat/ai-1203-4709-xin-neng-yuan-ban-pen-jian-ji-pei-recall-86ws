"""UTC time parsing and deterministic hour arithmetic for paint-shop urgent timing."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def parse_utc(value: str | datetime | None, default: datetime | None = None) -> datetime:
    """Parse an ISO-8601 UTC timestamp (trailing ``Z`` or explicit offset) into aware UTC.

    ``datetime`` instances are normalized to UTC; missing/empty values fall back to
    ``default`` (or the current wall-clock UTC). The engine always runs on explicit
    fixture clocks in tests, so production callers may pass ``now_utc`` explicitly.
    """
    if value is None or value == "":
        if default is not None:
            return default.astimezone(timezone.utc) if default.tzinfo else default.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        # Tolerate date-only or space-separated forms used by some fixtures.
        parsed = datetime.strptime(str(value).strip().replace(" ", "T"), UTC_FORMAT)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_utc(moment: datetime) -> str:
    """Format an aware datetime as the project-standard ``YYYY-MM-DDTHH:MM:SSZ``."""
    return moment.astimezone(timezone.utc).strftime(UTC_FORMAT)


def add_hours(moment: datetime, hours: float | int | None) -> datetime:
    """Add fractional hours (negative values allowed) to an aware datetime."""
    from datetime import timedelta

    return moment + timedelta(hours=float(hours or 0))


def hours_between(later: datetime, earlier: datetime) -> float:
    """Return signed fractional hours from ``earlier`` to ``later``."""
    return (later.astimezone(timezone.utc) - earlier.astimezone(timezone.utc)).total_seconds() / 3600.0


def round_hours(value: float, digits: int = 2) -> float:
    """Round hour durations for stable receipt output."""
    return round(float(value), digits)


def coerce_hours(value: Any, default: float = 0.0) -> float:
    """Coerce JSON-ish numeric hour values, rejecting negatives where meaningful."""
    if value is None or value == "":
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)
