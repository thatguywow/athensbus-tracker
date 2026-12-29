"""Replies of OASA that used to cost stored timetables, stops or shapes."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))

import db
import sync_master_data
import sync_schedules
import sync_shapes


def reply(times):
    legs = [dict(sde_start1=f"1900-01-01 {t}:00", sde_end1=None, sdd_code=t) for t in times]
    return dict(come=[], go=legs)


def stop(order, code="S", **more):
    return dict(RouteStopOrder=order, StopCode=f"{code}{order}", StopLat="38.0", StopLng="23.7", **more)


class SyncJobsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = str(Path(folder.name)/"test.db")
        for patch in (mock.patch.object(db, "DB_PATH", self.path),
                      mock.patch.object(sync_schedules, "_time", mock.Mock())):
            patch.start()
            self.addCleanup(patch.stop)
        db.ensure_schema()
        self.conn = db.get_connection()
        self.addCleanup(self.conn.close)
        now = "2026-12-20T00:00:00+00:00"
        self.conn.execute("INSERT INTO lines (line_code,line_id,last_synced) VALUES ('9','040',?)", (now,))
        for route in "AB":
            self.conn.execute("INSERT INTO routes (route_code,line_code,route_type,last_synced) "
                              "VALUES (?,'9','1',?)", (route, now))
        self.conn.commit()

    def sync(self, at, answer):
        now = datetime.fromisoformat(at + ":00+00:00")
        real = db.athens_now
        with mock.patch.object(db, "now_utc_iso", return_value=now.isoformat()), \
                mock.patch.object(db, "athens_now", lambda when=None: real(when or now)), \
                mock.patch.object(sync_schedules.oasa, "get_daily_schedule", return_value=answer):
            sync_schedules.main()

    def stored(self, day="2026-12-28"):
        return [tuple(r) for r in self.conn.execute(
            "SELECT route_code,substr(departure_time,1,5) FROM scheduled_trips "
            "WHERE schedule_date=? ORDER BY 2", (day,))]

    def stops(self):
        return [r["stop_code"] for r in self.conn.execute(
            "SELECT stop_code FROM stops WHERE route_code='A' ORDER BY stop_order")]

    def test_a_timetable_from_before_the_day_is_replaced(self):
        # The VPS saved Sunday's times for Monday 28 December at 00:11 in Athens.
        sunday = ["05:30", "06:30", "07:30", "08:30", "09:30"]
        for t in sunday:
            self.conn.execute(
                "INSERT INTO scheduled_trips (route_code,schedule_date,departure_time,last_synced) "
                "VALUES ('A','2026-12-28',?,'2026-12-27T22:11:00+00:00')", (t + ":00",))
        self.conn.commit()
        monday = ["05:00", "05:20", "05:40", "06:00", "10:00"]
        self.sync("2026-12-28T10:00", reply(monday))
        self.assertEqual(self.stored(), [("A", t) for t in monday])
        # The same change later in the day is still refused.
        self.sync("2026-12-28T11:00", reply(sunday))
        self.assertEqual(self.stored(), [("A", t) for t in monday])

    def test_an_empty_reply_after_a_change_of_variant_deletes_nothing(self):
        times = ["05:00", "06:00", "20:00"]
        self.sync("2026-12-28T05:00", reply(times))
        self.assertEqual(self.stored(), [("A", t) for t in times])
        with mock.patch.object(sync_schedules, "_pick_variant", side_effect=lambda c, routes, way, day:
                               next((r for r in routes if r["route_code"] == "B" and way == "1"), None)):
            self.sync("2026-12-28T06:00", reply([]))
            self.assertEqual(self.stored(), [("A", t) for t in times])
            self.sync("2026-12-28T07:00", reply(times))
        self.assertEqual(self.stored(), [("B", t) for t in times])

    def test_the_hourly_sync_writes_only_real_changes(self):
        def rows():
            return [tuple(r) for r in self.conn.execute("SELECT * FROM scheduled_trips ORDER BY id")]

        def told():
            out = [r[0] for r in self.conn.execute("SELECT route_code FROM schedule_changes ORDER BY id")]
            self.conn.execute("DELETE FROM schedule_changes")
            self.conn.commit()
            return out
        self.sync("2026-12-28T05:00", reply(["05:00", "06:00"]))
        self.assertEqual(told(), ["A"])
        first = rows()
        self.sync("2026-12-28T06:00", reply(["05:00", "06:00", "06:00"]))
        self.assertEqual((rows(), told()), (first, []))
        self.sync("2026-12-28T07:00", reply(["05:00", "06:10"]))
        self.assertEqual((self.stored(), told()), ([("A", "05:00"), ("A", "06:10")], ["A"]))
        with mock.patch.object(sync_schedules, "_pick_variant", side_effect=lambda c, routes, way, day:
                               next((r for r in routes if r["route_code"] == "B" and way == "1"), None)):
            self.sync("2026-12-28T08:00", reply(["05:00", "06:10"]))
        # Route A lost its timetable, so both must be recalculated.
        self.assertEqual((self.stored(), told()), ([("B", "05:00"), ("B", "06:10")], ["A", "B"]))

    def test_the_same_times_from_the_day_before_count_as_today_without_a_recalculation(self):
        self.conn.execute(
            "INSERT INTO scheduled_trips (route_code,schedule_date,departure_time,raw_sdd_code,last_synced) "
            "VALUES ('A','2026-12-28','05:00:00','05:00','2026-12-27T22:11:00+00:00')")
        self.conn.commit()
        self.sync("2026-12-28T05:00", reply(["05:00"]))
        row = self.conn.execute("SELECT last_synced FROM scheduled_trips").fetchone()
        self.assertEqual(row[0], "2026-12-28T05:00:00+00:00")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM schedule_changes").fetchone()[0], 0)

    def test_a_404_does_not_end_the_job(self):
        self.sync("2026-12-28T05:00", [])
        last = self.conn.execute("SELECT status FROM job_runs ORDER BY id DESC").fetchone()
        self.assertEqual(last["status"], "partial")

    def test_useless_replies_keep_the_stops(self):
        save = lambda rows: sync_master_data.upsert_stops(self.conn, "A", rows, "now")
        save([stop(1), stop(2)])
        self.assertEqual(self.stops(), ["S1", "S2"])
        save([])
        for bad in ([stop(1, "X"), dict(stop(2, "X"), StopLat="?")], [stop(1, "X"), stop(1, "X")]):
            with self.assertRaises(ValueError):
                save(bad)
            self.assertEqual(self.stops(), ["S1", "S2"])
        save([stop(1, "N")])
        self.assertEqual(self.stops(), ["N1"])

    def test_a_shape_that_cannot_be_used_keeps_the_old_one(self):
        sync_master_data.upsert_stops(self.conn, "A", [stop(1), stop(2)], "now")
        store = lambda *points: sync_shapes.store_route(self.conn, "A", list(points), "now")
        store((38., 23.7), (38.01, 23.7))
        count = lambda: self.conn.execute("SELECT COUNT(*) FROM route_shapes").fetchone()[0]
        self.assertEqual(count(), 2)
        with mock.patch.object(sync_shapes.geo, "checked_snaps", side_effect=ValueError):
            with self.assertRaises(ValueError):
                store((38., 23.7), (38.005, 23.7), (38.01, 23.7))
        self.assertEqual(count(), 2)

    def test_the_database_is_free_while_oasa_is_asked(self):
        self.conn.execute("INSERT INTO lines (line_code,last_synced) VALUES ('8','now')")
        self.conn.commit()

        def ask(line):
            other = sqlite3.connect(self.path, timeout=0)
            other.execute("BEGIN IMMEDIATE")
            other.close()
            return reply(["12:00"])
        with mock.patch.object(sync_schedules.oasa, "get_daily_schedule", side_effect=ask):
            sync_schedules.main()
        last = self.conn.execute("SELECT status FROM job_runs ORDER BY id DESC").fetchone()
        self.assertEqual(last["status"], "success")

    def test_one_failing_route_does_not_repeat_everything_each_hour(self):
        def ran(hours, status):
            at = (datetime.now(timezone.utc)-timedelta(hours=hours)).isoformat()
            self.conn.execute("INSERT INTO job_runs (job_name,started_at,status) "
                              "VALUES ('sync_master_data',?,?)", (at, status))
        self.assertTrue(sync_master_data.sync_due(self.conn))
        ran(200, "success")
        self.assertTrue(sync_master_data.sync_due(self.conn))
        ran(7, "partial")
        self.assertTrue(sync_master_data.sync_due(self.conn))
        ran(1, "partial")
        self.conn.commit()
        # The server on the VPS asks the same question every 15 minutes.
        import compute_daily_report
        import generate_site_data
        import serve_site
        with mock.patch.object(sync_master_data, "main") as master, \
                mock.patch.object(sync_schedules, "main"), \
                mock.patch.object(compute_daily_report, "main"), \
                mock.patch.object(generate_site_data, "main"):
            serve_site.run_cycle()
        master.assert_not_called()
        self.assertFalse(sync_master_data.sync_due(self.conn))
        ran(0, "success")
        self.assertFalse(sync_master_data.sync_due(self.conn))


if __name__ == "__main__":
    unittest.main()
