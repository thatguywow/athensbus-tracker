"""Every trip around 04:00 belongs to exactly one service day."""
from collections import Counter
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
import sqlite3
import unittest
from zoneinfo import ZoneInfo

from trip_reconstruction_passages import passage_query_window, reconstruct_route_day_from_passages

ATHENS = ZoneInfo("Europe/Athens")
SCHEMA = Path(__file__).resolve().parents[1]/"db/schema.sql"
DAYS = [date(2026, 10, 14), date(2026, 10, 15), date(2026, 10, 16)]


def rebuild(crossings, duration, schedules=()):
    """Owner, departure and stop orders of each trip. Clocks are on the 15th."""
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA.read_text(encoding="utf-8-sig"))
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.executemany("INSERT INTO stops(route_code,stop_order,stop_code,lat,lng,last_synced) VALUES('R',?,?,?,23.7,'')",
                         [(n, f"S{n}", 37.9+n/100) for n in range(1, 13)])
        conn.execute("INSERT INTO route_rotation(route_code,slot_count,median_trip_duration_mins,last_updated) VALUES('R',1,?,'')", (duration,))
        conn.executemany("INSERT INTO scheduled_trips(route_code,schedule_date,departure_time,last_synced) VALUES('R',?,?,'')",
                         [(str(d), t) for d, t in schedules])
        for order, clock in crossings:
            at = datetime.combine(DAYS[1], time.fromisoformat(clock), ATHENS).astimezone(timezone.utc)
            owner = (at.astimezone(ATHENS)-timedelta(hours=4)).date()
            conn.execute("INSERT INTO stop_passages(route_code,stop_code,stop_type,stop_order,vehicle_no,passed_at,service_date,recorded_at,method)"
                         " VALUES('R',?,'other',?,'10101',?,?,'','disappearance')", (f"S{order}", order, at.isoformat(), str(owner)))
        for d in DAYS:
            reconstruct_route_day_from_passages(conn, "R", str(d), "", "disappearance")
        out = []
        for r in conn.execute("SELECT id,service_date,started_at FROM trips ORDER BY service_date,started_at"):
            orders = [x[0] for x in conn.execute("SELECT stop_order FROM trip_stop_times WHERE trip_id=? ORDER BY passed_at", (r["id"],))]
            out.append((r["service_date"], datetime.fromisoformat(r["started_at"]).astimezone(ATHENS).strftime("%H:%M"), orders))
        return out


class DayChangeTests(unittest.TestCase):
    def test_a_run_through_four_belongs_to_the_day_it_departed(self):
        # The next day used to miss the first crossing, estimate a departure at
        # 04:10 and claim the other two as well.
        trips = rebuild([(1, "03:10"), (10, "04:10"), (12, "05:00")], 50.)
        self.assertEqual(trips, [("2026-10-14", "03:10", [1, 10, 12])])

    def test_the_nearest_timetable_slot_decides_close_to_four(self):
        crossings = [(1, "04:05"), (6, "04:30"), (12, "04:55")]
        late = [(DAYS[0], "03:55:00"), (DAYS[1], "04:30:00")]
        early = [(DAYS[0], "03:30:00"), (DAYS[1], "04:06:00")]
        self.assertEqual(rebuild(crossings, 50., late), [("2026-10-14", "04:05", [1, 6, 12])])
        self.assertEqual(rebuild(crossings, 50., early), [("2026-10-15", "04:05", [1, 6, 12])])
        self.assertEqual(rebuild(crossings, 50.), [("2026-10-15", "04:05", [1, 6, 12])])

    def test_continuous_laps_are_each_counted_once(self):
        crossings, clock = [], datetime(2026, 10, 15, 0, 20)
        while clock.hour < 9:
            for order, wait in ((1, 0), (2, 3), (11, 40), (12, 4)):
                clock += timedelta(minutes=wait)
                crossings.append((order, clock.strftime("%H:%M")))
            clock += timedelta(minutes=6)
        trips = rebuild(crossings, 47.)
        self.assertEqual(sum(len(t[2]) for t in trips), len(crossings))
        self.assertEqual({tuple(t[2]) for t in trips}, {(1, 2, 11, 12)})
        self.assertEqual(Counter(t[0] for t in trips), {"2026-10-14": 5, "2026-10-15": 5})

    def test_reading_window_follows_the_clock_change(self):
        hours = lambda d: [datetime.fromisoformat(t).astimezone(ATHENS).strftime("%d %H:%M") for t in passage_query_window(d)]
        self.assertEqual(hours("2026-10-14"), ["13 22:00", "15 09:00"])
        self.assertEqual(hours("2026-10-25"), ["24 23:00", "26 09:00"])


if __name__ == "__main__":
    unittest.main()
