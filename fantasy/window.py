"""
Inactive-window helper for the watchdog loop.

GitHub starts scheduled runs late (often 30-100 min) and drops some, so a run that
starts inside a pre-game window keeps checking every 15 minutes until kickoff instead
of relying on one cron slot per check.

A window is the WINDOW_MIN minutes before any NFL kickoff. Kickoffs come from ESPN's
scoreboard (handles Saturday, Christmas and flexed games); if ESPN fails, a fixed
weekday table is used.

Usage:
  python window.py next <unix_ts>   exit 0 if a check at <unix_ts> is still inside a
                                    window (a kickoff is after it and within WINDOW_MIN)
  python window.py once <unix_ts>   exit 0 if <unix_ts> falls in an hour-long single-check
                                    slot (every day 5:15-6:14 AM, Tue 5:45-6:44 PM,
                                    Fri 3:15-4:14 PM CT), so an hourly dispatcher (:10)
                                    lands in each slot exactly once
  python window.py wait <unix_ts> <max_s>
                                    exit 0 and print the seconds until the next window
                                    opens, if one opens after <unix_ts> and within <max_s>;
                                    lets an hourly dispatch that lands just before a window
                                    wait for it instead of missing up to an hour of checks
  python window.py --self-test
Standard library only.
"""

import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
WINDOW_MIN = int(os.getenv("WINDOW_MIN", "100"))  # inactives post 90 min before kickoff

# Fallback kickoffs (CT) by weekday, Mon=0 ... Sun=6.
FALLBACK = {
    0: ["19:15"],
    3: ["19:15"],
    6: ["12:00", "15:05", "15:25", "19:20"],
}


def espn_kickoffs(day: datetime) -> list[datetime]:
    url = (
        "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
        f"?dates={day.strftime('%Y%m%d')}"
    )
    with urllib.request.urlopen(url, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))
    out = []
    for ev in data.get("events", []):
        d = ev.get("date", "")
        try:
            out.append(datetime.strptime(d, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc))
        except ValueError:
            continue
    return out


def fallback_kickoffs(day: datetime) -> list[datetime]:
    out = []
    for hm in FALLBACK.get(day.weekday(), []):
        h, m = map(int, hm.split(":"))
        out.append(day.replace(hour=h, minute=m, second=0, microsecond=0))
    return out


def kickoffs_around(now_ct: datetime) -> list[datetime]:
    days = {now_ct.date(), (now_ct + timedelta(minutes=WINDOW_MIN)).date()}
    ks: list[datetime] = []
    for d in days:
        day = datetime(d.year, d.month, d.day, tzinfo=CT)
        try:
            ks += espn_kickoffs(day)
        except Exception as exc:  # noqa: BLE001
            print(f"ESPN scoreboard failed ({exc}); using fallback kickoffs", file=sys.stderr)
            ks += fallback_kickoffs(day)
    return ks


def seconds_until_window(ts: float, max_s: float, kickoffs: list[datetime]) -> float | None:
    """Seconds from ts until the earliest window opening in (ts, ts + max_s], else None."""
    starts = [k.timestamp() - WINDOW_MIN * 60 for k in kickoffs]
    ahead = [s for s in starts if ts < s <= ts + max_s]
    return (min(ahead) - ts) if ahead else None


def in_window(ts: float, kickoffs: list[datetime]) -> bool:
    t = datetime.fromtimestamp(ts, timezone.utc)
    return any(t < k <= t + timedelta(minutes=WINDOW_MIN) for k in kickoffs)


# Single-check slots (CT): (weekdays, start hour, start minute). Each lasts 60 min.
ALL_DAYS = range(7)
ONCE_SLOTS = [
    (ALL_DAYS, 5, 15),  # daily morning check (6:10 AM dispatch, the scheduler's first of the day)
    ((1,), 17, 45),     # Tuesday waiver/roster check (6:10 PM dispatch)
    ((4,), 15, 15),     # Friday after injury reports (4:10 PM dispatch)
]


def in_once_slot(ts: float) -> bool:
    t = datetime.fromtimestamp(ts, CT)
    for days, h, m in ONCE_SLOTS:
        if t.weekday() not in days:
            continue
        start = t.replace(hour=h, minute=m, second=0, microsecond=0)
        if start <= t < start + timedelta(minutes=60):
            return True
    return False


