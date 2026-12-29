"""Continuous stop polling with optional GPS and durable local staging.

Run scripts/local_poller.py after the initial master-data sync.
"""

from __future__ import annotations

import os
import logging
import sqlite3
import signal
from logging.handlers import RotatingFileHandler
import sys
import time
import queue
import threading
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import db
from passage_spool import PassageSpool
import oasa_client as oasa

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler("local_poller.log", maxBytes=5_000_000, backupCount=2, encoding="utf-8"),
    ],
)
log = logging.getLogger("local_poller")

# ── Two-speed spread poller ─────────────────────────────────────────────────
# Edge stops are polled round-robin as fast as TARGET_RATE allows. The feeder
# self-paces to the workers, so the queue never backs up.
EDGE_DEPTH      = 3      # first/last K stops per route (where accuracy matters)
ENABLE_MIDDLE   = False  # also poll middle stops (fragkakis-style); off until needed
# Ρυθμιζόμενο χωρίς επεξεργασία κώδικα: ATHENSBUS_TARGET_RATE.
# ΜΕΤΡΗΣΗ (scripts/probe_rate_limits.py): το ποσοστό 403 ανά ρυθμό είναι
#   10/s → 0.0%   20/s → 0.2%   30/s → 1.1%   45/s → 4.3%
# Δηλαδή στα 55/s ένα αισθητό ποσοστό των κλήσεων απορρίπτεται — και κάθε
# χαμένη κλήση είναι μια χαμένη ευκαιρία να δούμε μια εξαφάνιση, άρα χαμένη
# διέλευση. Ο υψηλός ρυθμός ΚΟΣΤΙΖΕΙ δεδομένα αντί να τα αγοράζει.
# Ιστορικό της τιμής: 25 → 40 → 55, αφού η διόρθωση TLS έριξε το CPU του poller
# από 89% σε 19% ενός πυρήνα. Η αύξηση δικαιολογήθηκε τότε από το CPU — αλλά το
# CPU δεν ήταν ποτέ ο περιοριστικός παράγοντας· ο ΟΑΣΑ ήταν.
TARGET_RATE     = float(os.environ.get("ATHENSBUS_TARGET_RATE", "55"))

# GPS stays opt-in until it passes the full-day comparison. It has its own
# limiter, so the total is TARGET_RATE + GPS_RATE.
GPS_RATE = float(os.environ.get("ATHENSBUS_GPS_RATE", "0"))
STOP_WORKERS = 24
DISAPPEAR_GUARD_MINS = 10
PASS_TRUST_MINS      = 5     # a disappearance counts as a passage only if the
                             # vehicle was ≤ this close (btime2) when last seen;
                             # further away = withdrawn/cancelled, not passed
SAVE_EVERY_SECS      = 1.0   # one safe disk write per second (45 ms on the VPS)
LOG_EVERY_SECS       = 60
JOB_RUN_EVERY_SECS   = 900   # job_runs εγγραφή κάθε 15' (το log μένει ανά λεπτό)

ORIGIN_DEPTH_MAX = 8     # πόσο βαθιά ψάχνουμε αποδοτικές στάσεις στην αφετηρία
YIELD_KEEP       = 0.30  # διελεύσεις/δρομολόγιο ≥ αυτό ⇒ η στάση κρατιέται
YIELD_DROP       = 0.10  # < αυτό (μετρημένο) ⇒ υποβιβασμός σε scout
MIN_TRIPS_FOR_YIELD = 5  # λιγότερα δρομολόγια 7 ημερών ⇒ δεν κρίνουμε ακόμα
SCOUT_EVERY      = 10    # οι υποβιβασμένες στάσεις ελέγχονται 1 κύκλο στους 10
SCOUT_PROMOTE_BTIME = 2  # #8: scout στάση που δείχνει όχημα ≤2′ μακριά αποδεικνύει
                         # ότι δουλεύει ⇒ προάγεται αμέσως (η αραιή δειγματοληψία
                         # δεν θα την άφηνε ποτέ να περάσει το κατώφλι απόδοσης)

CHECKPOINT_DEPTH = EDGE_DEPTH   # get_terminus_stops uses this


