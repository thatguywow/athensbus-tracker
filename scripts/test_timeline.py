"""Regression cases for sparse prediction clusters and open handovers."""
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from chain_consistency import _bound_open_starts, _load, _save
from trip_reconstruction_passages import _departure_cluster

DAY = "2026-12-18"


def stamp(minutes):
    return (datetime(2026, 12, 18, 9, tzinfo=timezone.utc) + timedelta(minutes=minutes)).isoformat()


class TimelineTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript((Path(__file__).resolve().parents[1] / "db/schema.sql").read_text(encoding="utf8"))
        self.trip = [dict(vehicle_no="bus", stop_order=order, passed_at=stamp(t), method="disappearance")
                     for order, t in [(2, 0), (3, 1), (2, 40), (4, 42), (32, 80)]]

    def arrival(self, minute, stop, route="B", vehicle="bus"):
        self.db.execute("""INSERT INTO stop_passages(route_code,stop_code,stop_type,
                         stop_order,vehicle_no,passed_at,service_date,recorded_at)
                         VALUES (?,?,'near_terminus',30,?,?,?,?)""",
                        (route, stop, vehicle, stamp(minute), DAY, stamp(minute)))

    def select(self, minutes=40):
        return _departure_cluster(self.db, self.trip, "A", 1, 32, minutes)

    def loop(self, route, start, typical=15, method="gps"):
        from trip_reconstruction_passages import reconstruct_route_day_from_passages
        self.db.execute("INSERT OR IGNORE INTO lines(line_code,last_synced) VALUES ('L',?)", (DAY,))
        self.db.execute("INSERT INTO routes(route_code,line_code,last_synced) VALUES (?,'L',?)",
                        (route, DAY))
        self.db.execute("""INSERT INTO route_rotation(route_code,slot_count,
                           median_trip_duration_mins,last_updated) VALUES (?,1,?,?)""",
                        (route, typical, DAY))
        for order in range(1, 14):
            code = route + str(order % 12)
            ts = stamp(start + (order - 1) + (3 if order >= 3 else 0))
            self.db.execute("""INSERT INTO stops(route_code,stop_order,stop_code,last_synced)
                             VALUES (?,?,?,?)""", (route, order, code, DAY))
            self.db.execute("""INSERT INTO stop_passages(route_code,stop_code,stop_type,
                         stop_order,vehicle_no,passed_at,service_date,recorded_at,method)
                         VALUES (?,?,'near_origin',?,'bus',?,?,?,?)""",
                            (route, code, order, ts, DAY, ts, method))
        if method == "gps":
            self.db.execute("""UPDATE stop_passages SET gps_anchor='Interpolated',gps_gap_s=35,
                               gps_error_m=8 WHERE route_code=?""", (route,))
        reconstruct_route_day_from_passages(self.db, route, DAY, stamp(60), method)
        return self.db.execute("SELECT * FROM trips WHERE route_code=?", (route,)).fetchone()

    def test_gps_origin_survives_slow_first_half(self):
        trip = self.loop("A", 0)
        self.assertEqual(trip["started_at"], stamp(0))
        self.assertEqual(trip["terminus_arrived_at"], stamp(15))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM trip_stop_times WHERE source_method='gps'").fetchone()[0], 13)

    def test_gps_terminal_survives_slow_prior(self):
        self.assertEqual(self.loop("A", 0, typical=60)["terminus_arrived_at"], stamp(15))
        self.assertIsNone(self.loop("B", 0, typical=60, method="disappearance")["terminus_arrived_at"])

    def test_handover_cannot_move_gps(self):
        from chain_consistency import tighten_chain
        self.loop("A", 0)
        self.loop("B", 13)
        for _ in range(2):
            tighten_chain(self.db, DAY, stamp(60))
            row = self.db.execute("""SELECT started_at,departed_at FROM trips t
                JOIN vehicle_departures v ON t.id=v.trip_id WHERE t.route_code='B'""").fetchone()
            self.assertEqual(tuple(row), (stamp(13), stamp(13)))

    def test_single_owner_across_asymmetric_headways(self):
        from trip_reconstruction_passages import reconstruct_route_day_from_passages
        # 03:20 Athens. Yesterday's last scheduled run was hours earlier.
        self.loop("A", -460)
        yesterday = "2026-12-17"
        for day, times in [(yesterday, ["15:00", "17:00", "19:00"]),
                           (DAY, ["04:00", "04:10", "04:20"])]:
            for t in times:
                self.db.execute("""INSERT INTO scheduled_trips(route_code,schedule_date,
                                  departure_time,last_synced) VALUES ('A',?,?,?)""", (day,t,DAY))
        for day in [yesterday, DAY, DAY, yesterday]:
            reconstruct_route_day_from_passages(self.db, "A", day, stamp(60), "gps")
        rows = self.db.execute("SELECT service_date,started_at FROM trips").fetchall()
        self.assertEqual([tuple(r) for r in rows], [(DAY,stamp(-460))])

    def test_fold_and_gap_do_not_invent_wall_clock_times(self):
        from trip_reconstruction_passages import _sched_datetimes
        self.loop("A", 0)
        for day, hours in [("2026-03-28", []), ("2026-10-24", [0,1]), (DAY, [1])]:
            self.db.execute("""INSERT INTO scheduled_trips(route_code,schedule_date,
                              departure_time,last_synced) VALUES ('A',?,'03:20',?)""", (day,DAY))
            self.assertEqual([dt.hour for dt in _sched_datetimes(self.db, "A", day)], hours)

    def test_intervening_arrival(self):
        self.arrival(30, "S")
        self.arrival(31, "T")
        self.assertEqual(self.select(), self.trip[2:])
        self.assertEqual(self.select(100), self.trip)
        self.assertEqual(self.select(None), self.trip)
        self.trip[0]["method"] = "gps"
        self.assertEqual(self.select(), self.trip)

    def test_no_cluster_from_mixed_evidence(self):
        self.arrival(20, "S")
        self.arrival(21, "S")
        self.arrival(22, "T", route="A")
        self.arrival(23, "T", route="C")
        self.arrival(24, "T", vehicle="other")
        self.arrival(34, "T")
        self.arrival(41, "U")
        self.assertEqual(self.select(), self.trip)

    def bound(self):
        trips = _load(self.db, DAY)
        _bound_open_starts(trips)
        return _save(self.db, trips)

    def test_open_departure_bound(self):
        self.db.execute("""INSERT INTO trips(route_code,vehicle_no,service_date,started_at,
                         ended_at,terminus_arrived_at,stop_count,computed_at)
                         VALUES ('A','bus',?,?,?,?,3,?)""", (DAY,stamp(0),stamp(30),stamp(30),stamp(40)))
        for dep, first, expected in [(29,32,30),(25,27,25),(5,32,5)]:
            cur = self.db.execute("""INSERT INTO trips(route_code,vehicle_no,service_date,
                                  started_at,ended_at,stop_count,computed_at)
                                  VALUES ('B','bus',?,?,?,1,?)""", (DAY,stamp(dep),stamp(first),stamp(40)))
            key = cur.lastrowid
            self.db.execute("""INSERT INTO trip_stop_times(trip_id,stop_code,stop_order,passed_at,method)
                             VALUES (?,'S',2,?,'passage')""", (key,stamp(first)))
            self.db.execute("""INSERT INTO vehicle_departures(vehicle_no,route_code,service_date,
                             departed_at,trip_id,computed_at) VALUES ('bus','B',?,?,?,?)""",
                            (DAY,stamp(dep),key,stamp(40)))
            self.assertEqual(self.bound(), {"B"} if expected != dep else set())
            row = self.db.execute("""SELECT started_at,departed_at,terminus_arrived_at
                                  FROM trips t JOIN vehicle_departures v ON t.id=v.trip_id
                                  WHERE t.id=?""", (key,)).fetchone()
            self.assertEqual(tuple(row), (stamp(expected),stamp(expected),None))
            self.assertEqual(self.bound(), set())


if __name__ == "__main__":
    unittest.main()
