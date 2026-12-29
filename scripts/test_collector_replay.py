"""Offline collector tests. Only throwaway SQLite databases, no OASA calls."""
import json
import queue
import sqlite3
import gps_tracker
from passage_spool import PassageSpool
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import db
import local_poller as poller

BASE = datetime(2026, 12, 18, 8, tzinfo=timezone.utc)
META = {"S": [("R", "near_origin", 2)]}


def arrival(seconds, visible=False, stop="S"):
    vehicles = {"10101": {"route_code": "R", "btime2": 1}} if visible else {}
    return ("arrival", stop, vehicles, (BASE + timedelta(seconds=seconds)).isoformat(), [])


class RequestTests(unittest.TestCase):
    def test_refusals_never_retried(self):
        for status in (403, 429):
            with patch.object(poller.oasa, "_session") as session:
                get = session.return_value.get
                get.return_value.status_code = status
                get.return_value.headers = {"Retry-After": "30"}
                with self.assertRaises(poller.oasa.OasaApiError) as raised:
                    poller.oasa._request("webGetLines", attempts=4)
                self.assertEqual(raised.exception.outcome, str(status))
                self.assertEqual(raised.exception.retry_after, "30")
                get.assert_called_once()

    def test_the_rate_stays_and_every_outcome_is_counted(self):
        stop, limiter = threading.Event(), poller.RateLimiter(100)
        start = time.monotonic()
        for _ in range(55):
            self.assertTrue(limiter.acquire(stop))
        self.assertAlmostEqual(time.monotonic() - start, 0.5, delta=0.15)     # five start at once
        for outcome, n in (("ok", 90), ("empty", 5), ("403", 3), ("429", 1), ("timeout", 1)):
            for _ in range(n):
                limiter.record(outcome)
        self.assertEqual(poller.describe(limiter.snapshot()),
                         "polls=100 refused=4 (4.00%) failed=1 (timeout=1)")
        stop.set()
        self.assertFalse(limiter.acquire(stop))

    def test_a_worker_reports_refusals_and_never_an_empty_stop(self):
        import queue as q
        work, results, stop = q.Queue(), q.Queue(), threading.Event()
        limiter = poller.RateLimiter(1000)
        answers = [poller.oasa.OasaApiError("refused", "403"), "", [dict(veh_code="1", route_code="R", btime2=1)]]

        def answer(_):
            value = answers.pop(0)
            if not answers:
                stop.set()
            if isinstance(value, Exception):
                raise value
            return value
        for _ in range(3):
            work.put("S")
        with patch.object(poller.oasa, "get_stop_arrivals", side_effect=answer):
            poller._stop_worker(work, results, limiter, stop)
        self.assertEqual(limiter.snapshot(), {"403": 1, "empty": 1, "ok": 1})
        self.assertEqual(results.qsize(), 2)

    def test_invalid_payload_is_not_a_disappearance(self):
        with patch.object(poller.oasa, "_session") as session:
            response = session.return_value.get.return_value
            response.status_code = 200
            response.text = '{"error": "temporarily unavailable"}'
            with self.assertRaises(poller.oasa.OasaApiError):
                poller.oasa.get_stop_arrivals("S")


class PredictionTests(unittest.TestCase):
    def test_numeric_codes_and_legacy_fields(self):
        rows = [dict(veh_code=" ", VEH_NO=12345.0, route_code=" 12 ", btime=" +1 ")]
        current, _ = poller.decode_predictions(rows)
        self.assertEqual(current, {"12345": {"route_code":"12", "btime2":1}})

    def test_any_bad_row_rejects_the_whole_poll(self):
        good = dict(veh_code="12345", route_code="R", btime2=1)
        for key, values in [("route_code", [" ", True, 1.99]),
                            ("veh_code", ["", [], -1, 2**53]),
                            ("btime2", [1.01, True, "1.0", "2e0", "1_0", 2**31])]:
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    poller.decode_predictions([good, dict(good, **{key:value})])
        for rows in ({}, "", [None]):
            with self.assertRaises(ValueError):
                poller.decode_predictions(rows)


