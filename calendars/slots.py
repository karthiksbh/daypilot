"""Finds free time between busy intervals. Pure functions, no I/O."""

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Interval:
    """A half-open time range [start, end) with timezone-aware datetimes."""

    start: dt.datetime
    end: dt.datetime

    def __post_init__(self) -> None:
        assert self.start.tzinfo and self.end.tzinfo, "intervals must be timezone-aware"
        assert self.start < self.end, f"empty interval {self.start} >= {self.end}"


@dataclass(frozen=True)
class WorkingHours:
    """The local hours a user may be scheduled in."""

    tz: ZoneInfo
    start: dt.time
    end: dt.time


def find_free_slots(
    busy: Iterable[Interval],
    *,
    window: Interval,
    duration: dt.timedelta,
    hours: WorkingHours,
    buffer: dt.timedelta = dt.timedelta(minutes=10),
    limit: int = 5,
) -> list[Interval]:
    """Returns the earliest free slots of `duration` inside working hours.

    Busy intervals are padded by `buffer` on both sides so back-to-back meetings
    keep a gap. Slots start on 15-minute boundaries.

    Args:
        busy: Existing events; they may overlap and arrive in any order.
        window: The range to search.
        duration: Length of each slot.
        hours: Working hours; slots never cross the start or end of a workday.
        buffer: Gap kept before and after every busy interval.
        limit: Maximum number of slots returned.

    Returns:
        Up to `limit` non-overlapping slots, earliest first.
    """
    blocked = _merge([Interval(b.start - buffer, b.end + buffer) for b in busy])
    slots: list[Interval] = []
    for day in _workdays(window, hours):
        cursor = _round_up(day.start)
        for block in [*blocked, Interval(day.end, day.end + dt.timedelta(minutes=1))]:
            if block.end <= cursor:
                continue
            while cursor + duration <= min(block.start, day.end):
                slots.append(Interval(cursor, cursor + duration))
                if len(slots) == limit:
                    return slots
                cursor = cursor + duration
            cursor = max(cursor, _round_up(block.end))
            if cursor >= day.end:
                break
    return slots


def _workdays(window: Interval, hours: WorkingHours) -> list[Interval]:
    """Splits `window` into one working-hours interval per local day."""
    days = []
    local_day = window.start.astimezone(hours.tz).date()
    last_day = window.end.astimezone(hours.tz).date()
    while local_day <= last_day:
        start = dt.datetime.combine(local_day, hours.start, hours.tz)
        end = dt.datetime.combine(local_day, hours.end, hours.tz)
        start, end = max(start, window.start), min(end, window.end)
        if start < end:
            days.append(Interval(start, end))
        local_day += dt.timedelta(days=1)
    return days


def _merge(intervals: list[Interval]) -> list[Interval]:
    """Merges overlapping intervals and sorts them by start."""
    merged: list[Interval] = []
    for iv in sorted(intervals, key=lambda i: i.start):
        if merged and iv.start <= merged[-1].end:
            merged[-1] = Interval(merged[-1].start, max(merged[-1].end, iv.end))
        else:
            merged.append(iv)
    return merged


def _round_up(t: dt.datetime, step: int = 15) -> dt.datetime:
    """Rounds `t` up to the next `step`-minute boundary."""
    partial = t.second or t.microsecond
    t = t.replace(second=0, microsecond=0) + dt.timedelta(minutes=1 if partial else 0)
    return t + dt.timedelta(minutes=(-t.minute) % step)
