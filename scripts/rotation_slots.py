"""
rotation_slots.py — infers bus rotation patterns (καρτελάκια) and assigns
trips to slots, with maximum accuracy.

METHODOLOGY
===========

A "καρτελάκι" (slot) is a POSITION in the rotation sequence, independent of
which physical vehicle fills it. For a line with N active vehicles there are
N slots. The Nth scheduled departure of the day belongs to slot
((N-1) mod slot_count) + 1. This pattern is STABLE day-to-day; only the
vehicle number filling each slot changes.

1. SLOT COUNT (persistent, accumulated across days)
   slot_count = round(cycle_time / headway)
   - headway: median gap between consecutive scheduled departures
   - cycle_time: median time for ONE vehicle to return for its next departure,
     measured from same-vehicle consecutive departures, ACCUMULATED across days
     in the route_rotation table. More days → more samples → higher accuracy.
   - confidence_days tracks how many days confirmed the count; it locks in.

2. SLOT GRID (stable, ordinal — delay-immune)
   Each scheduled departure (sorted by time) gets slot ((i) mod slot_count)+1.
   Because this is based on the theoretical schedule POSITION, not actual
   arrival times, it is immune to delays and missing vehicles. A missing bus
   simply leaves its slot unfilled that day; the pattern is unchanged.

3. TRIP → SLOT ASSIGNMENT (order-preserving DP alignment)
   Actual trips are matched to scheduled departures using a dynamic-programming
   sequence alignment that PRESERVES ORDER and minimises total time deviation,
   allowing scheduled slots to be skipped (missing bus). This correctly handles
   the dangerous case of a uniformly-late set of buses without reordering them,
   unlike independent nearest-time matching.

4. HANDOFFS
   Recorded only when a slot's vehicle changes with a gap > MIN_HANDOFF_GAP_MINS,
   filtering normal circular rotation from real shift changes.
"""

from __future__ import annotations

import json
import logging
import statistics
from bisect import bisect_left, bisect_right
from datetime import date, datetime, timedelta

import db
from db import RouteWriter, Writes
from travel_history import SAMPLE_DAYS, _load_buckets, prior_median

log = logging.getLogger("rotation_slots")

MIN_HANDOFF_GAP_MINS = 10
MAX_CYCLE_SAMPLES    = 200   # rolling window of cycle observations
MAX_ESTIMATED_DEV_MINS = 25   # όριο απόκλισης για ΕΚΤΙΜΩΜΕΝΗ αναχώρηση
MAX_HEADWAY_MINS       = 240  # μέγιστο διάστημα που μετρά ως headway (νυχτερινές/αραιές)
SEGMENT_CAP_MINS       = 45   # απόλυτο πλαφόν χρόνου τμήματος (πάνω = ανωμαλία)
DWELL_GUARD_MINS       = 3    # κενό αφετηρία→επόμενη στάση πάνω από αυτό ⇒ στάθμευση,
                              # το δρομολόγιο ΔΕΝ διδάσκει χρόνους τμημάτων

# Asymmetric matching: buses rarely depart EARLY (≤ a few min) but often LATE.
# So matching an observed departure to an earlier scheduled slot (= bus is late)
# is far more plausible than to a later slot (= bus left early).
EARLY_GRACE_MINS   = 5     # buses may leave up to ~5 min early without penalty
MAX_EARLY_MINS     = 9     # beyond this early, almost never a real match
MAX_LATE_MINS      = 40    # buses can run quite late
EARLY_PENALTY      = 4.0   # cost multiplier for leaving early beyond grace

# ── Πώς μια θέση προγράμματος βρίσκει το δρομολόγιό της: ΔΥΟ ΦΑΣΕΙΣ ───────────
#
# ΦΑΣΗ 1 — ΓΕΜΙΣΜΑ ΚΑΤΑ ΧΡΟΝΟ. ΟΛΑ τα δρομολόγια μπαίνουν στην αντιστοίχιση·
# το πλησιέστερο σε χρόνο γεμίζει την πλησιέστερη θέση, μέσα στα όρια (νωρίς
# ≤9′, αργά ≤40′). Καμία θέση δεν μένει κενή αν υπάρχει δρομολόγιο εντός ορίων
# γι' αυτήν. Αυτό ΗΤΑΝ το αρχικό σχέδιο — ο σχολιασμός της assign_slots το έλεγε
# ρητά: «ALL trips take part in matching».
#
# ΦΑΣΗ 2 — ΑΝΑΒΑΘΜΙΣΗ ΚΑΤΑ ΚΑΛΥΨΗ. Αν ένα αδέσποτο δρομολόγιο έχει ΟΥΣΙΑΣΤΙΚΑ
# πληρέστερη κάλυψη από τον κάτοχο μιας θέσης, και βρίσκεται εντός των ορίων
# της, το ανταλλάσσει· ο κάτοχος γίνεται αδέσποτος. ΠΟΤΕ δεν αδειάζει θέση —
# αλλάζει μόνο ΠΟΙΟΣ την κρατά.
#
# ΓΙΑΤΙ ΕΤΣΙ ΚΑΙ ΟΧΙ ΜΕ ΠΥΛΗ (το λάθος που διορθώνεται εδώ): η «παρατηρημένη
# αναχώρηση» και η «κάλυψη» είναι γεγονότα για τη ΔΙΚΗ ΜΑΣ παρακολούθηση, όχι
# για το αν το λεωφορείο εξυπηρέτησε τη θέση. Ένα καθυστερημένο λεωφορείο που
# το πιάσαμε στα μισά ΕΞΥΠΗΡΕΤΗΣΕ τη θέση· απλώς δεν είδαμε την αρχή. Όταν το
# dep_observed έγινε ΠΥΛΗ αποκλεισμού, 215 θέσεις έμειναν κενές σε μία μέρα
# (2026-08-01) — 209 επειδή το δρομολόγιό τους ήταν dep_observed=False. Η
# κάλυψη ΒΑΘΜΟΛΟΓΕΙ ποιο δρομολόγιο είναι καλύτερο· ΠΟΤΕ δεν αποφασίζει αν ένα
# δρομολόγιο δικαιούται θέση. Εισερχόμενο = εντός ορίων χρόνου, τίποτε άλλο.
#
# ΜΕΤΡΗΜΕΝΟ (2026-08-01), και οι δύο φάσεις μαζί:
#   γραμμή 224 θέση 05:35 — ΠΥΛΗ: κενή· ΦΑΣΕΙΣ: 05:31 (κάλυψη 6%, εκτίμηση) — έτρεξε
#   γραμμή 10  θέση 19:05 — ΠΥΛΗ: 19:06 (απόσπασμα 5%)· ΦΑΣΕΙΣ: 19:25 (πλήρες 98%)
# Η Φάση 1 επαναφέρει 215 κενές θέσεις· η Φάση 2 διορθώνει τα αποσπάσματα που
# κρατούσαν θέση (γραμμή 500, Χ95) χωρίς να αδειάσει καμία.
COVERAGE_SWAP_MARGIN = 0.2   # πόσο πληρέστερη πρέπει να είναι η κάλυψη για ανταλλαγή


