"""
test_service_date.py — regression tests for B4 (single 04:00->04:00 Athens service day).

Run:
    python scripts/test_service_date.py
"""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))

import db
import generate_site_data
import run_hourly
import sync_schedules


class ServiceDateTest(unittest.TestCase):
    def test_flip_at_04_athens_summer_utc_plus_3(self):
        # 2026-08-02 03:59:59+03:00 == 2026-08-02 00:59:59 UTC -> still 2026-08-01
        before = datetime(2026, 8, 2, 0, 59, 59, tzinfo=timezone.utc)
        self.assertEqual(db.athens_service_date(before), "2026-08-01")

        # 2026-08-02 04:00:00+03:00 == 2026-08-02 01:00:00 UTC -> flips to 2026-08-02
        at_flip = datetime(2026, 8, 2, 1, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(db.athens_service_date(at_flip), "2026-08-02")

        # 2026-08-01 21:30:00 UTC == 2026-08-02 00:30:00+03:00 -> still 2026-08-01
        utc_prev_day_athens_next = datetime(2026, 8, 1, 21, 30, 0, tzinfo=timezone.utc)
        self.assertEqual(db.athens_service_date(utc_prev_day_athens_next), "2026-08-01")

    def test_flip_at_04_athens_winter_utc_plus_2(self):
        # 2026-01-15 03:59:59+02:00 == 2026-01-15 01:59:59 UTC -> 2026-01-14
        before = datetime(2026, 1, 15, 1, 59, 59, tzinfo=timezone.utc)
        self.assertEqual(db.athens_service_date(before), "2026-01-14")

        # 2026-01-15 04:00:00+02:00 == 2026-01-15 02:00:00 UTC -> 2026-01-15
        at_flip = datetime(2026, 1, 15, 2, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(db.athens_service_date(at_flip), "2026-01-15")

    def test_dst_transitions_around_04_boundary(self):
        # Spring forward 2026-03-29: 02:59 EET -> 04:00 EEST happens at 01:00 UTC!
        # At 00:59 UTC it is 02:59 EET -> 2026-03-28
        self.assertEqual(
            db.athens_service_date(datetime(2026, 3, 29, 0, 59, 59, tzinfo=timezone.utc)),
            "2026-03-28",
        )
        # At 01:00 UTC it jumps straight to 04:00 EEST -> 2026-03-29
        self.assertEqual(
            db.athens_service_date(datetime(2026, 3, 29, 1, 0, 0, tzinfo=timezone.utc)),
            "2026-03-29",
        )

        # Fall back 2026-10-25: 03:59 EEST (first 03:xx) -> 03:00 EET (second 03:xx) -> 04:00 EET at 02:00 UTC
        # At 00:59 UTC = 03:59 EEST -> 2026-10-24
        self.assertEqual(
            db.athens_service_date(datetime(2026, 10, 25, 0, 59, 59, tzinfo=timezone.utc)),
            "2026-10-24",
        )
        # At 01:30 UTC = 03:30 EET (second pass) -> STILL 2026-10-24
        self.assertEqual(
            db.athens_service_date(datetime(2026, 10, 25, 1, 30, 0, tzinfo=timezone.utc)),
            "2026-10-24",
        )
        # At 02:00 UTC = 04:00 EET -> 2026-10-25
        self.assertEqual(
            db.athens_service_date(datetime(2026, 10, 25, 2, 0, 0, tzinfo=timezone.utc)),
            "2026-10-25",
        )

    def test_run_hourly_uses_athens_service_date(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE scheduled_trips (schedule_date TEXT)")
        conn.execute("INSERT INTO scheduled_trips VALUES ('2026-08-01')")
        # Even if host date.today() would be 2026-08-02 (at 01:30 Athens),
        # service_date is 2026-08-01.
        with mock.patch.object(db, "athens_service_date", return_value="2026-08-01"):
            self.assertTrue(run_hourly.schedule_already_synced_today(conn))
        with mock.patch.object(db, "athens_service_date", return_value="2026-08-02"):
            self.assertFalse(run_hourly.schedule_already_synced_today(conn))
        conn.close()

    def test_generate_site_data_uses_athens_service_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_out = generate_site_data.OUT_DIR
            old_db_path = db.DB_PATH
            try:
                generate_site_data.OUT_DIR = tmp
                db_file = os.path.join(tmp, "test.db")
                db.DB_PATH = db_file
                db.ensure_schema()
                conn = db.get_connection()
                conn.execute(
                    "INSERT INTO daily_route_stats "
                    "(route_code, service_date, actual_trip_count, scheduled_trip_count, "
                    " distinct_vehicles, computed_at) VALUES ('R1', '2026-08-01', 1, 1, 1, '2026-08-02T00:10:00Z')"
                )
                conn.commit()
                conn.close()

                # Between 00:00 and 04:00 Athens on 2026-08-02, service date is 2026-08-01.
                with mock.patch.object(db, "athens_service_date", return_value="2026-08-01"):
                    generate_site_data.main()

                self.assertTrue(os.path.exists(os.path.join(tmp, "2026-08-01", "summary.json")))
            finally:
                generate_site_data.OUT_DIR = old_out
                db.DB_PATH = old_db_path

    def test_sync_schedules_now_key_uses_athens_now(self):
        # 01:30 Athens -> key is (24+1)*60 + 30 = 1530, so 23:50 (1430) is in the past
        athens_0130 = db.athens_now(datetime(2026, 8, 1, 22, 30, 0, tzinfo=timezone.utc))
        with mock.patch.object(db, "athens_now", return_value=athens_0130):
            self.assertEqual(sync_schedules._now_key(), 25 * 60 + 30)


if __name__ == "__main__":
    unittest.main(verbosity=2)