class HistoryTests(unittest.TestCase):
    def test_excludes_current_and_future_days(self):
        from travel_history import prior_median
        history = {"2026-12-17": [12, 14], "2026-12-18": [100], "2026-12-19": [200]}
        self.assertEqual(prior_median(json.dumps(history), "2026-12-18"), 13)
        # The first day of a route has only itself.
        self.assertEqual(prior_median(json.dumps(history), "2026-12-17", 999, first_day=True), 13)
        self.assertIsNone(prior_median(json.dumps(history), "2026-12-17", 999))
        self.assertIsNone(prior_median(json.dumps(history), "2026-12-16", 999))


class Replay(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = patch.object(db, "DB_PATH", str(Path(tmp.name) / "test.db"))
        path.start()
        self.addCleanup(path.stop)
        db.ensure_schema()
        self.conn = db.get_connection()
        self.addCleanup(self.conn.close)

    def spool(self, meta=META):
        spool = PassageSpool(db.DB_PATH + ".collector.db", meta, 10, 5, {})
        self.addCleanup(spool.close)
        return spool

    def test_recover_pending_and_unacknowledged_delivery(self):
        first = self.spool()
        first.stage([arrival(0, True), arrival(40)])
        first.close()
        second = self.spool()
        second.stage([arrival(80)])
        self.assertEqual(second.stats["outbox"], 1)
        second.close()
        third = self.spool()
        third.store.execute("""CREATE TRIGGER simulate_crash BEFORE DELETE ON outbox
                              BEGIN SELECT RAISE(FAIL,'interrupted'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            third.drain(self.conn)
        third.store.execute("DROP TRIGGER simulate_crash")
        third.close()
        fourth = self.spool()
        fourth.drain(self.conn)
        self.assertEqual(fourth.stats["duplicates"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM stop_passages").fetchone()[0], 1)

    def test_gps_quality_restart_and_independent_simultaneous_source(self):
        first = self.spool()
        gps = dict(route_code="R", stop_order=1, stop_code="S", passed_at=BASE,
                   vehicle_no="bus", anchor="OriginRecovered", gap_s=42.5, snap_err_m=12.4)
        row = next(gps_tracker.passage_rows([gps], {"R": (1, 3)}))
        legacy = (*row[:4], "older", *row[5:9])
        prediction = (*row[:7], "disappearance", None)
        first.stage([("gps", [row, legacy, prediction, row])])
        first.close()
        second = self.spool()
        self.assertTrue(second.drain(self.conn))
        events = self.conn.execute("""SELECT vehicle_no,method,gps_anchor,gps_gap_s,gps_error_m
                                     FROM stop_passages ORDER BY id""")
        self.assertEqual(list(map(tuple, events)), [
            ("bus","gps","OriginRecovered",42.5,12.4),
            ("older","gps",None,None,None),
            ("bus","disappearance",None,None,None)])
        self.assertEqual(second.stats["duplicates"], 1)

    def test_stale_reappearance_and_gap(self):
        spool = self.spool()
        spool.stage([arrival(0, True), arrival(40), arrival(20), arrival(80, True),
                     arrival(120), arrival(900)])
        self.assertEqual(spool.stats["stale_polls"], 1)
        self.assertEqual(spool.stats["outbox"], 0)

    def test_atomic_gps_and_stop_delivery(self):
        spool = self.spool()
        gps = dict(route_code="R", stop_order=3, stop_code="G", passed_at=BASE,
                   vehicle_no="bus", dwell_s=16)
        rows = list(gps_tracker.passage_rows([gps], {"R": (1, 3)}))
        spool.stage([arrival(0, True), arrival(40), arrival(80), ("gps", rows)])
        self.conn.execute("""CREATE TRIGGER fail_gps BEFORE INSERT ON stop_passages
            WHEN NEW.method='gps' BEGIN SELECT RAISE(FAIL,'simulation'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            spool.drain(self.conn)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM stop_passages").fetchone()[0], 0)
        self.conn.execute("DROP TRIGGER fail_gps")
        spool.drain(self.conn)
        self.assertEqual(spool.stats["passages"], 1)
        self.assertEqual(spool.stats["gps_written"], 1)
        self.assertEqual(self.conn.execute("SELECT dwell_s FROM stop_passages WHERE method='gps'").fetchone()[0], 16)

    def test_loop_and_service_day(self):
        spool = self.spool({"S": [("R","origin",1),("R","terminus",10)]})
        start = datetime(2026,12,18,1,59,20,tzinfo=timezone.utc)
        offset = (start - BASE).total_seconds()
        spool.stage([arrival(offset, True), arrival(offset+40), arrival(offset+80)])
        spool.drain(self.conn)
        rows = self.conn.execute("SELECT stop_order, service_date FROM stop_passages ORDER BY 1")
        self.assertEqual([tuple(r) for r in rows], [(1,"2026-12-17"), (10,"2026-12-17")])

    def test_a_damaged_file_is_set_aside(self):
        path = Path(db.DB_PATH + ".collector.db")
        path.write_bytes(b"not a database" * 1000)
        with self.assertLogs("local_poller", "ERROR"):
            spool = self.spool()
        spool.stage([arrival(0, True), arrival(40), arrival(80)])
        self.assertEqual(spool.stats["outbox"], 1)
        self.assertTrue(Path(f"{path}.damaged").exists())

    def test_a_bad_row_does_not_block_the_rest(self):
        spool = self.spool()
        good = ("R", "S", "origin", 1, "bus", BASE.isoformat(), "2026-12-18", "disappearance", None)
        spool.stage([("gps", [("R", "S", None, *good[3:]), good])])
        with self.assertLogs("local_poller", "ERROR"):
            self.assertTrue(spool.drain(self.conn))
        self.assertEqual((spool.stats["passages"], spool.stats["write_errors"], spool.stats["outbox"]), (1, 1, 0))

    def test_large_backlog(self):
        spool = self.spool()
        start = time.monotonic()
        n = 14000
        # Same order of magnitude as the observed live queue. Simulate a
        # successful sighting and two confirmed misses in each group.
        for i in range(0, n, 80):
            spool.stage([arrival(j * 120 + offset, offset == 0)
                         for j in range(i, i + 80) for offset in (0, 40, 80)])
        while spool.stats["outbox"]:
            self.assertTrue(spool.drain(self.conn))
        print("backlog", spool.stats["accepted"], "passages", spool.stats["passages"],
              "seconds", round(time.monotonic()-start, 3))
        self.assertEqual(spool.stats["passages"], n)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM stop_passages").fetchone()[0], n)

    def test_failed_rebuild_rolls_back_and_retries(self):
        import compute_daily_report as report
        day = "2026-12-18"
        self.conn.executescript("""
            INSERT INTO lines(line_code,last_synced) VALUES('L','now');
            INSERT INTO routes(route_code,line_code,last_synced) VALUES('R','L','now');
            INSERT INTO trips(route_code,vehicle_no,service_date,started_at,ended_at,stop_count,computed_at)
              VALUES('R','bus','2026-12-18','2026-12-18T10:00:00+00:00',
                     '2026-12-18T10:20:00+00:00',3,'now');
            INSERT INTO daily_route_stats(route_code,service_date,computed_at)
              VALUES('R','2026-12-18','2026-12-18T23:00:00+00:00');
        """)

        def fail(conn, writes, *args):
            writes.execute("DELETE FROM trips")
            writes.execute("INSERT INTO no_such_table VALUES (1)")

        with patch.object(report, "store_route_day", fail), self.assertLogs("db"):
            report._compute_one_day(day, db.now_utc_iso(), full=True)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM trips").fetchone()[0], 1)
        self.assertEqual(report._routes_needing_recompute(self.conn, ["R"], day), ["R"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM report_retry").fetchone()[0], 1)

    def test_locked_writer(self):
        q = queue.Queue()
        for item in [arrival(0, True), arrival(40), arrival(80)]:
            q.put(item)
        for i in range(1000):
            q.put(arrival(i, stop="EMPTY"))
        done = threading.Event()
        stats = {"passages": 0}
        self.conn.execute("BEGIN IMMEDIATE")
        thread = threading.Thread(target=poller._writer_thread, args=(q, META, stats, done), daemon=True)
        thread.start()
        try:
            time.sleep(5.6)
            print("backlog during lock", q.qsize(), flush=True)
        finally:
            self.conn.rollback()
        time.sleep(1.5)
        done.set()
        thread.join(6)
        self.assertFalse(thread.is_alive())
        rows = self.conn.execute("SELECT passed_at, recorded_at FROM stop_passages").fetchall()
        print("committed passages", len(rows), stats, flush=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], (BASE + timedelta(seconds=20)).isoformat())
        self.assertEqual(stats["passages"], 1)
        self.assertEqual(q.unfinished_tasks, 0)


if __name__ == "__main__":
    unittest.main()
