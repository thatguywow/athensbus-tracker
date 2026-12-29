"""
db.py — SQLite connection helper + job-run bookkeeping.
"""

from __future__ import annotations

import sqlite3
import os
import logging
from contextlib import contextmanager
from datetime import datetime, timezone

log = logging.getLogger(__name__)

DB_PATH = os.environ.get("ATHENSBUS_DB_PATH", os.path.join(
    os.path.dirname(__file__), "..", "db", "athensbus.db"
))
SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "..", "db", "schema.sql")


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


class Writes(list):
    """Statements collected without a lock, and applied in one short transaction."""

    def execute(self, sql, params=()):
        self.append((sql, params))

    def apply(self, conn):
        for sql, params in self:
            conn.execute(sql, params)


class RouteWriter:
    """
    Writes the differences of many routes in few transactions.

    A commit waits for the disk, 45 ms on the VPS, and one update used to
    commit about 1,700 times. The poller only needs short locks, not one
    per route: at most `ROWS` statements are written under one lock.
    """
    ROWS = 2000

    def __init__(self, conn, what: str):
        self.conn, self.what, self.waiting, self.failed = conn, what, [], set()

    def add(self, route_code: str, writes: Writes):
        if writes:
            self.waiting.append((route_code, writes))
            if sum(len(w) for _, w in self.waiting) >= self.ROWS:
                self.flush()

    def fail(self, route_code: str, error):
        self.conn.rollback()
        log.warning("%s failed for %s: %s", self.what, route_code, error)
        self.failed.add(route_code)

    def _write(self, group):
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            for _, writes in group:
                writes.apply(self.conn)

    def flush(self):
        group, self.waiting = self.waiting, []
        if not group:
            return
        try:
            self._write(group)
        except Exception:
            # One bad route must not take the others with it.
            for one in group:
                try:
                    self._write([one])
                except Exception as e:
                    self.fail(one[0], e)


def ensure_schema():
    conn = get_connection()
    try:
        with open(SCHEMA_PATH, "r", encoding="utf-8") as f:
            conn.executescript(f.read())
        conn.commit()
        _migrate(conn)
        conn.commit()
    finally:
        conn.close()