def measure_origin_yield(conn, days: int = 7) -> dict:
    """
    (route_code, stop_code) → passages per trip over the last `days`.

    Some terminals publish no departure predictions at all: on lines 815, Α5,
    224, 140, Α8… the origin stop yields ZERO passages while the terminus
    yields hundreds, so 24-36% of their trips have no observed departure. The
    stop is polled thousands of times a day for nothing. This metric lets the
    poller spend that budget on the first stops that DO answer.

    Keyed on stop_code (not stop_order) so a route reshuffle cannot corrupt the
    history.
    """
    trips = {r["route_code"]: r["n"] for r in conn.execute("""
        SELECT route_code, COUNT(*) n FROM trips
        WHERE service_date >= date('now', ?) GROUP BY route_code
    """, (f"-{days} day",))}
    out: dict[tuple, float] = {}
    # ΜΟΝΟ διελεύσεις από ανίχνευση εξαφάνισης. Η μετρική απαντά «αποδίδει
    # ΑΥΤΗ η στάση όταν τη ρωτάμε με getStopArrivals;» — και το GPS παράγει
    # διελεύσεις για ΚΑΘΕ στάση ανεξάρτητα από το τι απαντά το getStopArrivals.
    # Χωρίς το φίλτρο, μια σιωπηλή αφετηρία θα φαινόταν ξαφνικά παραγωγική,
    # ο poller θα την προήγαγε πίσω στην κύρια λίστα, και θα ξόδευε πάλι
    # χιλιάδες κλήσεις τη μέρα σε μια στάση που δεν απαντά ποτέ.
    for r in conn.execute("""
        SELECT route_code, stop_code, COUNT(*) n FROM stop_passages
        WHERE passed_at >= date('now', ?)
          AND COALESCE(method,'disappearance') = 'disappearance'
        GROUP BY route_code, stop_code
    """, (f"-{days} day",)):
        t = trips.get(r["route_code"], 0)
        if t >= MIN_TRIPS_FOR_YIELD:
            out[(r["route_code"], r["stop_code"])] = r["n"] / t
    # `judgeable`: routes with enough trips for a silent stop to MEAN something.
    judgeable = {rc for rc, n in trips.items() if n >= MIN_TRIPS_FOR_YIELD}
    promoted = {(r["route_code"], r["stop_code"]) for r in conn.execute(
        "SELECT route_code, stop_code FROM stop_promotions "
        "WHERE seen_at >= date('now', ?)", (f"-{days} day",))}
    return {"yield": out, "judgeable": judgeable, "promoted": promoted}


def select_origin_stops(conn, route_code: str, lo: int, hi: int,
                        metrics: dict) -> tuple[list, list]:
    """
    Choose which origin-side stops to poll for one route: (main, scout).

    Key distinction: a stop inside the CURRENTLY polled depth (first EDGE_DEPTH)
    with no passages has been asked thousands of times and answered nothing —
    that is a MEASURED zero, not missing data. Stops beyond that depth have
    never been polled, so they are unknown and worth exploring.

    • main  — first EDGE_DEPTH stops that either produce passages (≥ YIELD_KEEP)
      or are still unexplored.
    • scout — stops measured dead. Polled once every SCOUT_EVERY cycles so they
      return automatically if OASA starts publishing departures there.

    A route whose origin side is entirely unexplored keeps the classic
    first-EDGE_DEPTH choice, so a fresh install behaves exactly as before.
    """
    cands = [(r["stop_code"], r["stop_order"]) for r in conn.execute(
        "SELECT stop_code, stop_order FROM stops WHERE route_code=? "
        "AND stop_order>=? AND stop_order<=? ORDER BY stop_order",
        (route_code, lo, min(lo + ORIGIN_DEPTH_MAX - 1, hi)))]
    if not cands:
        return [], []

    yields = metrics.get("yield", {})
    judgeable = route_code in metrics.get("judgeable", set())
    promoted = metrics.get("promoted", set())
    polled_depth = lo + EDGE_DEPTH - 1
    scored = []
    for sc, order in cands:
        y = yields.get((route_code, sc))
        if y is None and order <= polled_depth and judgeable:
            # Polled all week on a route that ran trips, yet silent ⇒ measured
            # dead. Without `judgeable` a quiet route would look dead too.
            y = 0.0
        scored.append((sc, order, y))

    # Nothing measurable yet (no trips in the window) → classic behaviour.
    if all(y is None for _sc, _o, y in scored):
        return [sc for sc, _o in cands[:EDGE_DEPTH]], []

    main, scout = [], []
    for sc, _order, y in scored:
        if len(main) >= EDGE_DEPTH:
            if y is not None and y < YIELD_DROP:
                scout.append(sc)
            continue
        if (route_code, sc) in promoted or y is None or y >= YIELD_KEEP:
            main.append(sc)            # promoted by evidence, productive, or unexplored
        else:
            scout.append(sc)           # measured dead → scout only
    if not main:                       # never leave a route unwatched
        main = [sc for sc, _o in cands[:EDGE_DEPTH]]
        scout = []
    return main, scout


