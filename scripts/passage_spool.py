"""Durable, single-consumer handoff between polling and report SQLite writes."""
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta

import db

INSERT = """
    INSERT INTO stop_passages
    (route_code, stop_code, stop_type, stop_order, vehicle_no,
     passed_at, service_date, method, dwell_s, gps_anchor, gps_gap_s, gps_error_m, recorded_at)
    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
    ON CONFLICT DO NOTHING
"""
PROMOTE = """
    INSERT INTO stop_promotions(route_code,stop_code,seen_at) VALUES (?,?,?)
    ON CONFLICT(route_code,stop_code) DO UPDATE SET seen_at=excluded.seen_at
    WHERE excluded.seen_at > stop_promotions.seen_at
"""


class PassageSpool:
    """Commit detector state and its outputs together, then deliver at least once.

    Only the writer thread touches this file. A crash after report commit and
    before local acknowledgement replays the batch using the natural keys.
    """
    def __init__(self, path, meta, guard_minutes, trust_minutes, stats):
        self.meta = meta
        self.guard = timedelta(minutes=guard_minutes)
        self.trust = trust_minutes
        self.stats = stats
        for key in ("passages", "gps_written", "busy", "duplicates", "stale_polls",
                    "outbox", "oldest_s", "write_errors", "accepted"):
            stats.setdefault(key, 0)
        try:
            self._open(path)
        except sqlite3.DatabaseError as exc:
            if isinstance(exc, sqlite3.OperationalError):
                raise                       # disk or lock trouble, the file itself is fine
            # Set a damaged file aside. Otherwise every restart would fail on it.
            logging.getLogger("local_poller").error("Collector file damaged, starting a new one: %s", exc)
            self.store.close()
            for end in ("", "-wal", "-shm"):
                if os.path.exists(path + end):
                    os.replace(path + end, f"{path}.damaged{end}")
            self._open(path)

    def _open(self, path):
        self.store = sqlite3.connect(path)
        self.store.execute("PRAGMA journal_mode=WAL")
        self.store.execute("PRAGMA synchronous=FULL")
        if self.store.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise sqlite3.DatabaseError("damaged pages")
        self.store.executescript("""
            CREATE TABLE IF NOT EXISTS detector(
                stop TEXT PRIMARY KEY, polled TEXT NOT NULL, state TEXT NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS outbox(
                id INTEGER PRIMARY KEY, created REAL NOT NULL, payload TEXT NOT NULL
            );
        """)
        self.refresh()

    def refresh(self):
        oldest = self.store.execute("SELECT created FROM outbox ORDER BY id LIMIT 1").fetchone()
        self.stats["outbox"] = self.store.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        self.stats["oldest_s"] = round(max(0, time.time() - oldest[0]), 1) if oldest else 0

    def stage(self, items):
        passages, promotions = [], {}
        with self.store:
            for item in items:
                if item[0] == "gps":
                    passages.extend(item[1])
                    continue
                if item[0] != "arrival":
                    raise ValueError(f"Unknown collector item {item[0]}")
                _, stop, current, polled, close = item
                if self._observe(stop, current, polled, passages):
                    for route in close:
                        promotions[route, stop] = polled
            if passages or promotions:
                payload = [passages, [[r, s, t] for (r, s), t in promotions.items()]]
                self.store.execute("INSERT INTO outbox(created,payload) VALUES (?,?)",
                                   (time.time(), json.dumps(payload, separators=(",", ":"))))
        self.stats["accepted"] += len(items)
        self.refresh()

    def _observe(self, stop, current, polled, passages):
        now = datetime.fromisoformat(polled)
        previous = self.store.execute(
            "SELECT polled,state FROM detector WHERE stop=?", (stop,)).fetchone()
        pending = {}
        if previous:
            last = datetime.fromisoformat(previous[0])
            if now <= last:
                self.stats["stale_polls"] += 1
                return False
            if now - last <= self.guard:
                vehicles, missing = json.loads(previous[1])
                # A failed request never enters the detector. Two successful
                # misses are required, with no route change counted as a miss.
                for veh, (route, minutes, seen_iso) in missing.items():
                    seen = datetime.fromisoformat(seen_iso)
                    if veh in current or now - seen > self.guard or not 0 <= minutes <= self.trust:
                        continue
                    passed = seen + timedelta(minutes=minutes)
                    if passed > last:
                        passed = seen + (last - seen) / 2
                    for rc, kind, order in self.meta.get(stop, ()):
                        if rc == route:
                            passages.append((rc, stop, kind, order, veh, passed.isoformat(),
                                             db.athens_service_date(passed), "disappearance", None))
                for veh, info in vehicles.items():
                    if veh not in current:
                        pending[veh] = (info["route_code"], info["btime2"], previous[0])
        self.store.execute("""
            INSERT INTO detector(stop,polled,state) VALUES (?,?,?)
            ON CONFLICT(stop) DO UPDATE SET polled=excluded.polled,state=excluded.state
        """, (stop, polled, json.dumps([current, pending], separators=(",", ":"))))
        return True

    def drain(self, target):
        """Try one bounded transaction. Leave the outbox intact on any failure."""
        batches = self.store.execute(
            "SELECT id,payload FROM outbox ORDER BY id LIMIT 60").fetchall()
        if not batches:
            return True
        decoded = [json.loads(row[1]) for row in batches]
        inserted = gps = duplicates = 0
        try:
            with target:
                target.execute("BEGIN IMMEDIATE")
                # Late arrivals must invalidate reports computed while queued.
                recorded = db.now_utc_iso()
                for passages, promotions in decoded:
                    for p in passages:
                        # Prediction events and pre-upgrade GPS outboxes have
                        # nine fields. Never guess an anchor on replay.
                        if len(p) == 9:
                            p = [*p, None, None, None]
                        try:
                            count = target.execute(INSERT, (*p, recorded)).rowcount
                        except sqlite3.IntegrityError as exc:
                            if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_NOTNULL:
                                raise
                            # Can never be saved. It must not block the rows behind it.
                            logging.getLogger("local_poller").error("row refused: %s %s", exc, p)
                            self.stats["write_errors"] += 1
                            continue
                        inserted += count
                        gps += count if p[7] == "gps" else 0
                        duplicates += 1 - count
                    target.executemany(PROMOTE, promotions)
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 255
            if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                self.stats["write_errors"] += 1
                raise
            self.stats["busy"] += 1
            self.refresh()
            return False
        with self.store:
            self.store.execute("DELETE FROM outbox WHERE id<=?", (batches[-1][0],))
        self.stats["passages"] += inserted - gps
        self.stats["gps_written"] += gps
        self.stats["duplicates"] += duplicates
        self.refresh()
        return True

    def close(self):
        self.store.close()
