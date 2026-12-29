"""Small updates must give exactly the result of a full recalculation, and write only what changed."""
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import random
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import compute_daily_report as report
import db

DAY = "2026-12-21"
START = datetime(2026, 12, 21, 2, tzinfo=timezone.utc)     # 04:00 in Athens
STOPS = 14
QUERIES = {
    "trips": """SELECT t.route_code,t.vehicle_no,t.started_at,t.ended_at,t.terminus_arrived_at,t.stop_count,
                  s.slot_number,s.scheduled_departure,s.departure_deviation_mins,
                  (SELECT group_concat(departed_at) FROM vehicle_departures v WHERE v.trip_id=t.id),
                  (SELECT group_concat(stop_order||passed_at) FROM (SELECT * FROM trip_stop_times x
                     WHERE x.trip_id=t.id ORDER BY passed_at,stop_order))
                FROM trips t LEFT JOIN slot_assignments s ON s.trip_id=t.id WHERE t.service_date=?""",
    "stats": """SELECT route_code,actual_trip_count,scheduled_trip_count,completion_pct,distinct_vehicles,
                  avg_deviation_mins,slot_count FROM daily_route_stats WHERE service_date=?""",
    "handoffs": """SELECT route_code,slot_number,outgoing_vehicle,incoming_vehicle,handoff_time,gap_mins
                   FROM slot_handoffs WHERE service_date=?""",
    "activity": """SELECT vehicle_no,route_code,slot_number,trip_count,first_departure,last_departure,total_mins
                   FROM vehicle_activity WHERE service_date=?""",
    "dropped": "SELECT * FROM dropped_fragments WHERE service_date=?",
    "audit": "SELECT finding_type,count FROM audit_summary WHERE service_date=?",
}


def iso(minutes):
    return (START + timedelta(minutes=minutes)).isoformat()


def passages(rnd):
    """Buses that go back and forth on two lines, seen with gaps, doubles and early predictions."""
    out = []
    for bus in range(5):
        t, route = rnd.uniform(-90, 60), rnd.choice("ACE")
        while t < 1500:
            pace = rnd.uniform(1.5, 4)
            for stop in range(1, STOPS + 1):
                if rnd.random() < (.75 if stop < 4 or stop > STOPS - 3 else .15):
                    out.append((route, stop, f"b{bus}", t + stop * pace + rnd.uniform(-1, 1)))
            if rnd.random() < .25:      # a short sighting on another route in between
                at = t + rnd.uniform(0, STOPS * pace)
                for stop in rnd.sample(range(1, STOPS + 1), rnd.randint(1, 2)):
                    out.append((rnd.choice("ABCDEF"), stop, f"b{bus}", at + rnd.uniform(0, 3)))
            t += STOPS * pace + rnd.choice([0, 2, 12, 45])
            route = {"A": "B", "B": "A", "C": "D", "D": "C", "E": "F", "F": "E"}[route]
            if rnd.random() < .1:
                route = rnd.choice("ACE")
    return out