def get_terminus_stops(conn) -> list[dict]:
    """
    Return the first CHECKPOINT_DEPTH and last CHECKPOINT_DEPTH stops of each
    route. Near-origin stops let us back-calculate the true departure time
    (the origin itself gives no arrival prediction on non-circular routes),
    and near-terminus stops give the arrival time.

    The origin side is chosen ADAPTIVELY (see select_origin_stops): dead
    terminals are demoted to a low-frequency scout list and the freed budget
    goes to the first stops that answer. The terminus side is unchanged — it
    works everywhere.
    """
    metrics = measure_origin_yield(conn)
    rows = conn.execute("""
        SELECT route_code,
               MIN(stop_order) AS first_order,
               MAX(stop_order) AS last_order,
               COUNT(*)        AS n
        FROM stops GROUP BY route_code
    """).fetchall()

    checkpoints = []
    scouts = []
    for r in rows:
        lo, hi, n = r["first_order"], r["last_order"], r["n"]
        if n < 3:
            continue
        rc = r["route_code"]
        main_codes, scout_codes = select_origin_stops(conn, rc, lo, hi, metrics)
        order_of = {row["stop_code"]: row["stop_order"] for row in conn.execute(
            "SELECT stop_code, stop_order FROM stops WHERE route_code=?", (rc,))}

        for sc in main_codes:
            order = order_of.get(sc, lo)
            checkpoints.append({
                "route_code": rc, "stop_code": sc,
                "stop_type": "origin" if order == lo else "near_origin",
                "stop_order": order,
            })
        for sc in scout_codes:
            order = order_of.get(sc, lo)
            scouts.append({
                "route_code": rc, "stop_code": sc,
                "stop_type": "origin" if order == lo else "near_origin",
                "stop_order": order,
            })

        # terminus side: unchanged
        for k in range(CHECKPOINT_DEPTH):
            order = hi - k
            if order < lo or order in (order_of.get(sc) for sc in main_codes):
                continue
            sc = conn.execute(
                "SELECT stop_code FROM stops WHERE route_code=? AND stop_order=?",
                (rc, order)).fetchone()
            if not sc:
                continue
            checkpoints.append({
                "route_code": rc, "stop_code": sc["stop_code"],
                "stop_type": "terminus" if order == hi else "near_terminus",
                "stop_order": order,
            })
    return checkpoints, scouts


def get_middle_stops(conn) -> list[dict]:
    """All stops that are NOT edges (between first EDGE_DEPTH and last EDGE_DEPTH)."""
    rows = conn.execute("""
        SELECT route_code, MIN(stop_order) AS lo, MAX(stop_order) AS hi
        FROM stops GROUP BY route_code
    """).fetchall()
    out = []
    for r in rows:
        lo, hi = r["lo"], r["hi"]
        srows = conn.execute(
            "SELECT stop_order, stop_code FROM stops WHERE route_code=? ORDER BY stop_order",
            (r["route_code"],)).fetchall()
        for s in srows:
            o = s["stop_order"]
            if lo + EDGE_DEPTH <= o <= hi - EDGE_DEPTH:
                out.append({"route_code": r["route_code"], "stop_code": s["stop_code"],
                            "stop_type": "middle", "stop_order": o})
    return out