def match_cost(actual_mins: float, scheduled_mins: float) -> float:
    """
    Asymmetric cost of matching an observed departure to a scheduled one.
    deviation > 0 = bus left late (plausible, low cost)
    deviation < 0 = bus left early (implausible beyond a few min, high cost)
    Returns float('inf') if the match is outside acceptable bounds.
    """
    dev = actual_mins - scheduled_mins
    if dev >= 0:                       # late
        return float("inf") if dev > MAX_LATE_MINS else dev
    early = -dev                        # how many minutes early
    if early > MAX_EARLY_MINS:
        return float("inf")
    if early <= EARLY_GRACE_MINS:
        return early                    # small grace, treated normally
    return EARLY_GRACE_MINS + (early - EARLY_GRACE_MINS) * EARLY_PENALTY


SERVICE_DAY_START_MINS = 4 * 60   # η βάρδια ξεκινά 04:00 τοπική ώρα


def _service_mins(mins: float) -> float:
    """
    Convert minutes-since-midnight to minutes-since-SERVICE-DAY-START.

    The service day runs 04:00→04:00, so a 00:20 departure belongs to the END
    of the day (1460′), not the beginning (20′). The slot layer used raw
    midnight minutes, which put night slots FIRST in the grid while the night
    trips came LAST chronologically — and since alignment is order-preserving,
    every post-midnight trip was left unmatched (its slot showed as a gap) and
    the first morning trip could be captured by a night slot (e.g. "03:55 →
    04:06"). Shifting both sides onto the service-day scale fixes both.
    """
    return mins + 1440 if mins < SERVICE_DAY_START_MINS else mins


def _time_to_mins(t: str) -> float:
    """Scheduled HH:MM:SS → minutes since service-day start."""
    h, m, sec = t.split(":")
    return _service_mins(int(h)*60 + int(m) + int(sec)/60)


def _iso_to_mins_since_midnight(iso: str, owner: date | None = None) -> float:
    try:
        from zoneinfo import ZoneInfo
    except ImportError:
        from backports.zoneinfo import ZoneInfo
    dt = datetime.fromisoformat(iso).astimezone(ZoneInfo("Europe/Athens"))
    minutes = dt.hour*60 + dt.minute + dt.second/60
    # The boundary arbitration can put 03:57 on today's 04:00 grid
    # or 04:02 on yesterday's 03:55 grid. Retain the selected owner.
    return minutes + (dt.date()-owner).days*1440 if owner is not None else _service_mins(minutes)


# ── Phase 1: slot count (persistent, accumulated) ────────────────────────────

def observe_cycle_times(conn, route_code: str, service_date: str) -> list[float]:
    """Measure cycle time from same-vehicle consecutive departures today."""
    trip_rows = conn.execute("""
        SELECT vehicle_no, started_at FROM trips
        WHERE route_code=? AND service_date=?
        ORDER BY vehicle_no, started_at
    """, (route_code, service_date)).fetchall()

    by_vehicle: dict[str, list] = {}
    for r in trip_rows:
        by_vehicle.setdefault(r["vehicle_no"], []).append(r["started_at"])

    cycles = []
    for veh, deps in by_vehicle.items():
        for i in range(len(deps)-1):
            try:
                gap = (datetime.fromisoformat(deps[i+1]) -
                       datetime.fromisoformat(deps[i])).total_seconds()/60
                if 15 < gap < 240:   # sane cycle bounds
                    cycles.append(round(gap, 1))
            except Exception:
                pass
    return cycles




def _store_buckets(buckets: dict, service_date: str, todays: list) -> dict:
    """Replace this day's bucket and trim to the newest SAMPLE_DAYS days."""
    b = {k: list(v) for k, v in buckets.items()}
    if todays:
        b[service_date] = [round(float(x), 2) for x in todays]
    else:
        b.pop(service_date, None)          # recomputed as empty ⇒ really empty
    days = sorted(k for k in b if k != "legacy")
    for k in days[:-SAMPLE_DAYS]:
        b.pop(k, None)
    if "legacy" in b and len(days) >= 3:   # real history took over
        b.pop("legacy")
    return b


def _flat(buckets: dict) -> list[float]:
    return [x for vals in buckets.values() for x in vals]


def measure_headway(conn, route_code: str, service_date: str) -> float | None:
    sched_rows = conn.execute("""
        SELECT departure_time FROM scheduled_trips
        WHERE route_code=? AND schedule_date=? AND departure_time IS NOT NULL
        ORDER BY departure_time
    """, (route_code, service_date)).fetchall()
    if len(sched_rows) < 2:
        return None
    times = sorted(_time_to_mins(r["departure_time"]) for r in sched_rows)
    # Accept gaps up to MAX_HEADWAY_MINS. The old 60′ ceiling silently excluded
    # sparse services: line 500 (ΚΗΦΙΣΙΑ–ΠΕΙΡΑΙΑΣ, night) runs 5 departures over
    # 4.5 hours, so EVERY gap was ≥60′, no headway could be measured, no slot
    # grid was built and the line showed 0% coverage even though its trips were
    # recorded. The median stays robust against the odd long break.
    gaps = [times[i+1]-times[i] for i in range(len(times)-1)
            if 0 < times[i+1]-times[i] <= MAX_HEADWAY_MINS]
    return statistics.median(gaps) if gaps else None


