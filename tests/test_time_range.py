"""Times and histories in the forms Grafana 11.6.16 was seen to need or return."""

import pytest

from mcp_read_only_grafana.grafana_connector import _normalize_history
from mcp_read_only_grafana.time_range import to_unix_range

NOW = 1_798_290_850  # 2026-12-26T13:14:10Z
NOW_NS = NOW * 1_000_000_000 + 400_000_000


@pytest.mark.parametrize(
    "time_from",
    [
        "now-1h",
        " now-30m-30m ",
        "2026-12-26T12:14:10.400Z",
        "2026-12-26T13:14:10.400+01:00",
        "2026-12-26T12:14:10.400",
        str((NOW - 3600) * 1000 + 400),
    ],
)
def test_every_form_of_a_time_means_the_same(time_from):
    start = NOW - 3600
    assert to_unix_range(time_from, "now", NOW_NS, "ms") == {
        "from": start * 1000 + 400,
        "to": NOW * 1000 + 400,
    }
    # The history reads whole seconds only.
    assert to_unix_range(time_from, "now", NOW_NS, "s") == {
        "from": start,
        "to": NOW + 1,
    }


def test_unix_seconds_and_milliseconds_are_told_apart():
    for value in (str(NOW), f"{NOW}000"):
        assert to_unix_range(value, value, NOW_NS, "s") == {"from": NOW, "to": NOW}


def test_a_missing_end_is_filled_in():
    """Grafana ignores the range unless both ends are positive."""
    assert to_unix_range(None, None, NOW_NS, "s") == {}
    assert to_unix_range("now-10s", None, NOW_NS, "s") == {
        "from": NOW - 10,
        "to": NOW + 1,
    }
    assert to_unix_range(None, str(NOW), NOW_NS, "s") == {"from": 1, "to": NOW}
    assert to_unix_range("0", "0", NOW_NS, "s") == {"from": 1, "to": 1}


@pytest.mark.parametrize(
    "value",
    [
        *("rubbish", "now/d", "now-1y", "-5", "yesterday"),
        # Microseconds, nanoseconds, and digits that also parse as a compact date.
        *("1798290850000000", "1798290850000000000", "202612260112233"),
    ],
)
def test_an_unknown_time_is_refused(value):
    with pytest.raises(ValueError, match="Unsupported"):
        to_unix_range(value, None, NOW_NS, "s")
    with pytest.raises(ValueError, match="Unsupported"):
        to_unix_range(None, value, NOW_NS, "s")


def _history(times: list[int]) -> dict:
    return {
        "schema": {"fields": [{"name": "time"}, {"name": "text"}]},
        "data": {"values": [times, [str(time) for time in times]]},
    }


def test_history_keeps_the_newest_entries_whatever_their_order():
    first, second, third = (NOW * 1000 + step for step in (1, 2, 3))
    for times in ([first, second, third], [third, second, first]):
        kept = [time for time in times if time != first]
        result = _normalize_history(_history(times), 2)
        assert result["data"]["values"] == [kept, [str(time) for time in kept]]


def test_history_times_become_milliseconds():
    micro = _normalize_history(_history([NOW * 1_000_000]), None)
    milli = _normalize_history(_history([NOW * 1000]), None)
    assert micro["data"]["values"][0] == milli["data"]["values"][0] == [NOW * 1000]


def test_an_empty_history_stays_empty():
    assert _normalize_history(_history([]), 5)["data"]["values"] == [[], []]
