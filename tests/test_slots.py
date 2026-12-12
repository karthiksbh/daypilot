import datetime as dt

from calendars.slots import Interval, WorkingHours, find_free_slots
from tests.conftest import IST

HOURS = WorkingHours(IST, dt.time(9, 0), dt.time(18, 0))


def at(day: int, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime(2026, 12, day, hour, minute, tzinfo=IST)


def test_skips_busy_time_with_buffer() -> None:
    busy = [Interval(at(1, 9), at(1, 10)), Interval(at(1, 11), at(1, 12))]
    slots = find_free_slots(
        busy, window=Interval(at(1, 0), at(1, 23)), duration=dt.timedelta(minutes=45), hours=HOURS
    )
    # 10:00 + 10 min buffer rounds up to 10:15; 10:15-11:00 would end inside the next buffer.
    assert slots[0] == Interval(at(1, 12, 15), at(1, 13, 0))


def test_overlapping_busy_intervals_merge() -> None:
    busy = [Interval(at(1, 9), at(1, 12)), Interval(at(1, 10), at(1, 11))]
    slots = find_free_slots(
        busy, window=Interval(at(1, 9), at(1, 18)), duration=dt.timedelta(hours=1), hours=HOURS
    )
    assert slots[0].start == at(1, 12, 15)


def test_never_crosses_end_of_workday_and_continues_next_day() -> None:
    busy = [Interval(at(1, 9), at(1, 17, 30))]
    slots = find_free_slots(
        busy,
        window=Interval(at(1, 9), at(2, 18)),
        duration=dt.timedelta(hours=1),
        hours=HOURS,
        limit=1,
    )
    assert slots == [Interval(at(2, 9), at(2, 10))]


def test_window_starting_mid_day_rounds_to_quarter_hour() -> None:
    slots = find_free_slots(
        [], window=Interval(at(1, 13, 7), at(1, 18)), duration=dt.timedelta(minutes=30), hours=HOURS
    )
    assert slots[0].start == at(1, 13, 15)