def _accumulate_segment_times(conn, out, route_code, service_date, computed_at,
                              route_duration: float | None = None):
    """
    For each vehicle that passed the ORIGIN (stop_order = min) and one or more
    near-origin stops on the same trip, record the origin→stop travel time.
    Persists the median per (route, stop_order) in segment_times.
    """
    # Ίδια πηγή με την ανακατασκευή. Ανακατεύοντας τις δύο μεθόδους, οι
    # «μαθημένοι» χρόνοι τμημάτων θα ήταν μείγμα δύο διαφορετικών μετρήσεων του
    # ίδιου πράγματος — και αυτοί οι χρόνοι τροφοδοτούν κατευθείαν πίσω στην
    # εκτίμηση αναχώρησης/άφιξης, οπότε το σφάλμα θα ανακυκλωνόταν.
    from trip_reconstruction_passages import _passage_source
    src = _passage_source()
    # ΜΕ GPS ΔΕΝ ΜΑΘΑΙΝΟΥΜΕ ΤΜΗΜΑΤΑ. Μετρημένο: γεμάτο segment_times ανεβάζει
    # τα αδύνατα αποτελέσματα του GPS από 831 σε 1.509-1.764. Δύο λόγοι:
    #   • η προσαρμογή στα σημερινά σημεία ξέρει τη σημερινή κίνηση, η διάμεσος
    #     πολλών ημερών όχι·
    #   • τα ίδια τα δείγματα είναι μολυσμένα — δρομολόγιο που ξεκίνησε στη μέση
    #     (αλυσίδα παραλλαγών, 31% των περιπτώσεων «χωρίς αναχώρηση») δίνει
    #     εντελώς λάθος χρόνο «αφετηρία→στάση».
    # Με GPS η αναχώρηση είναι μετρημένη στο 48% και καλά εκτιμημένη αλλού, οπότε
    # ο πίνακας δεν χρειάζεται. Η αραιή μέθοδος τον γεμίζει όπως πάντα.
    if src == "gps":
        return
    where = {
        "disappearance": "AND COALESCE(method,'disappearance')='disappearance'",
        "gps":           "AND method='gps'",
        "both":          "",
    }[src]
    rows = conn.execute(f"""
        SELECT vehicle_no, stop_order, passed_at, stop_type
        FROM stop_passages
        WHERE route_code=? AND service_date=? {where}
        ORDER BY vehicle_no, passed_at
    """, (route_code, service_date)).fetchall()
    if not rows:
        return

    bounds = conn.execute(
        "SELECT MIN(stop_order) lo FROM stops WHERE route_code=?", (route_code,)
    ).fetchone()
    lo = bounds["lo"] if bounds else None
    if lo is None:
        return

    # Group by vehicle, find origin passage then subsequent near stops within 25min
    by_veh = {}
    for r in rows:
        by_veh.setdefault(r["vehicle_no"], []).append(r)

    new_samples = {}  # stop_order → [mins,...]
    for veh, ps in by_veh.items():
        origin_p = next((p for p in ps if p["stop_order"] == lo), None)
        if not origin_p:
            continue
        t0 = datetime.fromisoformat(origin_p["passed_at"])

        # DWELL CONTAMINATION GUARD: on loop/terminal-anchored routes the
        # passage at the origin IS the terminal event — the bus arriving from
        # its previous lap. Measuring from it folds 20-30 minutes of dwell into
        # every segment, and since segments now feed departure/arrival
        # estimation, that inflation feeds straight back into trip durations.
        # If the next origin-side passage comes long after the origin one, the
        # bus was parked, so this trip teaches us nothing about segment times.
        nxt = next((p for p in ps
                    if p["stop_order"] > lo
                    and datetime.fromisoformat(p["passed_at"]) > t0), None)
        if nxt and (datetime.fromisoformat(nxt["passed_at"]) - t0).total_seconds() / 60 > DWELL_GUARD_MINS:
            continue
        for p in ps:
            if p["stop_order"] <= lo:
                continue
            dt_min = (datetime.fromisoformat(p["passed_at"]) - t0).total_seconds()/60
            # Collect for EVERY observed stop, not just near-origin ones: the
            # reconstruction now also needs origin→stop times on the TERMINUS
            # side, to estimate an arrival as route_duration − segment(stop)
            # instead of assuming a uniform pace (terminal approaches are
            # usually faster than the route average). Upper bound follows the
            # route's own duration with slack for congested days.
            # A segment can never meaningfully exceed the route's own duration:
            # anything longer is a breakdown, a jam or a driver break, and those
            # outliers would slowly inflate the medians.
            cap = min((route_duration or 25.0) * 1.2, SEGMENT_CAP_MINS)
            if 0 < dt_min < max(25.0, cap):
                new_samples.setdefault(p["stop_order"], []).append(round(dt_min, 2))

    for stop_order, samples in new_samples.items():
        row = conn.execute(
            "SELECT samples FROM segment_times WHERE route_code=? AND stop_order=?",
            (route_code, stop_order)).fetchone()
        buckets = _store_buckets(_load_buckets(row["samples"] if row else None),
                                 service_date, samples)
        packed = json.dumps(buckets)
        if row and row["samples"] == packed:
            continue
        existing = _flat(buckets)
        median_mins = round(statistics.median(existing), 2) if existing else None
        out.execute("""
            INSERT INTO segment_times (route_code, stop_order, median_mins, samples, last_updated)
            VALUES (?,?,?,?,?)
            ON CONFLICT(route_code, stop_order) DO UPDATE SET
                median_mins=excluded.median_mins,
                samples=excluded.samples,
                last_updated=excluded.last_updated
        """, (route_code, stop_order, median_mins, packed, computed_at))


