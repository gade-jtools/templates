"""Working-time arithmetic, Monday to Friday 09:00-17:00 UTC."""
import datetime as dt

from kernel.worktime import Calendar

CAL = Calendar.from_config({"days": [0, 1, 2, 3, 4], "start": "09:00", "end": "17:00", "tz": "UTC"})
UTC = dt.timezone.utc


def at(day: int, h: int, m: int = 0) -> dt.datetime:
    return dt.datetime(2026, 12, day, h, m, tzinfo=UTC)   # 14 Dec 2026 is a Monday


def test_within_one_day():
    assert CAL.add(at(14, 10), 240) == at(14, 14)          # urgent: 4 working hours


def test_rolls_into_the_next_morning():
    assert CAL.add(at(14, 15), 240) == at(15, 11)


def test_starts_counting_at_opening_time():
    assert CAL.add(at(14, 7), 60) == at(14, 10)


def test_skips_the_weekend():
    assert CAL.add(at(18, 16), 480) == at(21, 16)          # Fri 16:00 + 1 working day = Mon 16:00


def test_three_working_days():
    assert CAL.add(at(14, 9), 1440) == at(16, 17)


def test_between_and_subtract_agree_with_add():
    start = at(17, 13, 30)
    end = CAL.add(start, 1000)
    assert CAL.between(start, end) == 1000
    assert CAL.subtract(end, 1000) == start or CAL.between(CAL.subtract(end, 1000), end) == 1000


def test_subtract_across_a_weekend():
    assert CAL.subtract(at(21, 10), 120) == at(18, 16)     # Mon 10:00 - 2h = Fri 16:00
