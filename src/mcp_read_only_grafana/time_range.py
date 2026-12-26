"""Convert Grafana-style relative times for APIs that only accept absolute ones."""

import re
import time
from datetime import UTC, datetime
from typing import Literal

_NS_PER_SECOND = 1_000_000_000
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_RELATIVE_TIME = re.compile(r"now((?:[+-]\d+[smhdw])*)")
_OFFSET = re.compile(r"([+-]\d+)([smhdw])")


def current_time_ns() -> int:
    """Return the current Unix time in nanoseconds."""
    return time.time_ns()


def is_relative_time(value: str) -> bool:
    """Tell whether a time counts from now, as "now-1h" does."""
    return value.strip().startswith("now")


def _relative_to_ns(value: str, now_ns: int) -> int | None:
    """Resolve "now"/"now-1h" to Unix nanoseconds; None for absolute times."""
    if not is_relative_time(value):
        return None
    match = _RELATIVE_TIME.fullmatch(value.strip())
    if match is None:
        raise ValueError(
            f"Unsupported relative time '{value}'. Use 'now' with offsets in "
            "s, m, h, d or w (e.g. 'now-1h'), or an RFC3339 timestamp."
        )
    offset = sum(
        int(amount) * _UNIT_SECONDS[unit]
        for amount, unit in _OFFSET.findall(match.group(1))
    )
    return now_ns + offset * _NS_PER_SECOND


def to_prometheus_time(value: str, now_ns: int) -> str:
    """Return a Prometheus timestamp: Unix seconds, or the absolute input."""
    resolved = _relative_to_ns(value, now_ns)
    if resolved is None:
        return value.strip()
    seconds, remainder = divmod(resolved, _NS_PER_SECOND)
    return f"{seconds}.{remainder // 1_000_000:03d}"


def to_loki_time(value: str, now_ns: int) -> str:
    """Return a Loki timestamp: Unix nanoseconds, or the absolute input."""
    resolved = _relative_to_ns(value, now_ns)
    return value.strip() if resolved is None else str(resolved)


def _to_ns(value: str, now_ns: int) -> int:
    """Resolve a relative time, RFC3339, or Unix seconds or milliseconds."""
    resolved = _relative_to_ns(value, now_ns)
    if resolved is not None:
        return resolved
    text = value.strip()
    number = int(text) if re.fullmatch(r"[0-9]+", text) else None
    # Larger numbers are microseconds or nanoseconds, which nothing here expects.
    if number is not None and number < 10**14:
        # As seconds, 10**11 is the year 5138; as milliseconds, it is 1973.
        return number * (_NS_PER_SECOND if number < 10**11 else 1_000_000)
    try:
        if number is not None:
            raise ValueError
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(
            f"Unsupported time '{value}'. Use a relative time such as 'now-1h', "
            "an RFC3339 timestamp, or Unix seconds or milliseconds."
        ) from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int(moment.timestamp() * 1000) * 1_000_000


def to_unix_range(
    time_from: str | None, time_to: str | None, now_ns: int, unit: Literal["s", "ms"]
) -> dict[str, int]:
    """Return Grafana's "from" and "to" as whole numbers; empty without a range.

    Grafana ignores the range unless both are positive integers, so a missing
    end becomes now and a missing start 1.
    """
    if not time_from and not time_to:
        return {}
    size = _NS_PER_SECOND if unit == "s" else 1_000_000
    start = _to_ns(time_from, now_ns) // size if time_from else 1
    # Rounded up, so that the last moment is still inside.
    end = -(-_to_ns(time_to or "now", now_ns) // size)
    return {"from": max(start, 1), "to": max(end, 1)}
