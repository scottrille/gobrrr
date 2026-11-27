from datetime import date

import pytest

from gobrrr import almanac


@pytest.mark.parametrize(
    ("day", "phase"),
    [
        (date(2024, 4, 8), "new"),  # total solar eclipse
        (date(2026, 11, 24), "full"),
        (date(2017, 8, 21), "new"),  # total solar eclipse
        (date(2025, 3, 14), "full"),  # total lunar eclipse
    ],
)
def test_moon_phase_matches_known_dates(day, phase):
    assert almanac.facts(day)["moon_phase"] == phase


def test_options_expiry():
    assert almanac.third_friday(2026, 12) == date(2026, 12, 18)
    friday = almanac.facts(date(2026, 12, 18))
    assert friday["is_opex_day"] and friday["is_opex_week"] and friday["is_triple_witching"]
    monday = almanac.facts(date(2026, 12, 14))
    assert monday["is_opex_week"] and not monday["is_opex_day"]
    assert not almanac.facts(date(2026, 11, 20))["is_triple_witching"]
    assert not almanac.facts(date(2026, 12, 21))["is_opex_week"]


def test_month_boundaries():
    assert almanac.facts(date(2024, 2, 29))["days_to_month_end"] == 0
    assert almanac.facts(date(2026, 12, 30))["days_to_month_end"] == 1
    assert almanac.facts(date(2026, 12, 31))["quarter"] == 4


def test_friday_13th():
    assert almanac.facts(date(2026, 11, 13))["is_friday_13th"]
    assert not almanac.facts(date(2026, 11, 14))["is_friday_13th"]


@pytest.mark.parametrize(
    ("day", "early"),
    [
        (date(2026, 11, 27), True),  # day after Thanksgiving
        (date(2025, 11, 28), True),
        (date(2026, 11, 26), False),  # Thanksgiving itself (closed, not short)
        (date(2026, 11, 20), False),  # an ordinary Friday in November
        (date(2026, 12, 24), True),
        (date(2026, 7, 3), True),
        (date(2027, 7, 3), False),  # a Saturday
        (date(2026, 12, 23), False),
    ],
)
def test_early_close_days(day, early):
    assert almanac.is_early_close(day) is early
