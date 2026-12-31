"""Day totals must not fall within a day (issue #11).

The vendor's day totals flicker one 0.1 kWh step down and back up between
polls.  Every day-total sensor is ``total_increasing``, and Home Assistant's
statistics treat a drop of more than 10% as a meter reset and then count the
next reading in full, so each flicker re-added the whole day total: the
reporter's Energy dashboard showed 3.7 kWh of grid import for a day whose
Grid Input Today never read more than 0.4 kWh.

``hold_day_peaks`` is plain Python, so this file runs in CI without Home
Assistant; the coordinator wiring is pinned in ``test_coordinators_ha.py``.
"""

from __future__ import annotations

import pytest


@pytest.fixture
def daily():
    from custom_components.lumentree.coordinators import daily_coordinator

    return daily_coordinator


def _published(daily, readings: list[float], key: str = "grid_in_today") -> list[float]:
    """What the coordinator would publish for a run of polls on one day."""
    peaks: dict[str, float] = {}
    out: list[float] = []
    for reading in readings:
        data = {key: reading}
        daily.hold_day_peaks(data, peaks)
        out.append(data[key])
    return out


def _ha_statistics_sum(states: list[float]) -> float:
    """Home Assistant's total_increasing accounting, reduced to its reset rule.

    Mirrors ``reset_detected`` and the sum update in
    ``homeassistant/components/sensor/recorder.py``: a state below 90% of the
    previous one starts a new meter cycle counted from zero; anything else
    adds the difference, a small dip included.
    """
    total = 0.0
    previous = None
    for state in states:
        if previous is not None:
            total += state if state < 0.9 * previous else state - previous
        previous = state
    return total


# Grid Input Today from the reporter's history graph, one value per poll: the
# real day climbs 0.1 -> 0.4 kWh, with the dips the vendor reported on the way.
REPORTED_DAY = [0.1, 0.0, 0.1, 0.2, 0.1, 0.2, 0.1, 0.2, 0.3, 0.2, 0.3, 0.4, 0.3, 0.4, 0.3, 0.4]


def test_a_dip_in_a_day_total_is_not_published(daily):
    published = _published(daily, REPORTED_DAY)

    assert published == sorted(published), "a day total fell within the day"
    assert published[-1] == 0.4
    # The point of the fix: the Energy dashboard counts the day's real growth,
    # not the day total once more for every flicker.
    assert _ha_statistics_sum(published) == pytest.approx(0.3)
    assert _ha_statistics_sum(REPORTED_DAY) > 1.0  # what the raw readings booked


def test_every_total_increasing_day_total_is_held(daily):
    for key in daily.DAY_TOTAL_KEYS:
        assert _published(daily, [1.2, 1.1, 1.3], key) == [1.2, 1.2, 1.3], key


def test_rises_pass_through_unchanged(daily):
    assert _published(daily, [0.0, 0.1, 0.1, 0.5, 2.0]) == [0.0, 0.1, 0.1, 0.5, 2.0]


def test_a_missing_metric_stays_missing(daily):
    peaks: dict[str, float] = {}
    daily.hold_day_peaks({"pv_today": 3.0, "grid_in_today": 0.4}, peaks)

    data: dict[str, object] = {"pv_today": 2.9, "pv_series_5min_w": [1.0, 2.0]}
    daily.hold_day_peaks(data, peaks)

    # No grid reading this poll: the sensor goes unavailable rather than
    # showing a held number nobody reported.  Series and other keys untouched.
    assert data == {"pv_today": 3.0, "pv_series_5min_w": [1.0, 2.0]}


def test_an_emptied_memory_starts_a_new_day(daily):
    peaks: dict[str, float] = {}
    data = {"grid_in_today": 5.4}
    daily.hold_day_peaks(data, peaks)

    peaks.clear()  # what the coordinator does when the date changes
    data = {"grid_in_today": 0.0}
    daily.hold_day_peaks(data, peaks)

    assert data["grid_in_today"] == 0.0