def learn_segments_from_gps(conn, service_date: str, computed_at: str) -> dict:
    """
    Μαθαίνει χρόνους τμημάτων αφετηρία→στάση ΑΠΟ ΤΟ GPS, για χρήση από ΟΛΕΣ
    τις μεθόδους.

    ΓΙΑΤΙ: το segment_times είναι ο πίνακας που κάνει ακριβή την ΥΠΟΛΟΓΙΣΜΕΝΗ
    αναχώρηση — όταν η αφετηρία δεν παρατηρήθηκε, η ώρα προκύπτει ως
    «διέλευση σε στάση Ν μείον ο χρόνος αφετηρία→Ν». Στην παραγωγή ο πίνακας
    έχει 20 σειρές για 712 διαδρομές, επειδή η _accumulate_segment_times μπορεί
    να μάθει μόνο από δρομολόγια όπου η ΑΦΕΤΗΡΙΑ παρατηρήθηκε — κι αυτό η
    ανίχνευση εξαφάνισης το πετυχαίνει στο 0,1% των δρομολογίων.

    Το GPS τις βλέπει συνεχώς. Και ο χρόνος από την αφετηρία ως τη στάση Ν
    είναι ΦΥΣΙΚΗ ΙΔΙΟΤΗΤΑ ΤΗΣ ΔΙΑΔΡΟΜΗΣ — δεν ανήκει σε καμία μέθοδο. Άρα
    μετριέται με το καλύτερο διαθέσιμο όργανο και χρησιμοποιείται από όλους.

    ⚠️ ΜΕΤΡΗΘΗΚΕ ΚΑΙ ΕΙΝΑΙ ΕΠΙΒΛΑΒΕΣ. ΜΗΝ ΤΟ ΚΑΛΕΣΕΙΣ ΣΤΗΝ ΠΑΡΑΓΩΓΗ.

    Η ιδέα ακούγεται σωστή και είναι λάθος. Πλήρης ημέρα 2026-08-01, όλη η
    αλυσίδα παραγωγής, αδύνατα αποτελέσματα:

                              GPS            εξαφάνιση
      χωρίς segment_times     1.064 (8,7%)   1.204 (10,0%)
      με 13.157 σειρές        1.764 (14,5%)  1.286 (10,6%)

    Δηλαδή +66% χειρότερα για το GPS. Ο λόγος: η διαδρομή «μαθημένο τμήμα»
    ενεργοποιείται όταν ΔΕΝ υπάρχει μετρημένη αφετηρία και ΑΝΤΙΚΑΘΙΣΤΑ τη
    γραμμική προσαρμογή πάνω στις διελεύσεις του ΣΥΓΚΕΚΡΙΜΕΝΟΥ δρομολογίου.
    Η διάμεσος πολλών ημερών είναι πιο ΘΟΡΥΒΩΔΗΣ από την προσαρμογή στα
    σημερινά σημεία — η προσαρμογή ξέρει τη σημερινή κίνηση, η διάμεσος όχι.

    Και στη στοχευμένη μέτρηση (σφάλμα αναχώρησης έναντι 5.827 μετρημένων
    από GPS) δεν βοήθησε καθόλου: διάμεσο 1,50′ → 1,52′, p90 4,29′ → 4,85′.

    Διατηρείται ως τεκμηριωμένο ΑΡΝΗΤΙΚΟ αποτέλεσμα, ώστε να μην ξαναδοκιμαστεί
    η ίδια εύλογη ιδέα από την αρχή.
    """
    rows = conn.execute("""
        SELECT route_code, vehicle_no, stop_order, passed_at
        FROM stop_passages
        WHERE service_date=? AND method='gps'
        ORDER BY route_code, vehicle_no, passed_at""", (service_date,)).fetchall()
    if not rows:
        return {"routes": 0, "segments": 0}

    lo_of = {r["route_code"]: r["lo"] for r in conn.execute(
        "SELECT route_code, MIN(stop_order) lo FROM stops GROUP BY route_code")}

    # (route, stop_order) → [λεπτά από την αφετηρία]
    samples: dict[tuple, list[float]] = {}
    cur_key = None
    origin_t = None
    for r in rows:
        key = (r["route_code"], r["vehicle_no"])
        lo = lo_of.get(r["route_code"])
        if lo is None:
            continue
        if key != cur_key:
            cur_key, origin_t = key, None
        if r["stop_order"] == lo:
            origin_t = datetime.fromisoformat(r["passed_at"])
            continue
        if origin_t is None:
            continue
        mins = (datetime.fromisoformat(r["passed_at"]) - origin_t).total_seconds() / 60
        # Πάνω από 3 ώρες δεν είναι τμήμα διαδρομής· είναι επόμενος γύρος του
        # ίδιου οχήματος όπου χάσαμε την ενδιάμεση αφετηρία.
        if 0 < mins < 180:
            samples.setdefault((r["route_code"], r["stop_order"]), []).append(
                round(mins, 2))

    n_seg = 0
    routes = set()
    for (rc, order), vals in samples.items():
        if len(vals) < 3:            # τρία δείγματα ελάχιστο για διάμεσο
            continue
        row = conn.execute(
            "SELECT samples FROM segment_times WHERE route_code=? AND stop_order=?",
            (rc, order)).fetchone()
        buckets = _store_buckets(_load_buckets(row["samples"] if row else None),
                                 service_date, vals)
        flat = _flat(buckets)
        med = round(statistics.median(flat), 2) if flat else None
        conn.execute("""
            INSERT INTO segment_times
                (route_code, stop_order, median_mins, samples, last_updated)
            VALUES (?,?,?,?,?)
            ON CONFLICT(route_code, stop_order) DO UPDATE SET
                median_mins=excluded.median_mins,
                samples=excluded.samples,
                last_updated=excluded.last_updated""",
            (rc, order, med, json.dumps(buckets), computed_at))
        n_seg += 1
        routes.add(rc)
    log.info("Segment times από GPS: %d τμήματα σε %d διαδρομές",
             n_seg, len(routes))
    return {"routes": len(routes), "segments": n_seg}