def build_stop_meta(stops: list[dict]) -> dict:
    """stop_code -> [(route_code, stop_type, stop_order), ...]"""
    meta: dict[str, list] = defaultdict(list)
    for s in stops:
        meta[s["stop_code"]].append((s["route_code"], s["stop_type"], s["stop_order"]))
    return dict(meta)


def _feeder(cycle_stops: list[str], work_q: queue.Queue, stop_event: threading.Event,
            scout_stops: list[str] | None = None):
    """
    Round-robin feed: hand the next stop to the workers, blocking when the small
    work queue is full. This makes the poll rate self-pace to actual worker
    throughput — the queue never backs up, and each stop is polled every
    (len(cycle_stops) / effective_rate) seconds, automatically.
    """
    if not cycle_stops:
        return
    scout_stops = scout_stops or []
    i, n, passes = 0, len(cycle_stops), 0
    while not stop_event.is_set():
        try:
            work_q.put(cycle_stops[i % n], timeout=1.0)
            i += 1
            if i % n == 0:                       # completed a full cycle
                passes += 1
                if scout_stops and passes % SCOUT_EVERY == 0:
                    # Demoted stops get one pass in SCOUT_EVERY: if OASA starts
                    # publishing departures there, the yield rises and they are
                    # promoted back on the next rebuild. ~1% of the budget.
                    for sc in scout_stops:
                        if stop_event.is_set():
                            break
                        work_q.put(sc, timeout=1.0)
        except queue.Full:
            continue


class RateLimiter:
    """
    At most `rate` requests per second across all threads, and a count of what
    came back. The bucket holds few tokens, because OASA dislikes bursts.
    """
    BURST_CAP = 5.0
    REFUSED = ("403", "429")

    def __init__(self, rate: float):
        self.rate = float(rate)
        self.cap = max(1.0, min(self.rate, self.BURST_CAP))   # below 1 nothing ever starts
        self.allowance = self.cap
        self.last = time.monotonic()
        self.lock = threading.Lock()
        self.counts = Counter()

    def acquire(self, stop_event) -> bool:
        while not stop_event.is_set():
            with self.lock:
                now = time.monotonic()
                self.allowance = min(self.cap, self.allowance + (now - self.last) * self.rate)
                self.last = now
                if self.allowance >= 1.0:
                    self.allowance -= 1.0
                    return True
            time.sleep(0.01)
        return False

    def record(self, outcome: str):
        with self.lock:
            self.counts[outcome] += 1

    def snapshot(self) -> Counter:
        with self.lock:
            return self.counts.copy()


def describe(counts: Counter) -> str:
    """'polls=3300 refused=12 (0.36%) failed=4 (timeout=4)'"""
    total = sum(counts.values())
    refused = sum(counts[k] for k in RateLimiter.REFUSED)
    failed = {k: n for k, n in sorted(counts.items())
              if n and k not in ("ok", "empty", *RateLimiter.REFUSED)}
    text = f"polls={total} refused={refused} ({100 * refused / max(1, total):.2f}%) " \
           f"failed={sum(failed.values())}"
    return text + (" (" + ", ".join(f"{k}={n}" for k, n in failed.items()) + ")" if failed else "")


def _prediction_id(value):
    if isinstance(value, str):
        return value.strip()
    if type(value) in (float, int) and 0 < value < 2**53 and int(value) == value:
        return str(int(value))
    return ""


def _prediction_minutes(value):
    if isinstance(value, str):
        value = value.strip()
        digits = value[1:] if value.startswith(("+", "-")) else value
        if not (digits.isascii() and digits.isdecimal()):
            raise ValueError("Invalid stop prediction minutes")
        value = int(value)
    if type(value) in (float, int) and -(2**31) <= value < 2**31 and int(value) == value:
        return int(value)
    raise ValueError("Invalid stop prediction minutes")