def _migrate(conn):
    """Apply safe additive migrations (add columns if missing)."""
    def add_column(table, column, decl):
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        if column not in cols:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            except Exception:
                pass

    # No query looks up stop times by stop, and this index only cost space.
    conn.execute("DROP INDEX IF EXISTS idx_tst_stop")

    # Persistent median route trip duration (for departure extrapolation)
    add_column("route_rotation", "median_trip_duration_mins", "REAL")
    add_column("route_rotation", "duration_samples", "TEXT")


    # stop_passages table (exact pass times via disappearance detection)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stop_passages (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            route_code   TEXT NOT NULL,
            stop_code    TEXT NOT NULL,
            stop_type    TEXT NOT NULL,
            stop_order   INTEGER,
            vehicle_no   TEXT NOT NULL,
            passed_at    TEXT NOT NULL,
            service_date TEXT NOT NULL,
            recorded_at  TEXT NOT NULL,
            UNIQUE(route_code, stop_code, stop_order, vehicle_no, passed_at)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_passages_route_date ON stop_passages(route_code, service_date)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_passages_vehicle ON stop_passages(vehicle_no, service_date)")
    add_column("stop_passages", "stop_order", "INTEGER")

    # Normal (theoretical) timetable — the standard schedule that SHOULD run,
    # separate from the daily revised plan in scheduled_trips. Enables the
    # three-way comparison: Normal vs Daily vs Executed.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS normal_schedule (
            route_code     TEXT NOT NULL,
            schedule_date  TEXT NOT NULL,
            departure_time TEXT NOT NULL,
            sdc_code       TEXT,
            last_synced    TEXT NOT NULL,
            UNIQUE(route_code, schedule_date, departure_time)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_normal_sched_route_date ON normal_schedule(route_code, schedule_date)")

    # Persistent per-segment travel time: median minutes from the ORIGIN to each
    # near-origin stop_order, accumulated across days. Used to subtract the REAL
    # origin→stop offset when back-calculating departure (instead of assuming
    # uniform speed), eliminating the small early-bias.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS segment_times (
            route_code   TEXT NOT NULL,
            stop_order   INTEGER NOT NULL,
            median_mins  REAL,
            samples      TEXT,
            last_updated TEXT NOT NULL,
            UNIQUE(route_code, stop_order)
        )
    """)


    # Πώς προέκυψε η κάθε διέλευση. 'disappearance' = η κλασική ανίχνευση από
    # την εξαφάνιση πρόβλεψης στο getStopArrivals· 'gps' = προβολή στίγματος
    # getBusLocation πάνω στη γεωμετρία της διαδρομής. Οι δύο συνυπάρχουν στον
    # ίδιο πίνακα ώστε να συγκρίνονται στα ΙΔΙΑ δρομολόγια πριν αλλάξει
    # οτιδήποτε στην παραγωγή. Η προεπιλογή κρατά τις υπάρχουσες σειρές σωστές.
    add_column("stop_passages", "method", "TEXT DEFAULT 'disappearance'")
    add_column("vehicle_pings", "heading", "INTEGER")
    # Χρόνος στάσης στη στάση, σε δευτερόλεπτα. Προκύπτει από πάγωμα της
    # προόδου δίπλα σε στάση — πληροφορία που ο ΟΑΣΑ δεν δημοσιεύει καθόλου.
    add_column("stop_passages", "dwell_s", "REAL")
    add_column("trip_stop_times", "source_method", "TEXT")
    add_column("trips", "built_started_at", "TEXT")
    add_column("trips", "built_arrived_at", "TEXT")

    # Loop-route fix: rebuild stop_passages if its UNIQUE key predates
    # stop_order (see _migrate_passages_unique).
    _migrate_passages_unique(conn)
    # Add after any legacy table rebuild so new observations retain their anchors.
    for table in ("stop_passages", "trip_stop_times"):
        add_column(table, "gps_anchor", "TEXT")
        add_column(table, "gps_gap_s", "REAL")
        add_column(table, "gps_error_m", "REAL")
    # The legacy uniqueness migration rebuilds the table and drops its indexes.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_passages_route_time "
                 "ON stop_passages(route_code, passed_at)")

    # Καθάρισμα των συσσωρευμένων διπλών αλλαγών βάρδιας (βλ. assign_slots).
    _migrate_dedup_handoffs(conn)


def _migrate_dedup_handoffs(conn):
    """
    Ξεδιπλώνει το slot_handoffs και βάζει μοναδικό ευρετήριο.

    Το compute τρέχει ~96 φορές τη μέρα και μέχρι τώρα ΠΡΟΣΘΕΤΕ τις ίδιες
    αλλαγές βάρδιας σε κάθε πέρασμα (κανένα DELETE πουθενά), οπότε ο πίνακας
    μεγάλωνε ~240.000 σειρές/ημέρα χωρίς όριο. Εδώ κρατάμε μία εγγραφή ανά
    (διαδρομή, ημέρα, καρτελάκι, ώρα αλλαγής) και στήνουμε το ευρετήριο που
    εμποδίζει την επανεμφάνιση. Τρέχει μία φορά: μετά, το ευρετήριο υπάρχει
    και η συνάρτηση βγαίνει αμέσως.
    """
    if not conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name='slot_handoffs'").fetchone():
        return
    if conn.execute("SELECT name FROM sqlite_master WHERE type='index' "
                    "AND name='idx_sh_unique'").fetchone():
        return

    before = conn.execute("SELECT COUNT(*) c FROM slot_handoffs").fetchone()["c"]
    if before:
        # Κρατάμε το ΜΙΚΡΟΤΕΡΟ rowid κάθε ομάδας — το υπόλοιπο είναι
        # κυριολεκτικά η ίδια εγγραφή ξαναγραμμένη.
        conn.execute("""
            DELETE FROM slot_handoffs WHERE id NOT IN (
                SELECT MIN(id) FROM slot_handoffs
                GROUP BY route_code, service_date, slot_number,
                         outgoing_vehicle, incoming_vehicle, handoff_time
            )""")
        after = conn.execute("SELECT COUNT(*) c FROM slot_handoffs").fetchone()["c"]
        log.info("slot_handoffs: %d → %d σειρές (%d διπλές αφαιρέθηκαν)",
                 before, after, before - after)

    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_sh_unique ON slot_handoffs(
            route_code, service_date, slot_number,
            outgoing_vehicle, incoming_vehicle, handoff_time)""")
    conn.commit()


