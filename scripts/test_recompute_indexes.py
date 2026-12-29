"""Local SQLite regression and benchmark. Never opens the configured tracker DB."""
import sqlite3
import statistics
import time
from pathlib import Path

SCHEMA = (Path(__file__).resolve().parents[1] / "db/schema.sql").read_text(encoding="utf8")
DELETE = "DELETE FROM trips WHERE route_code=? AND service_date=?"
CLEAN = "DELETE FROM vehicle_departures WHERE route_code=? AND service_date=?"
WINDOW = "SELECT * FROM stop_passages WHERE route_code=? AND passed_at>=? AND passed_at<?"


def plan(c, sql):
    return " ".join(row[-1] for row in c.execute("EXPLAIN QUERY PLAN " + sql, [None]*sql.count("?")))


def test_plans():
    with sqlite3.connect(":memory:") as c:
        c.execute("PRAGMA foreign_keys=ON")
        c.executescript(SCHEMA)
        assert "idx_vd_trip" in plan(c, DELETE)
        assert "idx_vd_route_date" in plan(c, CLEAN)
        assert "idx_passages_route_time" in plan(c, WINDOW)


def test_legacy_migration():
    import db
    with sqlite3.connect(":memory:") as c:
        c.execute("PRAGMA foreign_keys=ON")
        start = SCHEMA.index("    method TEXT NOT NULL DEFAULT 'disappearance'")
        end = SCHEMA.index("\n);", start)
        old = SCHEMA[:start]+"    UNIQUE(route_code, stop_code, vehicle_no, passed_at)"+SCHEMA[end:]
        c.executescript(old)
        c.execute("ALTER TABLE stop_passages ADD COLUMN method TEXT")
        c.execute("ALTER TABLE stop_passages ADD COLUMN dwell_s REAL")
        c.execute("INSERT INTO stop_passages VALUES (42,'r','s','origin',1,'bus','t','day','t','gps',45)")
        c.commit()
        c.row_factory = sqlite3.Row
        db._migrate(c)
        db._migrate(c)
        c.row_factory = None
        assert c.execute("SELECT id,method,dwell_s FROM stop_passages").fetchall() == [(42,'gps',45)]
        assert "idx_passages_route_time" in plan(c, WINDOW)
        assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def benchmark():
    c = sqlite3.connect(":memory:")
    c.execute("PRAGMA foreign_keys=ON")
    c.executescript(SCHEMA)
    c.executescript("""
        DROP INDEX idx_vd_trip;
        DROP INDEX idx_vd_route_date;
        WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i<100000)
        INSERT INTO trips(id,route_code,vehicle_no,service_date,started_at,ended_at,
                          terminus_arrived_at,stop_count,computed_at) SELECT i, CASE WHEN i<=40 THEN 'A' ELSE 'B' END,
            'v', 'day', 'start', 'end', NULL, 5, 'now' FROM seq;
        INSERT INTO vehicle_departures SELECT id,vehicle_no,route_code,service_date,started_at,id,computed_at FROM trips;
    """)
    for mode in ("original", "indexed"):
        if mode == "indexed":
            c.executescript(SCHEMA)
        durations = []
        for _ in range(5):
            c.execute("BEGIN")
            start = time.perf_counter()
            for statement in (CLEAN, DELETE):
                count = c.execute(statement, ("A","day")).rowcount
                assert count == 40
            durations.append(time.perf_counter()-start)
            c.rollback()
        print(mode, round(statistics.median(durations)*1000,3), "ms", plan(c, DELETE))
    c.close()


if __name__ == "__main__":
    test_plans()
    test_legacy_migration()
    benchmark()