def self_test() -> int:
    sun = datetime(2026, 12, 6, tzinfo=CT)
    ks = fallback_kickoffs(sun)
    at = lambda h, m: sun.replace(hour=h, minute=m).timestamp()  # noqa: E731
    assert in_window(at(10, 30), ks)        # 90 min before noon
    assert not in_window(at(9, 30), ks)     # too early
    assert not in_window(at(12, 0), ks)     # at kickoff: done
    assert in_window(at(14, 0), ks)         # before 3:05/3:25
    assert in_window(at(15, 10), ks)        # 3:25 still ahead
    assert not in_window(at(16, 0), ks)
    mon = datetime(2026, 12, 7, tzinfo=CT)
    ksm = fallback_kickoffs(mon)
    assert in_window(mon.replace(hour=19, minute=0).timestamp(), ksm)
    assert not in_window(mon.replace(hour=19, minute=27).timestamp(), ksm)
    assert fallback_kickoffs(datetime(2026, 12, 8, tzinfo=CT)) == []
    tue = datetime(2026, 12, 8, tzinfo=CT)
    assert in_once_slot(tue.replace(hour=17, minute=45).timestamp())
    assert in_once_slot(tue.replace(hour=18, minute=44).timestamp())
    assert not in_once_slot(tue.replace(hour=18, minute=45).timestamp())
    fri = datetime(2026, 12, 11, tzinfo=CT)
    assert in_once_slot(fri.replace(hour=15, minute=30).timestamp())
    assert not in_once_slot(fri.replace(hour=14, minute=59).timestamp())
    assert not in_once_slot(sun.replace(hour=15, minute=30).timestamp())
    # daily morning slot: 6:10 AM hits every day, 7:10 and 8:10 don't
    for d in range(7):
        day = datetime(2026, 12, 7 + d, tzinfo=CT)
        assert in_once_slot(day.replace(hour=6, minute=10).timestamp()), day
        assert not in_once_slot(day.replace(hour=7, minute=10).timestamp()), day
        assert not in_once_slot(day.replace(hour=8, minute=10).timestamp()), day
    # an hourly :10 dispatch lands in exactly one slot per slot-day
    hits = [h for h in range(24) if in_once_slot(tue.replace(hour=h, minute=10).timestamp())]
    assert hits == [6, 18], hits
    hits = [h for h in range(24) if in_once_slot(fri.replace(hour=h, minute=10).timestamp())]
    assert hits == [6, 16], hits
    hits = [h for h in range(24) if in_once_slot(sun.replace(hour=h, minute=10).timestamp())]
    assert hits == [6], hits
    # Hourly :10 dispatch before a window waits for it to open.
    w = seconds_until_window(at(10, 10), 3600, ks)   # noon window opens 10:20
    assert w is not None and abs(w - 600) < 1, w
    assert in_window(at(10, 10) + w, ks)
    w = seconds_until_window(at(13, 10), 3600, ks)   # 3:05 window opens 1:25
    assert w is not None and abs(w - 900) < 1, w
    w = seconds_until_window(at(17, 10), 3600, ks)   # 7:20 window opens 5:40
    assert w is not None and abs(w - 1800) < 1, w
    assert seconds_until_window(at(8, 10), 3600, ks) is None   # too far ahead
    assert seconds_until_window(at(16, 10), 3600, ks) is None
    w = seconds_until_window(mon.replace(hour=17, minute=10).timestamp(), 3600, ksm)
    assert w is not None and abs(w - 1500) < 1, w           # MNF window opens 5:35
    print("WINDOW SELF-TEST PASSED")
    return 0


def main() -> int:
    if "--self-test" in sys.argv:
        return self_test()
    if len(sys.argv) >= 3 and sys.argv[1] == "next":
        ts = float(sys.argv[2])
        ks = kickoffs_around(datetime.fromtimestamp(ts, CT))
        ok = in_window(ts, ks)
        print(f"check at {datetime.fromtimestamp(ts, CT):%a %H:%M} CT in window: {ok}")
        return 0 if ok else 1
    if len(sys.argv) >= 4 and sys.argv[1] == "wait":
        ts, max_s = float(sys.argv[2]), float(sys.argv[3])
        now_ct = datetime.fromtimestamp(ts, CT)
        ks = kickoffs_around(now_ct) + kickoffs_around(now_ct + timedelta(seconds=max_s))
        w = seconds_until_window(ts, max_s, ks)
        if w is None:
            print("no window opens soon")
            return 1
        print(int(w) + 5)  # a few seconds past the opening, so the first check is inside it
        return 0
    if len(sys.argv) >= 3 and sys.argv[1] == "once":
        ok = in_once_slot(float(sys.argv[2]))
        print(f"single-check slot: {ok}")
        return 0 if ok else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