class SmallUpdates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.use(os.path.join(self.tmp.name, "small.db"))
        db.ensure_schema()
        logging.disable(logging.WARNING)
        self.addCleanup(logging.disable, logging.NOTSET)
        with closing(db.get_connection()) as c, c:
            for route in "ABCDEF":
                line = "AACCEE"["ABCDEF".index(route)]
                c.execute("INSERT OR IGNORE INTO lines(line_code,line_id,last_synced) VALUES(?,?,'')", (line, line))
                c.execute("INSERT INTO routes(route_code,line_code,route_type,last_synced) VALUES(?,?,?,'')",
                          (route, line, "1" if route in "ACE" else "2"))
                for stop in range(1, STOPS + 1):
                    c.execute("INSERT INTO stops(route_code,stop_order,stop_code,lat,lng,last_synced) "
                              "VALUES(?,?,?,?,?,'')", (route, stop, f"{route}{stop}", 38 + stop / 200, 23.7))
                # Known from earlier days. A route on its first day learns from itself.
                c.execute("INSERT INTO route_rotation(route_code,slot_count,median_trip_duration_mins,"
                          "duration_samples,last_updated) VALUES(?,2,38,'{\"2026-12-18\": [36, 38, 41]}','')", (route,))

    def use(self, path):
        patcher = mock.patch.object(db, "DB_PATH", path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def add(self, rows):
        with closing(db.get_connection()) as c, c:
            for route, stop, bus, at in rows:
                when = START + timedelta(minutes=at)
                kind = ("origin" if stop == 1 else "near_origin" if stop < 5 else
                        "terminus" if stop == STOPS else "near_terminus" if stop > STOPS - 4 else "middle")
                c.execute("INSERT OR IGNORE INTO stop_passages(route_code,stop_code,stop_type,stop_order,"
                          "vehicle_no,passed_at,service_date,recorded_at) VALUES(?,?,?,?,?,?,?,'')",
                          (route, f"{route}{stop}", kind, stop, bus, when.isoformat(), db.athens_service_date(when)))

    def timetable(self, rnd, day=DAY):
        """What sync_schedules writes: other rows, and a note for the recalculation."""
        route = rnd.choice("ABCDEF")
        with closing(db.get_connection()) as c, c:
            c.execute("DELETE FROM scheduled_trips WHERE route_code=? AND schedule_date=?", (route, day))
            for h in sorted(rnd.sample(range(48), rnd.choice([0, 1, 20, 30]))):
                c.execute("INSERT INTO scheduled_trips(route_code,schedule_date,departure_time,last_synced) "
                          "VALUES(?,?,?,'')", (route, day, f"{h // 2:02d}:{30 * (h % 2):02d}:00"))
            c.execute("INSERT INTO schedule_changes(route_code,schedule_date) VALUES(?,?)", (route, day))

    def state(self):
        with closing(db.get_connection()) as c:
            return {k: sorted(map(repr, map(tuple, c.execute(q, (DAY,))))) for k, q in QUERIES.items()}

    def compute(self, full=False):
        report._compute_one_day(DAY, db.now_utc_iso(), full=full)

    def test_random_days(self):
        seen_again = 0
        real = report.tighten_chain

        def chain(*args, **kw):
            nonlocal seen_again
            out = real(*args, **kw)
            seen_again += bool(out["alone"])
            return out

        small = db.DB_PATH
        # The report also removes old passages, and these are from 2026.
        with mock.patch.object(report, "tighten_chain", chain), \
                mock.patch.object(report, "purge_old_data", return_value={"pings": 0}), \
                mock.patch.object(report, "purge_details"):
            first = int(os.environ.get("FIRST_SEED", "0"))
            for seed in range(first, first + 3):
                rnd = random.Random(seed)
                with closing(db.get_connection()) as c, c:
                    for table in ("stop_passages", "scheduled_trips", "schedule_changes"):
                        c.execute(f"DELETE FROM {table}")
                for _ in range(5):
                    self.timetable(rnd)
                # Most rows arrive in order, some hours late.
                rows = sorted(passages(rnd), key=lambda r: r[3] + (rnd.uniform(0, 400) if rnd.random() < .06 else 0))
                self.add(rows[:len(rows) // 2])
                self.compute(full=True)
                rest = rows[len(rows) // 2:]
                while rest:
                    n = rnd.randint(1, 40)
                    self.add(rest[:n])
                    rest = rest[n:]
                    if rnd.random() < .3:
                        self.timetable(rnd, rnd.choice([DAY, DAY, "2026-12-20", "2026-12-22"]))
                    self.compute()
                    got = self.state()
                    copy = small + ".full"
                    Path(copy).unlink(missing_ok=True)
                    with closing(sqlite3.connect(small)) as a, closing(sqlite3.connect(copy)) as b:
                        a.backup(b)
                    with mock.patch.object(db, "DB_PATH", copy):
                        self.compute(full=True)
                        want = self.state()
                    for name in QUERIES:
                        self.assertEqual(got[name], want[name], f"{name}, day {seed}, {len(rest)} rows left")
        print("fragments that came back:", seen_again)

    def test_a_fragment_comes_back_when_nothing_covers_it(self):
        self.add([("A", 2, "b1", 300), ("A", 13, "b1", 345), ("C", 5, "b1", 320)])
        routes = lambda: sorted(eval(r)[0] for r in self.state()["trips"])
        with mock.patch.object(report, "purge_old_data", return_value={"pings": 0}), \
                mock.patch.object(report, "purge_details"):
            self.compute()
            self.assertEqual(routes(), ["A"])
            self.assertEqual(len(self.state()["dropped"]), 1)
            # Two late rows show that the first trip was really two.
            self.add([("A", 9, "b1", 310), ("A", 4, "b1", 330)])
            with closing(db.get_connection()) as c:
                self.assertEqual(report._routes_needing_recompute(c, list("ABCDEF"), DAY), ["A"])
            self.compute()
            self.assertEqual(routes(), ["A", "A", "C"])
            small = self.state()
            self.assertEqual(small["dropped"], [])
            self.compute(full=True)
            self.assertEqual(small, self.state())

    def test_nothing_new_writes_nothing(self):
        rnd = random.Random(1)
        self.add(passages(rnd))
        with mock.patch.object(report, "purge_old_data", return_value={"pings": 0}), \
                mock.patch.object(report, "purge_details"):
            self.compute(full=True)
            with closing(db.get_connection()) as c:
                def rows():
                    return {t: c.execute(f"SELECT * FROM {t} ORDER BY 1,2,3").fetchall() for t in (
                        "trips", "trip_stop_times", "vehicle_departures", "slot_assignments", "slot_handoffs",
                        "vehicle_activity", "daily_route_stats", "route_rotation", "segment_times")}
                before = rows()
                self.assertGreater(len(before["trips"]), 50)
                self.assertEqual(report._routes_needing_recompute(c, list("ABCDEF"), DAY), [])
                self.compute(full=True)        # even a full run keeps every row
                self.assertEqual(before, rows())

    def test_a_bad_route_does_not_take_others_with_it(self):
        with closing(db.get_connection()) as c:
            writer = db.RouteWriter(c, "test")
            for route, sql in (("A", "DELETE FROM routes WHERE route_code='nobody'"),
                               ("B", "INSERT INTO no_such_table VALUES(1)"),
                               ("C", "UPDATE route_rotation SET slot_count=9 WHERE route_code='C'")):
                writes = db.Writes()
                writes.execute(sql)
                writer.add(route, writes)
            writer.flush()
            self.assertEqual(writer.failed, {"B"})
            self.assertEqual(c.execute("SELECT slot_count FROM route_rotation WHERE route_code='C'").fetchone()[0], 9)


if __name__ == "__main__":
    unittest.main()