def update_route_rotation(conn, out, route_code: str, service_date: str,
                          computed_at: str) -> dict | None:
    """
    Update the persistent route_rotation record with today's observations,
    returning the current best estimate of slot_count, headway, cycle.
    """
    headway = measure_headway(conn, route_code, service_date)
    if headway is None or headway <= 0:
        return None

    today_cycles = observe_cycle_times(conn, route_code, service_date)

    row = conn.execute(
        "SELECT * FROM route_rotation WHERE route_code=?", (route_code,)
    ).fetchone()

    cycle_buckets = _store_buckets(_load_buckets(row["cycle_samples"] if row else None),
                                   service_date, today_cycles)
    samples = _flat(cycle_buckets)

    # Cycle estimate: median of accumulated samples, or fallback from durations
    if samples:
        cycle_mins = round(statistics.median(samples), 1)
    elif row and row["median_cycle_mins"]:
        cycle_mins = row["median_cycle_mins"]
    else:
        # Fallback: median trip duration × 2 + 5min turnaround
        durs = conn.execute("""
            SELECT (strftime('%s',ended_at)-strftime('%s',started_at))/60.0 d
            FROM trips WHERE route_code=? AND service_date=?
              AND ended_at IS NOT NULL
        """, (route_code, service_date)).fetchall()
        dvals = [r["d"] for r in durs if r["d"] and 5 < r["d"] < 180]
        cycle_mins = round(statistics.median(dvals)*2 + 5, 1) if dvals else headway*3

    slot_count = max(1, round(cycle_mins / headway))

    # ── Accumulate per-segment travel times (origin → every observed stop) ──
    # When a vehicle was seen passing the ORIGIN and also another stop on the
    # same trip, the difference is the real segment time. The median across days
    # gives an accurate offset both for departure back-calculation (origin side)
    # and for arrival estimation (terminus side, as duration − segment).
    known_duration = prior_median(row["duration_samples"], service_date,
                                  row["median_trip_duration_mins"], first_day=True) if row else None
    try:
        _accumulate_segment_times(conn, out, route_code, service_date, computed_at,
                                  known_duration)
    except Exception:
        pass

    # ── Accumulate route trip duration (origin→terminus) for departure
    #    extrapolation on sparse days ──
    dur_rows = conn.execute("""
        SELECT (strftime('%s',terminus_arrived_at)-strftime('%s',started_at))/60.0 d
        FROM trips WHERE route_code=? AND service_date=?
          AND terminus_arrived_at IS NOT NULL
    """, (route_code, service_date)).fetchall()
    today_durs = [round(r["d"],1) for r in dur_rows if r["d"] and 5 < r["d"] < 180]

    dur_buckets = _store_buckets(_load_buckets(row["duration_samples"] if row else None),
                                 service_date, today_durs)
    dur_samples = _flat(dur_buckets)
    if dur_samples:
        median_duration = round(statistics.median(dur_samples), 1)
    elif row and row["median_trip_duration_mins"]:
        median_duration = row["median_trip_duration_mins"]
    else:
        median_duration = None

    # Confidence: increment if today's count agrees with stored count
    if row and row["slot_count"] == slot_count:
        confidence = (row["confidence_days"] or 1) + 1
    else:
        confidence = 1

    learned = (slot_count, cycle_mins, round(headway, 2), median_duration,
               json.dumps(dur_buckets), json.dumps(cycle_buckets))
    known = row and (row["slot_count"], row["median_cycle_mins"], row["median_headway_mins"],
                     row["median_trip_duration_mins"], row["duration_samples"], row["cycle_samples"])
    if known != learned:
        out.execute("""
        INSERT INTO route_rotation
            (route_code, slot_count, median_cycle_mins, median_headway_mins,
             median_trip_duration_mins, duration_samples,
             confidence_days, cycle_samples, last_updated)
        VALUES (?,?,?,?,?,?,?,?,?)
        ON CONFLICT(route_code) DO UPDATE SET
            slot_count=excluded.slot_count,
            median_cycle_mins=excluded.median_cycle_mins,
            median_headway_mins=excluded.median_headway_mins,
            median_trip_duration_mins=excluded.median_trip_duration_mins,
            duration_samples=excluded.duration_samples,
            confidence_days=excluded.confidence_days,
            cycle_samples=excluded.cycle_samples,
            last_updated=excluded.last_updated
    """, (route_code, *learned[:5], confidence, learned[5], computed_at))

    # Also store per-day pattern for reference
    pattern = (slot_count, round(headway, 2), cycle_mins)
    stored = conn.execute("SELECT slot_count, headway_mins, cycle_mins FROM rotation_patterns "
                          "WHERE route_code=? AND service_date=?", (route_code, service_date)).fetchone()
    if not stored or tuple(stored) != pattern:
        out.execute("""
        INSERT INTO rotation_patterns
            (route_code, service_date, slot_count, headway_mins, cycle_mins, computed_at)
        VALUES (?,?,?,?,?,?)
        ON CONFLICT(route_code, service_date) DO UPDATE SET
            slot_count=excluded.slot_count, headway_mins=excluded.headway_mins,
            cycle_mins=excluded.cycle_mins, computed_at=excluded.computed_at
    """, (route_code, service_date, *pattern, computed_at))

    return {"slot_count": slot_count, "headway_mins": round(headway,2),
            "cycle_mins": cycle_mins, "confidence_days": confidence}


# ── Phase 2: stable ordinal slot grid ────────────────────────────────────────

def build_slot_grid(conn, route_code: str, service_date: str,
                    slot_count: int) -> list[dict]:
    """
    Assign each scheduled departure (sorted by time) to a slot, ordinally.
    Returns [{departure_time, slot_number}, ...] — the stable καρτελάκι pattern.
    """
    sched_rows = conn.execute("""
        SELECT departure_time FROM scheduled_trips
        WHERE route_code=? AND schedule_date=? AND departure_time IS NOT NULL
        GROUP BY departure_time
    """, (route_code, service_date)).fetchall()

    # Sort on the SERVICE-DAY clock: 04:15 … 23:50, 00:20, 03:55 — night
    # departures close the day instead of opening it. Alphabetical order put
    # them first, which broke both slot numbering and the ordered alignment.
    sched_rows = sorted(sched_rows, key=lambda r: _time_to_mins(r["departure_time"]))

    grid = []
    for i, r in enumerate(sched_rows):
        grid.append({
            "departure_time": r["departure_time"],
            "slot_number":    (i % slot_count) + 1,
        })
    return grid


# ── Phase 3: order-preserving DP alignment ───────────────────────────────────

def align_trips_to_slots(actual_deps: list[float],
                         scheduled: list[float]) -> list[int | None]:
    """
    Order-preserving alignment of actual departures to scheduled departures.

    actual_deps: minutes-since-midnight of each actual trip (sorted)
    scheduled:   minutes-since-midnight of each scheduled departure (sorted)

    Returns, for each actual departure, the INDEX into `scheduled` it was
    assigned to (or None if it matched nothing within tolerance).

    Uses DP minimising total |actual - scheduled| while preserving order and
    allowing scheduled slots to be skipped (a missing bus). This is robust to
    uniform lateness: a whole batch of late buses still maps to their own
    slots rather than each slipping to the next.
    """
    n, m = len(actual_deps), len(scheduled)
    if n == 0 or m == 0:
        return [None]*n
    # In sorted order, no present or future match needs a cell left of
    # the current feasible band. Beyond its right end the score stays
    # constant because skipping a scheduled slot is free. Repeated DST
    # wall times can put a day out of order. Use full rows in that case.
    ordered = all(x <= y for seq in (actual_deps,scheduled)
                  for x,y in zip(seq,seq[1:]))
    penalty = MAX_LATE_MINS + 1
    prev, left, right = [0.0], 0, 0
    trace = []
    for actual in actual_deps:
        # Expand by a small margin so subtraction rounding at either
        # threshold cannot exclude a candidate accepted by match_cost.
        lo = bisect_left(scheduled,actual-MAX_LATE_MINS-1e-8) if ordered else 0
        hi = bisect_right(scheduled,actual+MAX_EARLY_MINS+1e-8) if ordered else m
        prev_left = prev[min(lo,right)-left]
        current = [prev_left + penalty]
        steps = bytearray(hi-lo)
        for j in range(lo,hi):
            above = prev[j+1-left] if j<right else prev[-1]
            # Preserve the original tie order: free schedule skip,
            # then a match, then an unmatched actual.
            best = current[-1]
            cost = prev_left + match_cost(actual,scheduled[j])
            if cost < best:
                best = cost
                steps[j-lo] = 1
            if above+penalty < best:
                best = above+penalty
                steps[j-lo] = 2
            current.append(best)
            prev_left = above
        trace.append((lo,steps))
        prev, left, right = current, lo, hi

    assign = [None]*n
    j = m
    for i in range(n-1,-1,-1):
        lo, steps = trace[i]
        j = min(j,lo+len(steps))
        while j > lo:
            op = steps[j-1-lo]
            if op == 2:
                break
            j -= 1
            if op == 1:
                assign[i] = j
                break
    return assign


