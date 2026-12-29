"""Searches the recalculation repeats must use an index, never read a whole table."""
import sqlite3
import unittest
from pathlib import Path

SCHEMA = Path(__file__).parent.parent / "db" / "schema.sql"
SEARCHES = {
    "deleted trip, foreign key": "SELECT 1 FROM vehicle_departures WHERE trip_id=1",
    "trips of a day": "SELECT * FROM trips WHERE service_date='d'",
    "slots of a day": "SELECT * FROM slot_assignments WHERE service_date='d'",
    "expired passages": "DELETE FROM stop_passages WHERE passed_at<'d'",
    "stop times of a day": "SELECT x.passed_at FROM trip_stop_times x JOIN trips t ON t.id=x.trip_id "
                           "WHERE t.service_date IN ('a','b','c') AND x.method='passage'",
}


class IndexTest(unittest.TestCase):
    def test_no_search_reads_a_whole_table(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.executescript(SCHEMA.read_text(encoding="utf-8"))
        for name, sql in SEARCHES.items():
            with self.subTest(name):
                plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]
                self.assertFalse([p for p in plan if p.startswith("SCAN")], plan)


if __name__ == "__main__":
    unittest.main()
