"""Convert Grafana-style relative times for APIs that only accept absolute ones."""

import re
import time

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
