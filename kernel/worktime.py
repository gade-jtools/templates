"""Working-time arithmetic for due-by clocks: only minutes inside working hours count."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Calendar:
    days: frozenset[int]          # Monday = 0
    start: dt.time
    end: dt.time
    tz: ZoneInfo

    @classmethod
    def from_config(cls, cfg: dict) -> "Calendar":
        return cls(
            days=frozenset(cfg.get("days", [0, 1, 2, 3, 4])),
            start=dt.time.fromisoformat(cfg.get("start", "09:00")),
            end=dt.time.fromisoformat(cfg.get("end", "17:00")),
            tz=ZoneInfo(cfg.get("tz", "UTC")),
        )

    def say(self, at: dt.datetime) -> str:
        """A time in words, on the tenant's clock: Thu 24 Dec 2026, 17:00 GMT."""
        t = at.astimezone(self.tz)
        return f"{t:%a} {t.day} {t:%b %Y, %H:%M %Z}"

    def _window(self, day: dt.date) -> tuple[dt.datetime, dt.datetime] | None:
        if day.weekday() not in self.days:
            return None
        return (dt.datetime.combine(day, self.start, self.tz), dt.datetime.combine(day, self.end, self.tz))

    def add(self, at: dt.datetime, minutes: int) -> dt.datetime:
        """The moment `minutes` working minutes after `at`."""
        if minutes < 0:
            return self.subtract(at, -minutes)
        t = at.astimezone(self.tz)
        left = dt.timedelta(minutes=minutes)
        day = t.date()
        for _ in range(3660):  # ten years of days: a guard, not a limit anyone reaches
            w = self._window(day)
            if w:
                begin = max(w[0], t)
                if begin < w[1]:
                    room = w[1] - begin
                    if left <= room:
                        return begin + left
                    left -= room
            day += dt.timedelta(days=1)
            t = dt.datetime.combine(day, dt.time(0), self.tz)
        raise ValueError("no working hours in the calendar")

    def subtract(self, at: dt.datetime, minutes: int) -> dt.datetime:
        """The moment `minutes` working minutes before `at`."""
        t = at.astimezone(self.tz)
        left = dt.timedelta(minutes=minutes)
        day = t.date()
        for _ in range(3660):
            w = self._window(day)
            if w:
                finish = min(w[1], t)
                if finish > w[0]:
                    room = finish - w[0]
                    if left <= room:
                        return finish - left
                    left -= room
            day -= dt.timedelta(days=1)
            t = dt.datetime.combine(day, dt.time(23, 59, 59, 999999), self.tz)
        raise ValueError("no working hours in the calendar")

    def between(self, a: dt.datetime, b: dt.datetime) -> int:
        """Working minutes from a to b (0 if b is not after a)."""
        a, b = a.astimezone(self.tz), b.astimezone(self.tz)
        if b <= a:
            return 0
        total = dt.timedelta()
        day = a.date()
        while day <= b.date():
            w = self._window(day)
            if w:
                lo, hi = max(w[0], a), min(w[1], b)
                if hi > lo:
                    total += hi - lo
            day += dt.timedelta(days=1)
        return int(total.total_seconds() // 60)