def decode_predictions(arrivals):
    """Validate a whole poll before letting it change the disappearance detector."""
    if not isinstance(arrivals, list):
        raise ValueError("Expected a list of predictions")
    current = {}
    for a in arrivals:
        if not isinstance(a, dict):
            raise ValueError("Invalid stop prediction")
        veh = _prediction_id(a.get("veh_code")) or _prediction_id(a.get("VEH_NO"))
        route = _prediction_id(a.get("route_code"))
        if not veh or not route:
            raise ValueError("Incomplete stop prediction")
        veh = _normalize_vehicle_no(veh)
        value = a.get("btime2")
        bt = _prediction_minutes(a.get("btime") if value is None else value)
        if veh in current:
            if current[veh]["route_code"] != route:
                # The bus is present but its route is ambiguous. A future
                # disappearance cannot be attributed to either prediction.
                current[veh] = {"btime2": -1, "route_code": ""}
                continue
            bt = min(current[veh]["btime2"], bt)
        current[veh] = {"btime2": bt, "route_code": route}
    # #8: a stop that shows a vehicle about to pass is demonstrably
    # productive. The writer records it, and the next stop selection
    # promotes it back out of the scout list.
    close = sorted({v["route_code"] for v in current.values()
                    if 0 <= v["btime2"] <= SCOUT_PROMOTE_BTIME and v["route_code"]})
    return current, close


def _stop_worker(work_q, result_q, limiter, stop_event):
    while not stop_event.is_set():
        try:
            stop_code = work_q.get(timeout=1.0)
        except queue.Empty:
            continue
        try:
            if not limiter.acquire(stop_event):
                break
            poll_iso = oasa.now_utc_iso()
            arrivals = oasa.get_stop_arrivals(stop_code) or []
            current, close = decode_predictions(arrivals)
            result_q.put(("arrival", stop_code, current, poll_iso, close))
            limiter.record("ok" if current else "empty")
        except oasa.OasaApiError as e:
            limiter.record(e.outcome)
        except (ValueError, TypeError, AttributeError):
            limiter.record("parse_error")
        except Exception:
            limiter.record("unexpected")
            log.exception("Failed stop poll for %s", stop_code)
        finally:
            work_q.task_done()



def _writer_thread(result_q, stop_meta, stats, stop_event):
    conn = db.get_connection()
    conn.execute("PRAGMA busy_timeout=250")
    spool = PassageSpool(str(db.DB_PATH) + ".collector.db", stop_meta,
                         DISAPPEAR_GUARD_MINS, PASS_TRUST_MINS, stats)
    next_try = 0.0
    retry = 0.05
    try:
        while True:
            batch = []
            deadline = time.monotonic() + SAVE_EVERY_SECS
            while len(batch) < 256:
                try:
                    wait = 0 if stop_event.is_set() else max(0, deadline - time.monotonic())
                    batch.append(result_q.get(timeout=wait))
                except queue.Empty:
                    break
            if batch:
                spool.stage(batch)
                for _ in batch:
                    result_q.task_done()
            finishing = stop_event.is_set() and result_q.empty()
            if time.monotonic() >= next_try or finishing:
                try:
                    delivered = spool.drain(conn)
                except sqlite3.Error:
                    log.exception("Passage delivery failed, retaining durable batch")
                    delivered = False
                if delivered:
                    retry = 0.05
                    next_try = 0.0
                else:
                    next_try = time.monotonic() + retry
                    retry = min(2.0, retry * 2)
                if finishing and (not delivered or not stats["outbox"]):
                    if stats["outbox"]:
                        log.warning("%d pending batches saved for restart", stats["outbox"])
                    break
    finally:
        spool.close()
        conn.close()


from vehicle_classification import TROLLEY_RANGES, normalize_vehicle_no as _normalize_vehicle_no


def _athens_date(dt_utc: datetime) -> str:
    # Service day (04:00→04:00 Athens): passages before 04:00 belong to the
    # previous day's service — keeps night buses on the day their shift started.
    return db.athens_service_date(dt_utc)