def _trip_quality(coverage: float | None, has_arrival: bool) -> float:
    """
    Πόσο ΕΜΠΙΣΤΕΥΟΜΑΣΤΕ ότι αυτό το δρομολόγιο εκπροσωπεί μια πλήρη διαδρομή.
    Κάλυψη (κλάσμα της διαδρομής που είδαμε), με ταβάνι 0,5 όταν λείπει η άφιξη:
    ένα δρομολόγιο χωρίς τέλος δεν είναι ποτέ πλήρης γνώση, όσες στάσεις κι αν
    πιάσαμε. Χρησιμεύει ΜΟΝΟ για ανταλλαγές θέσεων, ποτέ για αποκλεισμό.
    """
    q = coverage or 0.0
    return min(q, 0.5) if not has_arrival else q


def upgrade_slots_by_coverage(assign: list[int | None],
                              actual_mins: list[float],
                              sched_mins: list[float],
                              quals: list[float]) -> list[int | None]:
    """
    ΦΑΣΗ 2 — αναβάθμιση κατά κάλυψη πάνω σε μια ήδη έτοιμη αντιστοίχιση.

    Ένα αδέσποτο δρομολόγιο B παίρνει τη θέση ενός κατόχου A όταν:
      • το B χωράει χρονικά στη θέση (match_cost εντός ορίων),
      • το B έχει ΟΥΣΙΑΣΤΙΚΑ πληρέστερη κάλυψη (quals[B] > quals[A] + περιθώριο),
      • η ανταλλαγή ΔΕΝ σπάει τη χρονική σειρά (το B κάθεται ανάμεσα στους
        κατόχους της προηγούμενης και της επόμενης γεμάτης θέσης).
    Ο A γίνεται αδέσποτος. Καμία θέση δεν αδειάζει· αλλάζει μόνο ο κάτοχος.

    Επαναλαμβάνεται ως το σταθερό σημείο. Κάθε ανταλλαγή αυξάνει το άθροισμα
    κάλυψης-στις-θέσεις κατά >περιθώριο, άρα ο βρόχος τερματίζει.
    """
    assign = list(assign)
    holder = {j:i for i,j in enumerate(assign) if j is not None}
    if not holder or len(holder)==len(assign):
        return assign
    # Swaps never change which slots are occupied. Precompute candidate
    # ranges once. Use full clock bounds below, even for an autumn fold.
    occupied = sorted(holder)
    clocks = [sched_mins[s] for s in occupied]
    ordered = all(x<=y for x,y in zip(clocks,clocks[1:]))
    ranges = [(bisect_left(clocks,t-MAX_LATE_MINS-1e-8),
               bisect_right(clocks,t+MAX_EARLY_MINS+1e-8)) if ordered else (0,len(clocks))
              for t in actual_mins]
    while True:
        lower = []
        last = float("-inf")
        for s in occupied:
            lower.append(last)
            last = max(last,actual_mins[holder[s]])
        upper = [float("inf")]*len(occupied)
        for k in range(len(occupied)-2,-1,-1):
            upper[k] = min(upper[k+1],actual_mins[holder[occupied[k+1]]])
        for b,(left,right) in enumerate(ranges):
            if assign[b] is not None:
                continue
            best = None
            for k in range(left,right):
                s = occupied[k]
                a = holder[s]
                if (quals[b] <= quals[a]+COVERAGE_SWAP_MARGIN
                        or not lower[k] <= actual_mins[b] <= upper[k]
                        or match_cost(actual_mins[b],clocks[k]) == float("inf")):
                    continue
                gain = quals[b]-quals[a]
                if best is None or gain>best[1]:
                    best = (s,gain,a)
            if best:
                s,_,a = best
                assign[b],assign[a] = s,None
                holder[s] = b
                break
        else:
            return assign


def slot_candidates(conn, route_code: str, service_date: str):
    return conn.execute("""
        SELECT t.id, t.vehicle_no, t.started_at, t.ended_at,
               t.terminus_arrived_at,
               -- πόσο της διαδρομής παρακολουθήσαμε (για τη λύση ισοπαλιών)
               ((SELECT MAX(x.stop_order) FROM trip_stop_times x WHERE x.trip_id=t.id)
                - (SELECT MIN(x.stop_order) FROM trip_stop_times x WHERE x.trip_id=t.id))
               * 1.0 / MAX(1, (SELECT MAX(stop_order)-MIN(stop_order) FROM stops s
                               WHERE s.route_code=t.route_code)) AS coverage,
               EXISTS (
                   SELECT 1 FROM trip_stop_times x
                   WHERE x.trip_id = t.id
                     AND x.stop_order <= (SELECT (MIN(stop_order)+MAX(stop_order))/2.0
                                          FROM stops s WHERE s.route_code = t.route_code)
               ) AS dep_observed
        FROM trips t
        WHERE t.route_code=? AND t.service_date=?
        ORDER BY t.started_at, t.vehicle_no, t.id
    """, (route_code, service_date)).fetchall()


