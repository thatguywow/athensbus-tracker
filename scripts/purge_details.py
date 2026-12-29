"""
purge_details.py — forgets the details of days that have left the site.

The site and its Excel export read finished files (docs/data), a rolling window
of SITE_DAYS. Once a day has left that window nothing reads its trips, stop
times, departures, slots and timetable any more, but they were four fifths of
the database. Daily totals, handoffs and the vehicles of each day are small and
stay forever.

compute_daily_report runs this after every cycle. By hand, everything at once:
    python scripts/purge_details.py
"""

from __future__ import annotations

import logging
import time
from datetime import date, timedelta

import db
from generate_site_data import SITE_DAYS

log = logging.getLogger("purge_details")

# The site can still rebuild a day inside its window, and the timetable sync
# compares with the last 28 days.
DETAIL_DAYS = max(SITE_DAYS, 28) + 1
BATCH = 500


def cutoff_day() -> str:
    today = date.fromisoformat(db.athens_service_date())
    return (today - timedelta(days=DETAIL_DAYS)).isoformat()


def purge(conn, max_trips: int | None = None) -> int:
    """Delete in short transactions, so the poller never waits long."""
    cutoff = cutoff_day()
    done = 0
    while max_trips is None or done < max_trips:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM trips WHERE service_date<? ORDER BY service_date LIMIT ?",
            (cutoff, BATCH))]
        if not ids:
            break
        marks = ",".join("?" * len(ids))
        for table in ("trip_stop_times", "vehicle_departures", "slot_assignments"):
            conn.execute(f"DELETE FROM {table} WHERE trip_id IN ({marks})", ids)
        conn.execute(f"DELETE FROM trips WHERE id IN ({marks})", ids)
        conn.commit()
        done += len(ids)
        time.sleep(0.02)
    # Departures of a trip that was removed as a duplicate have no trip number.
    while conn.execute(
            "DELETE FROM vehicle_departures WHERE id IN (SELECT id FROM vehicle_departures "
            "WHERE service_date<? AND trip_id IS NULL LIMIT 5000)", (cutoff,)).rowcount:
        conn.commit()
    conn.commit()
    for i, row in enumerate(conn.execute("SELECT route_code FROM routes").fetchall()):
        conn.execute("DELETE FROM scheduled_trips WHERE route_code=? AND schedule_date<?",
                     (row[0], cutoff))
        if i % 20 == 0:
            conn.commit()
    conn.commit()
    return done


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    db.ensure_schema()
    conn = db.get_connection()
    try:
        t0 = time.time()
        n = purge(conn)
        log.info("%d trips before %s removed in %.0fs", n, cutoff_day(), time.time() - t0)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
