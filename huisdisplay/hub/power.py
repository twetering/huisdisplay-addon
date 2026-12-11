"""When a display on battery should wake up next.

Every wake costs wifi (~1-2 s at ~100 mA) and, if the screen changed, an e-paper
refresh. So a battery display only wakes when there is something worth showing:

  night     22:00 until 06:00 (weekdays) / 07:00 (weekend): sleeps through
  trains    weekdays, from 30 min before the first of your trains (announce_trains)
            until just after the last: every `battery_train_interval` min (default 5)
  rain      rain expected within 2 hours: every 15 min
  football  your team is playing: every 5 min (goal flashes)
  moments   timed audio moments (moments.py): wakes just after each one
  otherwise every `battery_interval` min (default 30), on the clock (:00, :30)

A button press always wakes the display immediately; the schedule only covers the
timed wakes. After 10 minutes without a press a battery display returns to 'Nu',
the page that leads with what matters at that time of day.

The hub also guards against a display that thinks it is on USB while its battery
keeps draining (firmware <= 0.1.6 after unplugging from a computer): it then answers
X-Power-Mode: battery, which makes the display sleep anyway.
"""

from __future__ import annotations

import datetime as dt
import time
from collections import deque

from .config import settings

HOME_AFTER_S = 600     # battery: back to 'Nu' after this long without a press
DRAIN_POINTS = 3       # "USB" but the battery fell this many percent ...
DRAIN_WINDOW_S = 1200  # ... within this many seconds: it is really on battery


def _morning_wake(d: dt.date) -> dt.time:
    return dt.time(6, 0) if d.weekday() < 5 else dt.time(7, 0)


def train_window(d: dt.date, tz) -> tuple[dt.datetime, dt.datetime] | None:
    """Weekday window around your trains, or None (weekend / no trains to watch)."""
    if d.weekday() >= 5 or not settings.announce_delays:
        return None
    from .audio import watched_times
    times = sorted(watched_times())
    if not times:
        first, last = dt.time(7, 0), dt.time(9, 0)
    else:
        first, last = (dt.time(*map(int, hm.split(":"))) for hm in (times[0], times[-1]))
    start = dt.datetime.combine(d, first, tz) - dt.timedelta(minutes=30)
    end = dt.datetime.combine(d, last, tz) + dt.timedelta(minutes=5)
    return start, end


def battery_wait(t: dt.datetime, raining: bool = False) -> int:
    """Seconds until the next timed wake for a display on battery."""
    from . import moments
    win = train_window(t.date(), t.tzinfo)
    due = moments.next_due(t)
    secs = _wait(t, raining, win, moments.live_match())
    if due and due + dt.timedelta(seconds=5) < t + dt.timedelta(seconds=secs):
        secs = max(60, int((due - t).total_seconds()) + 5)  # be awake for the moment
    return secs


def _wait(t: dt.datetime, raining: bool, win, football: bool) -> int:
    if win and win[0] <= t < win[1]:
        step = max(2, settings.battery_train_interval) * 60
    elif t.hour >= 22 or t.time() < _morning_wake(t.date()):  # night
        day = t.date() + dt.timedelta(days=1) if t.hour >= 22 else t.date()
        target = dt.datetime.combine(day, _morning_wake(day), t.tzinfo)
        nwin = train_window(day, t.tzinfo)
        if nwin and nwin[0] < target:
            target = nwin[0]
        return max(60, int((target - t).total_seconds()))
    else:
        step = 300 if football else 900 if raining else max(10, settings.battery_interval) * 60
    # next multiple of `step` on the clock (+5 s so the hub already has fresh data)
    since_midnight = t.hour * 3600 + t.minute * 60 + t.second
    secs = step - since_midnight % step + 5
    nxt = t + dt.timedelta(seconds=secs)
    if win and t < win[0] < nxt:  # don't sleep past the start of the train window
        secs = int((win[0] - t).total_seconds()) + 5
    if nxt.hour >= 22 and t.hour < 22:  # the last wake of the evening is at 22:00
        secs = int((t.replace(hour=22, minute=0, second=5, microsecond=0) - t).total_seconds())
    return max(60, secs)


def parse_detail(detail: str) -> dict:
    """'chrg=0 full=1 host=0 mv=3825' -> {'chrg': 0, 'full': 1, 'host': 0, 'mv': 3825}."""
    out = {}
    for part in detail.split():
        k, _, v = part.partition("=")
        if v.lstrip("-").isdigit():
            out[k] = int(v)
    return out


def detail_power(detail: str) -> bool | None:
    """External power according to the raw pins (firmware >= 0.1.7), or None if unknown.

    The FULL pin reads 'complete' on battery too (seen at 3.8 V, 66 %, unplugged), so it
    only counts when the cell is really full (>= 4.1 V)."""
    d = parse_detail(detail)
    if "host" not in d:
        return None
    if d.get("chrg") or d.get("host"):
        return True
    return bool(d.get("full")) and d.get("mv", 0) >= 4100


class DrainGuard:
    """Notices 'USB' reports while the battery is clearly draining."""

    def __init__(self):
        self.hist: deque = deque(maxlen=200)  # (time, percent) while the display says USB
        self.suspect = False

    def update(self, says_usb: bool, pct: int | None, charger_active: bool) -> bool:
        """Returns True when the display should be treated as running on battery."""
        if not says_usb:
            self.hist.clear()
            self.suspect = False
            return True
        if charger_active or pct is None:
            self.hist.clear()
            self.suspect = False
            return False
        now = time.time()
        self.hist.append((now, pct))
        while self.hist and now - self.hist[0][0] > DRAIN_WINDOW_S * 3:
            self.hist.popleft()
        old = [p for ts, p in self.hist if now - ts >= DRAIN_WINDOW_S]
        if old and max(old) - pct >= DRAIN_POINTS:
            self.suspect = True
        elif self.hist and pct > min(p for _, p in self.hist) + 1:  # charging after all
            self.suspect = False
        return self.suspect
