"""Old details go, everything the site and Excel show stays, and a full disk changes nothing."""
import datetime as dt
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
FOLDER = tempfile.mkdtemp()
PATH = os.path.join(FOLDER, "a.db")
os.environ["ATHENSBUS_DB_PATH"] = PATH
import db  # noqa: E402
import purge_details  # noqa: E402

db.DB_PATH = PATH
ENV = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
DETAILS = ("trips", "trip_stop_times", "vehicle_departures", "slot_assignments", "scheduled_trips")
FULL_DISK = ("import collections, runpy, shutil, sys; "
             "shutil.disk_usage = lambda p: collections.namedtuple('U', 'total used free')(1, 1, 1000); "
             "sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')")


def rows(sql):
    conn = sqlite3.connect(PATH)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def state():
    return [rows(f"SELECT COUNT(*), MAX(rowid) FROM {t}") for t in (*DETAILS, "vehicle_activity", "sqlite_sequence")]


def script(name, *args, full=False):
    head = [sys.executable, *(("-c", FULL_DISK) if full else ()), os.path.join(HERE, name)]
    return subprocess.run([*head, *args], capture_output=True, text=True, encoding="utf-8", env=ENV)


class Storage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.ensure_schema()
        conn = db.get_connection()
        now, today = db.now_utc_iso(), dt.date.fromisoformat(db.athens_service_date())
        conn.execute("INSERT INTO lines(line_code,descr,last_synced) VALUES('1','x',?)", (now,))
        conn.execute("INSERT INTO routes(route_code,line_code,descr,last_synced) VALUES('r','1','x',?)", (now,))
        for n in range(60):
            day = (today - dt.timedelta(days=n)).isoformat()
            conn.execute("INSERT INTO scheduled_trips(route_code,schedule_date,departure_time,last_synced) "
                         "VALUES('r',?,'10:00:00',?)", (day, now))
            conn.execute("INSERT INTO vehicle_activity(vehicle_no,service_date,route_code,trip_count,computed_at) "
                         "VALUES('1',?,'r',1,?)", (day, now))
            for trip in (None, *range(20)):
                if trip is not None:
                    trip = conn.execute(
                        "INSERT INTO trips(route_code,vehicle_no,service_date,started_at,ended_at,stop_count,"
                        "computed_at) VALUES('r','1',?,?,?,3,?)", (day, now, now, now)).lastrowid
                    conn.executemany("INSERT INTO trip_stop_times(trip_id,stop_code,stop_order,passed_at) "
                                     "VALUES(?,'s',?,?)", [(trip, o, now) for o in range(3)])
                    conn.execute("INSERT INTO slot_assignments(trip_id,route_code,service_date,slot_number,"
                                 "computed_at) VALUES(?,'r',?,1,?)", (trip, day, now))
                conn.execute("INSERT INTO vehicle_departures(vehicle_no,route_code,service_date,departed_at,"
                             "trip_id,computed_at) VALUES('1','r',?,?,?,?)", (day, now, trip, now))
        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(FOLDER, ignore_errors=True)

    def test_storage(self):
        conn = db.get_connection()
        kept = purge_details.DETAIL_DAYS + 1
        self.assertGreater(kept, purge_details.SITE_DAYS)
        self.assertEqual(purge_details.purge(conn, max_trips=100), 500)
        self.assertEqual(purge_details.purge(conn), (60 - kept) * 20 - 500)
        for table, per_day in zip(DETAILS, (20, 60, 21, 20, 1)):
            self.assertEqual(rows(f"SELECT COUNT(*) FROM {table}")[0][0], kept * per_day, table)
        self.assertEqual(rows("SELECT COUNT(*) FROM vehicle_activity"), [(60,)])
        self.assertEqual(rows("PRAGMA foreign_key_check"), [])

        before = state()
        self.assertNotEqual(script("vacuum_db.py").returncode, 0, "must refuse while in use")
        conn.close()
        self.assertNotEqual(script("vacuum_db.py", full=True).returncode, 0, "must refuse on a full disk")
        self.assertEqual(state(), before)
        shrink = script("vacuum_db.py", "--keep")
        self.assertEqual(shrink.returncode, 0, shrink.stderr)
        self.assertEqual(state(), before)
        self.assertTrue(os.path.exists(PATH + ".old"))
        self.assertFalse(os.path.exists(PATH + ".new"))

        out = os.path.join(FOLDER, "backups")
        self.assertEqual(script("backup_db.py", out).returncode, 0)
        self.assertNotEqual(script("backup_db.py", out, full=True).returncode, 0)
        self.assertEqual([f[-6:] for f in os.listdir(out)], [".db.gz"])


if __name__ == "__main__":
    unittest.main()