def _migrate_passages_unique(conn):
    """
    Rebuild stop_passages when its UNIQUE key still lacks stop_order.

    Old key: (route_code, stop_code, vehicle_no, passed_at). On LOOP routes the
    same stop_code is BOTH order 1 (origin) and order N (terminus), so the two
    rows were identical under that key and INSERT OR IGNORE silently discarded
    the terminus one — every lap lost its measured arrival. Runs once; on later
    starts the check finds the new key and does nothing.
    """
    if not conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name='stop_passages'").fetchone():
        return

    needs = True
    for idx in conn.execute("PRAGMA index_list(stop_passages)").fetchall():
        name, unique = idx[1], idx[2]
        if not unique:
            continue
        cols = [r[2] for r in conn.execute(f"PRAGMA index_info('{name}')").fetchall()]
        if "stop_order" in cols and "passed_at" in cols:
            needs = False
            break
    if not needs:
        return

    log.info("Migrating stop_passages to the stop_order-aware UNIQUE key…")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stop_passages_new (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            route_code   TEXT NOT NULL,
            stop_code    TEXT NOT NULL,
            stop_type    TEXT NOT NULL,
            stop_order   INTEGER,
            vehicle_no   TEXT NOT NULL,
            passed_at    TEXT NOT NULL,
            service_date TEXT NOT NULL,
            recorded_at  TEXT NOT NULL,
            method       TEXT NOT NULL DEFAULT 'disappearance',
            dwell_s      REAL,
            UNIQUE(route_code, stop_code, stop_order, vehicle_no, passed_at, method)
        )""")
    conn.execute("""
        INSERT INTO stop_passages_new
            (id, route_code, stop_code, stop_type, stop_order,
             vehicle_no, passed_at, service_date, recorded_at, method, dwell_s)
        SELECT id, route_code, stop_code, stop_type, stop_order,
               vehicle_no, passed_at, service_date, recorded_at, COALESCE(method,'disappearance'), dwell_s
        FROM stop_passages""")
    conn.execute("DROP TABLE stop_passages")
    conn.execute("ALTER TABLE stop_passages_new RENAME TO stop_passages")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_passages_route_date "
                 "ON stop_passages(route_code, service_date)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_passages_vehicle "
                 "ON stop_passages(vehicle_no, service_date)")
    conn.commit()
    log.info("stop_passages migration done.")


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Service day (μέρα βάρδιας) ────────────────────────────────────────────────
# The operational day runs 04:00 → 04:00 Athens time: everything before 04:00
# belongs to the PREVIOUS day's service (night buses, trips finishing after
# midnight), everything from 04:00 onward to the new day.
SERVICE_DAY_START_HOUR = 4


def athens_now(dt_utc: datetime | None = None) -> datetime:
    """Return aware Europe/Athens datetime for a UTC datetime (default: now)."""
    if dt_utc is None:
        dt_utc = datetime.now(timezone.utc)
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        return dt_utc.astimezone(ZoneInfo("Europe/Athens"))
    except Exception:
        return dt_utc


def athens_service_date(dt_utc: datetime | None = None) -> str:
    """Service date (YYYY-MM-DD) for a UTC datetime (default: now)."""
    from datetime import timedelta
    local = athens_now(dt_utc)
    return (local - timedelta(hours=SERVICE_DAY_START_HOUR)).date().isoformat()


@contextmanager
def job_run(job_name: str):
    """
    Context manager that records a job_runs row: start time, end time, status,
    and a free-form detail string. Use like:

        with job_run("poll_live") as run:
            ... do work ...
            run.detail = f"polled {n} routes, {failed} failed"
            run.status = "success"

    If the block raises, status is recorded as 'error' with the exception text,
    and the exception is re-raised (so CI step still fails visibly).
    """
    conn = get_connection()
    started_at = now_utc_iso()
    cur = conn.execute(
        "INSERT INTO job_runs (job_name, started_at, status) VALUES (?, ?, 'running')",
        (job_name, started_at),
    )
    run_id = cur.lastrowid
    conn.commit()
    conn.close()

    class _Run:
        status = "success"
        detail = ""

    run = _Run()
    try:
        yield run
    except Exception as e:
        run.status = "error"
        run.detail = f"{run.detail} | EXCEPTION: {e}".strip(" |")
        raise
    finally:
        conn = get_connection()
        conn.execute(
            "UPDATE job_runs SET finished_at = ?, status = ?, detail = ? WHERE id = ?",
            (now_utc_iso(), run.status, run.detail, run_id),
        )
        conn.commit()
        conn.close()