def assign_slots(conn, out, route_code: str, service_date: str,
                 slot_count: int, computed_at: str) -> dict:
    """Match trips with the timetable. Only differences go to `out`."""
    slots, handoffs = _match_slots(conn, route_code, service_date, slot_count)

    stored = {r[0]: tuple(r)[1:] for r in conn.execute(
        "SELECT trip_id, slot_number, scheduled_departure, departure_deviation_mins "
        "FROM slot_assignments WHERE route_code=? AND service_date=?", (route_code, service_date))}
    for trip_id in stored.keys() - slots.keys():
        out.execute("DELETE FROM slot_assignments WHERE trip_id=?", (trip_id,))
    for trip_id, slot in slots.items():
        if stored.get(trip_id) != slot:
            out.execute("""
            INSERT INTO slot_assignments
                (trip_id, route_code, service_date, slot_number,
                 scheduled_departure, departure_deviation_mins, computed_at)
            VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(trip_id) DO UPDATE SET
                slot_number=excluded.slot_number,
                scheduled_departure=excluded.scheduled_departure,
                departure_deviation_mins=excluded.departure_deviation_mins,
                computed_at=excluded.computed_at
        """, (trip_id, route_code, service_date, *slot, computed_at))

    # A unique index allows one row per slot, pair of buses and time. The first counts.
    wanted: dict[tuple, float | None] = {}
    for *key, gap in handoffs:
        wanted.setdefault(tuple(key), gap)
    stored = {tuple(r)[1:5]: (r[0], r[5]) for r in conn.execute(
        "SELECT id, slot_number, outgoing_vehicle, incoming_vehicle, handoff_time, gap_mins "
        "FROM slot_handoffs WHERE route_code=? AND service_date=?", (route_code, service_date))}
    for key, (row_id, gap) in stored.items():
        if key not in wanted or wanted[key] != gap:
            out.execute("DELETE FROM slot_handoffs WHERE id=?", (row_id,))
    for key, gap in wanted.items():
        if key not in stored or stored[key][1] != gap:
            out.execute("""
                        INSERT OR IGNORE INTO slot_handoffs
                            (route_code, service_date, slot_number,
                             outgoing_vehicle, incoming_vehicle,
                             handoff_time, gap_mins, computed_at)
                        VALUES (?,?,?,?,?,?,?,?)
                    """, (route_code, service_date, *key, gap, computed_at))
    return {"assigned": len(slots), "handoffs": len(handoffs)}


def _match_slots(conn, route_code: str, service_date: str, slot_count: int):
    """{trip: (slot, scheduled time, deviation)} and the changes of bus. Only reads."""
    grid = build_slot_grid(conn, route_code, service_date, slot_count)
    if not grid:
        return {}, []

    sched_mins = [_time_to_mins(g["departure_time"]) for g in grid]

    # ALL trips take part in matching — a trip whose departure was never
    # observed (driver entering past the origin, or a terminal that publishes
    # no departures) still ran, so excluding it left genuine gaps in the
    # distribution. Instead we GRADE it: `dep_observed` says whether the
    # departure rests on an origin-side observation. Estimated ones keep the
    # slot but store NULL deviation (we do not pretend to know how late it
    # was) and are dropped if the estimate lands absurdly far from the slot.
    trip_rows = slot_candidates(conn, route_code, service_date)

    if not trip_rows:
        return {}, []

    # ΟΛΑ τα δρομολόγια μπαίνουν στην αντιστοίχιση (βλ. σχόλιο δύο φάσεων στην
    # κορυφή). Το dep_observed ΒΑΘΜΟΛΟΓΕΙ — δεν αποκλείει: ένα δρομολόγιο που
    # πιάσαμε στα μισά εξυπηρέτησε τη θέση του, απλώς δεν είδαμε την αρχή. Το
    # να το εξορίζαμε άφηνε 215 θέσεις κενές σε μία μέρα.
    owner = date.fromisoformat(service_date)
    actual_mins = [_iso_to_mins_since_midnight(t["started_at"], owner) for t in trip_rows]

    # ΦΑΣΗ 1 — γέμισμα κατά χρόνο: το πλησιέστερο γεμίζει το πλησιέστερο.
    assignment = align_trips_to_slots(actual_mins, sched_mins)

    # ΦΑΣΗ 2 — αναβάθμιση κατά κάλυψη: ένα αδέσποτο με πληρέστερη κάλυψη και
    # χρόνο εντός ορίων ανταλλάσσει τον κάτοχο μιας θέσης. Καμία θέση δεν
    # αδειάζει· διορθώνει τα αποσπάσματα (γραμμή 500, Χ95) που κρατούσαν θέση.
    quals = [_trip_quality(t["coverage"], t["terminus_arrived_at"] is not None)
             for t in trip_rows]
    assignment = upgrade_slots_by_coverage(assignment, actual_mins,
                                           sched_mins, quals)

    slots, handoffs = {}, []
    last_vehicle_per_slot: dict[int, tuple[str, str]] = {}

    for trip, sched_idx, amins in zip(trip_rows, assignment, actual_mins):
        if sched_idx is None:
            continue
        g = grid[sched_idx]
        slot_num   = g["slot_number"]
        sched_time = g["departure_time"]
        dev_raw    = round(amins - sched_mins[sched_idx], 1)
        if trip["dep_observed"]:
            deviation = dev_raw
        else:
            # Estimated departure: keep the slot (the trip really ran) but do
            # not claim to know the deviation. Reject only absurd placements.
            if abs(dev_raw) > MAX_ESTIMATED_DEV_MINS:
                continue
            deviation = None

        slots[trip["id"]] = (slot_num, sched_time, deviation)

        # Handoff detection
        if slot_num in last_vehicle_per_slot:
            prev_veh, prev_ended = last_vehicle_per_slot[slot_num]
            if prev_veh != trip["vehicle_no"] and prev_ended:
                try:
                    gap = (datetime.fromisoformat(trip["started_at"]) -
                           datetime.fromisoformat(prev_ended)).total_seconds()/60
                except Exception:
                    gap = None
                if gap is None or gap >= MIN_HANDOFF_GAP_MINS:
                    handoffs.append((slot_num, prev_veh, trip["vehicle_no"], trip["started_at"],
                                     round(gap, 1) if gap else None))

        last_vehicle_per_slot[slot_num] = (trip["vehicle_no"],
                                           trip["ended_at"] or trip["started_at"])

    return slots, handoffs


# ── vehicle activity ─────────────────────────────────────────────────────────