def main():
    db.ensure_schema()
    conn = db.get_connection()
    route_codes = [r["route_code"] for r in
                   conn.execute("SELECT route_code FROM routes").fetchall()]
    edges, scouts = get_terminus_stops(conn)
    middles = get_middle_stops(conn) if ENABLE_MIDDLE else []
    conn.close()

    if not route_codes:
        log.error("No routes in DB. Run first_time_setup first.")
        sys.exit(1)

    stop_meta = build_stop_meta(edges + scouts + middles)
    edge_codes = sorted({s["stop_code"] for s in edges})
    middle_codes = sorted({s["stop_code"] for s in middles}) if ENABLE_MIDDLE else []
    cycle_stops = edge_codes + middle_codes   # round-robin set
    scout_codes = sorted({s["stop_code"] for s in scouts} - set(cycle_stops))

    interval = len(cycle_stops) / max(1, TARGET_RATE)   # emergent per-stop interval
    log.info("Two-speed poller: %d routes | %d edge + %d middle stops | "
             "%d scout (1 πέρασμα στα %d) | rate cap %d/s → κάθε στάση ~κάθε %.0fs",
             len(route_codes), len(edge_codes), len(middle_codes),
             len(scout_codes), SCOUT_EVERY, TARGET_RATE, interval)
    if interval > DISAPPEAR_GUARD_MINS * 60:
        log.warning("Stops poll every ~%.0fs > %dmin guard → passages may be missed. "
                    "Raise TARGET_RATE or lower EDGE_DEPTH.", interval, DISAPPEAR_GUARD_MINS)

    # Small bounded queue → feeder self-paces to worker throughput (no backup)
    work_q = queue.Queue(maxsize=STOP_WORKERS * 4)
    result_q = queue.Queue(maxsize=50000)
    limiter = RateLimiter(TARGET_RATE)
    stats = {}
    stop_event = threading.Event()

    writer_done = threading.Event()
    workers = [threading.Thread(target=_stop_worker,
                                args=(work_q, result_q, limiter, stop_event), daemon=True)
               for _ in range(STOP_WORKERS)]
    for worker in workers:
        worker.start()
    threading.Thread(target=_feeder,
                     args=(cycle_stops, work_q, stop_event, scout_codes),
                     daemon=True).start()
    writer = threading.Thread(target=_writer_thread,
                              args=(result_q, stop_meta, stats, writer_done), daemon=True)
    writer.start()

    gps_thread = None
    if GPS_RATE > 0:
        import gps_tracker
        log.info("GPS ενεργό: %.0f req/s (σύνολο με στάσεις: %.0f req/s)",
                 GPS_RATE, GPS_RATE + TARGET_RATE)
        gps_thread = threading.Thread(
            target=gps_tracker.run,
            kwargs={"rate": GPS_RATE, "stop_event": stop_event, "result_q": result_q},
            daemon=True)
        gps_thread.start()

    last_log = time.time()
    signal.signal(signal.SIGTERM, lambda *_: stop_event.set())

    try:
        last_job_run = 0.0
        logged = reported = Counter()
        while not stop_event.is_set():
            if not writer.is_alive():
                raise RuntimeError("Collector writer stopped unexpectedly")
            if gps_thread and not gps_thread.is_alive():
                raise RuntimeError("GPS collector stopped unexpectedly")
            if time.time() - last_log >= LOG_EVERY_SECS:
                counts = limiter.snapshot()
                log.info("two-speed: passages=%d  queue(stop=%d result=%d)  "
                         "waiting=%d oldest=%.0fs save_errors=%d | %s",
                         stats["passages"], work_q.qsize(), result_q.qsize(),
                         stats["outbox"], stats["oldest_s"], stats["write_errors"],
                         describe(counts - logged))
                logged = counts
                # job_runs: αραιά (κάθε 15′) — 1 εγγραφή/λεπτό πνίγει το Pipeline
                if time.time() - last_job_run >= JOB_RUN_EVERY_SECS:
                    try:
                        with db.job_run("local_poll") as run:
                            run.detail = f"passages={stats['passages']} {describe(counts - reported)}"
                        reported = counts
                    except Exception:
                        log.exception("Poll heartbeat failed")
                    last_job_run = time.time()
                last_log = time.time()
            time.sleep(0.1)
    except KeyboardInterrupt:
        log.info("Stopping (Ctrl-C). Flushing…")
    finally:
        stop_event.set()
        for worker in workers + ([gps_thread] if gps_thread else []):
            while worker.is_alive() and writer.is_alive():
                worker.join(timeout=0.25)
        writer_done.set()
        writer.join()


if __name__ == "__main__":
    main()