def build_vehicle_activity(conn, service_date: str, computed_at: str):
    wanted = {}
    for r in conn.execute("""
        SELECT t.vehicle_no, t.route_code, sa.slot_number,
               COUNT(*) AS trip_count,
               MIN(t.started_at) AS first_dep, MAX(t.started_at) AS last_dep,
               SUM((strftime('%s',COALESCE(t.ended_at,t.started_at))
                    -strftime('%s',t.started_at))/60.0) AS total_mins
        FROM trips t
        LEFT JOIN slot_assignments sa ON sa.trip_id=t.id
        WHERE t.service_date=?
        GROUP BY t.vehicle_no, t.route_code, sa.slot_number
        ORDER BY t.vehicle_no, t.route_code
    """, (service_date,)):
        wanted[tuple(r)[:3]] = (r["trip_count"], r["first_dep"], r["last_dep"],
                                round(r["total_mins"] or 0, 1))
    out, kept = Writes(), set()
    for r in conn.execute("""
            SELECT id, vehicle_no, route_code, slot_number, trip_count,
                   first_departure, last_departure, total_mins
            FROM vehicle_activity WHERE service_date=?""", (service_date,)):
        key = tuple(r)[1:4]
        if key not in kept and wanted.get(key) == tuple(r)[4:]:
            kept.add(key)
        else:
            out.execute("DELETE FROM vehicle_activity WHERE id=?", (r["id"],))
    for key, values in wanted.items():
        if key not in kept:
            out.execute("""
            INSERT INTO vehicle_activity
                (vehicle_no, route_code, slot_number, service_date,
                 trip_count, first_departure, last_departure, total_mins, computed_at)
            VALUES (?,?,?,?,?,?,?,?,?)
        """, (*key, service_date, *values, computed_at))
    out.apply(conn)


# ── persistent slot definitions (typical times per slot) ─────────────────────

def update_slot_definitions(conn, out, route_code: str, service_date: str,
                            slot_count: int, computed_at: str):
    grid = build_slot_grid(conn, route_code, service_date, slot_count)
    by_slot: dict[int, list[str]] = {}
    for g in grid:
        by_slot.setdefault(g["slot_number"], []).append(g["departure_time"])

    stored = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT slot_number, typical_first_dep, typical_interval_mins "
        "FROM slot_definitions WHERE route_code=?", (route_code,))}
    for slot_num, times in by_slot.items():
        times.sort()
        first_dep = times[0][:5]
        intervals = []
        for i in range(1, len(times)):
            t1, t2 = _time_to_mins(times[i-1]), _time_to_mins(times[i])
            if t2 > t1:
                intervals.append(t2-t1)
        avg_interval = round(statistics.mean(intervals),1) if intervals else None
        if stored.get(slot_num) == (first_dep, avg_interval):
            continue
        out.execute("""
            INSERT INTO slot_definitions
                (route_code, slot_number, typical_first_dep,
                 typical_interval_mins, last_updated)
            VALUES (?,?,?,?,?)
            ON CONFLICT(route_code, slot_number) DO UPDATE SET
                typical_first_dep=excluded.typical_first_dep,
                typical_interval_mins=excluded.typical_interval_mins,
                last_updated=excluded.last_updated
        """, (route_code, slot_num, first_dep, avg_interval, computed_at))


# ── orchestration ────────────────────────────────────────────────────────────

def compute_all_slots(conn, service_date: str, computed_at: str,
                      route_codes: list[str] | None = None) -> dict:
    """
    Slot computation is per route, so an incremental caller may pass the subset
    whose inputs changed; the rest keep their (identical) stored assignments.
    The vehicle-activity rebuild at the end always covers the whole day.

    Each route is computed without a lock. Its differences are then written
    together with those of other routes, see RouteWriter.
    """
    if route_codes is None:
        route_codes = [r["route_code"] for r in
                       conn.execute("SELECT route_code FROM routes").fetchall()]
    n_patterns = n_assigned = n_handoffs = 0
    writer = RouteWriter(conn, "Slot computation")
    for rc in route_codes:
        try:
            out = Writes()
            rot = update_route_rotation(conn, out, rc, service_date, computed_at)
            if rot:
                n_patterns += 1
                slot_count = rot["slot_count"]
            else:
                # ΔΕΝ ΜΕΤΡΗΘΗΚΕ ΣΥΧΝΟΤΗΤΑ — αλλά αυτό ΔΕΝ σημαίνει «καμία
                # ανάθεση». Η measure_headway χρειάζεται ΔΥΟ αναχωρήσεις για να
                # βγάλει διάστημα, οπότε κάθε διαδρομή με ΜΙΑ προγραμματισμένη
                # αναχώρηση επέστρεφε None και παρακάμπτονταν ΟΛΟΚΛΗΡΗ: το
                # δρομολόγιο εκτελούνταν, καταγραφόταν, αλλά δεν αντιστοιχιζόταν
                # ποτέ — και η σελίδα έδειχνε «0 από 1 εκτελέστηκαν».
                #
                # ΜΕΤΡΗΜΕΝΟ (2026-08-01): 110 διαδρομές με μία μόνο αναχώρηση,
                # 110 αναχωρήσεις που δεν μπορούσαν ΠΟΤΕ να ταιριάξουν, και 69
                # δρομολόγια που όντως έγιναν αλλά έμεναν αταίριαστα. Αυτές
                # είναι ακριβώς οι «εξαιρέσεις»: Α7 [ΕΩΣ ΣΤΑΣΗ 2η ΚΡΥΟΝΕΡΙΟΥ],
                # Α2 [ΕΩΣ ΕΚΚΛΗΣΙΑ ΒΑΡΗΣ] και δεκάδες άλλες.
                #
                # Με μία αναχώρηση δεν υπάρχει περιστροφή: ένα καρτελάκι αρκεί.
                n_sched = conn.execute(
                    "SELECT COUNT(*) c FROM scheduled_trips "
                    "WHERE route_code=? AND schedule_date=?",
                    (rc, service_date)).fetchone()["c"]
                if not n_sched:
                    # Its timetable may have been withdrawn during the day.
                    assign_slots(conn, out, rc, service_date, 1, computed_at)
                    writer.add(rc, out)
                    continue
                slot_count = 1
            result = assign_slots(conn, out, rc, service_date, slot_count, computed_at)
            update_slot_definitions(conn, out, rc, service_date, slot_count, computed_at)
            writer.add(rc, out)
            n_assigned += result["assigned"]
            n_handoffs += result["handoffs"]
        except Exception as e:
            writer.fail(rc, e)
    writer.flush()

    build_vehicle_activity(conn, service_date, computed_at)
    conn.commit()
    return {"failed": writer.failed, "patterns": n_patterns, "assigned": n_assigned,
            "handoffs": n_handoffs}
