"""
gps_tracker.py — διελεύσεις από στίγματα GPS, με ροή (streaming).

ΤΙ ΑΛΛΑΖΕΙ ΣΕ ΣΧΕΣΗ ΜΕ ΤΗΝ ΑΝΙΧΝΕΥΣΗ ΕΞΑΦΑΝΙΣΗΣ
=================================================
Η υπάρχουσα μέθοδος συμπεραίνει ότι ένα λεωφορείο πέρασε μια στάση επειδή η
ΠΡΟΒΛΕΨΗ του έπαψε να εμφανίζεται. Αυτό είναι έμμεσο (μετράμε την πρόβλεψη του
ΟΑΣΑ, όχι το λεωφορείο), στρογγυλεμένο (το btime2 είναι ακέραια λεπτά) και
δουλεύει μόνο στις 6 ακραίες στάσεις κάθε διαδρομής.

Εδώ βλέπουμε το ίδιο το όχημα. Κάθε στίγμα προβάλλεται στην πολυγραμμή και
γίνεται ένας αριθμός: πόσα μέτρα έχει διανύσει. Όταν ο αριθμός αυτός περάσει
τη θέση μιας στάσης, η ώρα διέλευσης προκύπτει με γραμμική παρεμβολή ανάμεσα
στα δύο στίγματα. Αποτέλεσμα: ΟΛΕΣ οι στάσεις, όχι 6 — και σφάλμα λίγων
δευτερολέπτων αντί για ±30-60 s.

ΓΙΑΤΙ ΔΕΝ ΑΠΟΘΗΚΕΥΟΥΜΕ ΟΛΑ ΤΑ ΣΤΙΓΜΑΤΑ
=======================================
~1.100 οχήματα × ~1,7 στίγματα/λεπτό × ~20 ώρες ≈ 2,3 εκατ. σειρές/ημέρα,
δηλαδή ~340 MB/ημέρα με τα ευρετήρια. Σε φθηνό VPS αυτό δεν κρατιέται. Η
επεξεργασία γίνεται λοιπόν ΣΤΗ ΡΟΗ, με λίγα KB κατάστασης στη μνήμη, και
αποθηκεύεται μόνο το παράγωγο: οι διελεύσεις (~600k/ημέρα, φραγμένο).
Τα ακατέργαστα στίγματα κρατιούνται προαιρετικά και για λίγες ώρες, μόνο για
έλεγχο (--store-pings).

ΤΟ ΟΡΙΟ ΡΥΘΜΟΥ ΕΙΝΑΙ ΚΟΙΝΟ
==========================
Ο περιορισμός του ΟΑΣΑ φαίνεται να είναι ανά IP, όχι ανά endpoint: στο probe
ΚΑΙ τα δύο endpoints άρχισαν να βγάζουν 403 γύρω στα ίδια req/s. Άρα ο GPS
poller ΔΕΝ φτιάχνει δικό του budget — δέχεται τον RateLimiter του καλούντος
και μοιράζεται το ίδιο.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from oasa_time import parse_local_fix
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import db
import geo
import oasa_client as oasa
from vehicle_classification import normalize_vehicle_no

log = logging.getLogger("gps_tracker")

try:
    from zoneinfo import ZoneInfo
    _ATHENS = ZoneInfo("Europe/Athens")
except ImportError:                                   # pragma: no cover
    _ATHENS = None

# ── Παράμετροι ──────────────────────────────────────────────────────────────

# Πάνω από αυτό το κενό ανάμεσα σε δύο στίγματα, η παρεμβολή γίνεται εικασία:
# το όχημα μπορεί να στάθηκε, να έκανε παράκαμψη, ή να έσβησε ο πομπός. Οι
# ενδιάμεσες στάσεις ΔΕΝ καταγράφονται τότε — προτιμούμε κενό από ψεύτικη
# ακρίβεια. Στα κανονικά ~35 s ανανέωσης αυτό δεν ενεργοποιείται σχεδόν ποτέ.
MAX_INTERP_GAP_S = 240.0

# Οπισθοχώρηση πάνω από αυτό ⇒ νέα βόλτα (το όχημα γύρισε στην αφετηρία), όχι
# θόρυβος GPS. Κάτω από αυτό είναι απλώς ανακρίβεια στίγματος και αγνοείται.
LAP_RESET_M = 1500.0

# Πόσο κρατάμε στη μνήμη ένα όχημα που έπαψε να εμφανίζεται.
STATE_TTL_S = 3600.0

# Ελάχιστη μετακίνηση για να θεωρηθεί ότι το όχημα προχώρησε. Κάτω από αυτό
# είναι θόρυβος GPS σε στάθμευση — και θα παρήγαγε δεκάδες ψεύτικες διελεύσεις
# από ένα παρκαρισμένο λεωφορείο δίπλα σε στάση.
MIN_ADVANCE_M = 5.0

# Πάνω από αυτό, η μετακίνηση δεν είναι λεωφορείο. Τα αστικά πιάνουν 80-90 km/h
# μόνο σε λεωφόρους/Αττική Οδό, οπότε τα 100 αφήνουν περιθώριο και εξακολουθούν
# να κόβουν τα σφάλματα προβολής, που εμφανίζονται με εκατοντάδες ή χιλιάδες.
MAX_SPEED_KMH = 100.0

# ── Ανάκτηση αφετηρίας μετά από νέο γύρο ────────────────────────────────────
# ΜΕΤΡΗΜΕΝΟ (2026-08-01): μόνο το 47,7% των δρομολογίων GPS έχει μετρημένη
# αναχώρηση — αλλά το 18,3% χάνει την αφετηρία κατά ΜΙΑ ΜΟΝΟ στάση και άλλο
# 9,9% κατά δύο-τρεις. Δηλαδή το όχημα ΕΙΧΕ ήδη ξεκινήσει όταν το πιάσαμε.
#
# Αιτία: στο κλείσιμο γύρου (ή στη ραφή κυκλικής) δεν παράγαμε ΚΑΜΙΑ διέλευση.
# Όταν όμως εντοπίζεται ο νέος γύρος, το όχημα βρίσκεται συχνά ήδη 100-400 m
# μέσα στη διαδρομή — άρα έχει ΣΙΓΟΥΡΑ περάσει την αφετηρία, κι εμείς την
# πετάγαμε. Χάναμε ακριβώς τη μέτρηση που αξίζει περισσότερο απ' όλες.
#
# Εδώ, αν η νέα θέση είναι κοντά στην αρχή, οι στάσεις από το 0 ως αυτήν
# καταγράφονται, με χρόνο υπολογισμένο ΑΝΑΔΡΟΜΙΚΑ από την πρόσφατη ταχύτητα
# του ίδιου οχήματος. Μικρή απόσταση + φρέσκια ταχύτητα = μικρό σφάλμα.
# ── Ανίχνευση στάσης (dwell) ────────────────────────────────────────────────
# Η ΜΕΓΑΛΥΤΕΡΗ εναπομείνασα πηγή σφάλματος χρόνου είναι η υπόθεση σταθερής
# ταχύτητας ανάμεσα σε δύο στίγματα (μετρημένο άνω φράγμα: 11,2 s διάμεσος).
# Αλλά τα λεωφορεία ΔΕΝ κινούνται ομοιόμορφα — ΣΤΑΜΑΤΟΥΝ, ακριβώς πάνω στις
# στάσεις που θέλουμε να χρονομετρήσουμε.
#
# Όταν η πρόοδος παγώνει κοντά σε στάση, αυτό ΔΕΝ είναι θόρυβος: είναι η ίδια
# η άφιξη στη στάση. Η σωστή ώρα διέλευσης είναι η στιγμή που το όχημα
# ΣΤΑΜΑΤΗΣΕ — όχι μια παρεμβολή μέσα στο επόμενο διάστημα κίνησης, που πέφτει
# συστηματικά ΑΡΓΟΤΕΡΑ.
#
# Επιπλέον, ο χρόνος στάσης είναι ΝΕΑ πληροφορία: πόσο κρατάει η επιβίβαση σε
# κάθε στάση. Ο ΟΑΣΑ δεν το δημοσιεύει πουθενά.
DWELL_RADIUS_M = 60.0        # πόσο κοντά σε στάση μετράει ως «σταματημένο εκεί»
DWELL_MIN_S = 12.0           # κάτω από αυτό είναι φανάρι/κίνηση, όχι επιβίβαση

# ── Πορεία οχήματος ως έλεγχος ποιότητας προβολής ───────────────────────────
# Το VEH_HEADING υπάρχει σε ΚΑΘΕ απάντηση του getBusLocation και μέχρι τώρα το
# αποθηκεύαμε χωρίς να το χρησιμοποιούμε. Είναι εξαιρετικά καθαρό σήμα.
#
# ΜΕΤΡΗΜΕΝΟ, διαφορά πορείας οχήματος από τη φορά της πολυγραμμής:
#   κίνηση ΜΠΡΟΣΤΑ  (n=10.521): διάμεσος   6°, p90  27°, >90°:  1,6%
#   κίνηση ΑΝΑΠΟΔΑ  (n=   326): διάμεσος 170°, p90 178°, >90°: 85,3%
#
# Δηλαδή ένα όχημα που «πάει ανάποδα» στην πολυγραμμή κοιτά σχεδόν ακριβώς
# αντίθετα — δεν είναι θόρυβος GPS, είναι λεωφορείο που όντως ταξιδεύει προς
# την άλλη κατεύθυνση: λάθος διαδρομή, ή λάθος κλάδος κυκλικής όπου η
# πολυγραμμή περνά δύο φορές από το ίδιο σημείο.
#
# Το κατώφλι στις 120° αφήνει άνετο περιθώριο στις στροφές (p90 μπροστά: 27°)
# και κόβει καθαρά τις αντιστροφές.
MAX_HEADING_DIFF_DEG = 120.0

ORIGIN_RECOVERY_M = 800.0
FALLBACK_SPEED_MS = 5.5          # ~20 km/h, αν δεν έχουμε πρόσφατη ταχύτητα

# ── Αφετηρία και τερματικό: οι δύο στάσεις που έχουν πραγματικά σημασία ──────
# Η αφετηρία κάθεται στο dist_m = 0 της πολυγραμμής. Ο κανόνας διέλευσης απαιτεί
# prev_dist < stop_dist <= dist, που στο μηδέν ΔΕΝ ΜΠΟΡΕΙ να ισχύσει ποτέ: δεν
# υπάρχει θέση πριν από την αρχή. Αποτέλεσμα, μετρημένο: 1 διέλευση σε άκρο
# στάση στις 190 — δηλαδή χάναμε ακριβώς την αναχώρηση, το πιο σημαντικό
# μέγεθος όλου του συστήματος.
#
# Λύση: η αφετηρία μετράει λίγα μέτρα ΜΕΤΑ την ονομαστική της θέση, ώστε το
# όχημα που ξεκινά να την «περνά» κανονικά. Το τίμημα είναι μια γνωστή, μικρή
# καθυστέρηση: στα 25 m με ταχύτητα εκκίνησης ~20 km/h μιλάμε για ~4-5
# δευτερόλεπτα — ασήμαντο μπροστά στα ±30-60 s της ανίχνευσης εξαφάνισης, και
# σταθερό (άρα αφαιρέσιμο), όχι τυχαίο.
DEPART_EPS_M = 25.0

# Συμμετρικά στο τερματικό: τα λεωφορεία σταματούν λίγο πριν από το ονομαστικό
# σημείο, και το τελευταίο στίγμα πριν σβήσει ο πομπός σπάνια πέφτει ακριβώς
# πάνω του. Χωρίς ανοχή, η άφιξη απλώς δεν καταγράφεται.
ARRIVE_TOL_M = 25.0

# Πόσο κοντά στα άκρα μετράει ως «κοντά στην αφετηρία/τερματικό». Ίδιο με το
# EDGE_DEPTH του local_poller, ώστε οι δύο μέθοδοι να χαρακτηρίζουν τις στάσεις
# με τον ΙΔΙΟ τρόπο και να συγκρίνονται κατηγορία προς κατηγορία.
EDGE_DEPTH = 3


def _parse_cs_date(raw: str, poll_utc=None) -> datetime | None:
    """Parse Athens wall time. Use the UTC request clock in the repeated hour."""
    try:
        naive = parse_local_fix(raw)
    except (ValueError, AttributeError, TypeError):
        return None
    if _ATHENS is None:
        return naive.replace(tzinfo=timezone.utc)
    first = naive.replace(tzinfo=_ATHENS).astimezone(timezone.utc)
    if naive.month in (3,10) and naive.hour == 3:
        if first.astimezone(_ATHENS).replace(tzinfo=None) != naive:
            return None
        if poll_utc is not None:
            second = naive.replace(tzinfo=_ATHENS,fold=1).astimezone(timezone.utc)
            if second > first and second <= poll_utc + timedelta(seconds=5):
                return second
    return first


class RouteGeometry:
    """Πολυγραμμή + θέσεις στάσεων μιας διαδρομής, φορτωμένα μία φορά."""

    __slots__ = ("route_code", "shape", "stop_dists", "stop_codes",
                 "stop_orders", "usable", "unsupported")

    def __init__(self, conn, route_code: str, max_snap_m: float = 150.0):
        self.route_code = route_code
        self.usable = False
        self.unsupported = set()
        self.shape = None
        self.stop_dists: list[float] = []
        self.stop_codes: list[str] = []
        self.stop_orders: list[int] = []

        pts = conn.execute(
            "SELECT lat, lng, dist_m FROM route_shapes WHERE route_code=? "
            "ORDER BY seq", (route_code,)).fetchall()
        if len(pts) < 2:
            return
        offs = conn.execute(
            "SELECT stop_order, stop_code, dist_m, snap_err_m "
            "FROM stop_shape_offsets WHERE route_code=? ORDER BY stop_order",
            (route_code,)).fetchall()
        if not offs:
            return
        # Μια διαδρομή όπου οι στάσεις δεν κάθονται στην πολυγραμμή δεν είναι
        # αξιόπιστη: καλύτερα να μείνει στην παλιά μέθοδο παρά να βγάλει
        # σίγουρες αλλά λάθος ώρες.
        if not geo.supported_offsets([(o["stop_order"],o["stop_code"],o["dist_m"],o["snap_err_m"])
                                  for o in offs], max_snap_m):
            log.debug("%s: unusable or collapsed stop offsets", route_code)
            return

        self.shape = geo.RouteShape([(p["lat"], p["lng"]) for p in pts],
                                    dists=[p["dist_m"] for p in pts])
        for o in offs:
            if o["snap_err_m"] is None:
                self.unsupported.add(o["stop_order"])
            self.stop_dists.append(o["dist_m"])
            self.stop_codes.append(o["stop_code"])
            self.stop_orders.append(o["stop_order"])

        # Μετατόπιση των δύο άκρων ώστε να είναι ΔΙΑΣΧΙΣΙΜΑ (βλ. DEPART_EPS_M).
        # Γίνεται μόνο αν δεν καταπίνει τη γειτονική στάση — σε πολύ πυκνές
        # αστικές διαδρομές οι πρώτες στάσεις απέχουν λίγες δεκάδες μέτρα.
        if len(self.stop_dists) >= 2:
            if self.stop_orders[0] not in self.unsupported and self.stop_dists[0] + DEPART_EPS_M < self.stop_dists[1]:
                self.stop_dists[0] += DEPART_EPS_M
            if self.stop_orders[-1] not in self.unsupported and self.stop_dists[-1] - ARRIVE_TOL_M > self.stop_dists[-2]:
                self.stop_dists[-1] -= ARRIVE_TOL_M
        self.usable = True

    def stops_between(self, d0: float, d1: float):
        """Στάσεις με d0 < dist <= d1, με τη σειρά."""
        out = []
        for i, d in enumerate(self.stop_dists):
            if d0 < d <= d1 and self.stop_orders[i] not in getattr(self,"unsupported",()):
                out.append((self.stop_orders[i], self.stop_codes[i], d))
            elif d > d1:
                break
        return out


class GpsTracker:
    """
    Κρατά την κατάσταση κάθε οχήματος και βγάζει διελεύσεις.

    Δεν αγγίζει δίκτυο και δεν αγγίζει βάση: παίρνει στίγματα, επιστρέφει
    διελεύσεις. Έτσι δοκιμάζεται με συνθετικά δεδομένα χωρίς τίποτα ζωντανό.
    """

    def __init__(self, geometries: dict[str, RouteGeometry]):
        self.geom = geometries
        # (route_code, vehicle) → {"dist", "ts", "seen"}
        self.state: dict[tuple[str, str], dict] = {}
        self.stats = {"invalid_date": 0, "fixes": 0, "dup": 0, "unprojectable": 0,
                      "passages": 0, "laps": 0, "gap_skips": 0,
                      "impossible": 0, "origin_recovered": 0, "dwells": 0, "wrong_heading": 0}

    def prune(self, now_mono: float):
        dead = [k for k, v in self.state.items()
                if now_mono - v["seen"] > STATE_TTL_S]
        for k in dead:
            del self.state[k]

    def ingest(self, route_code: str, fixes: list[dict], *, poll_utc=None) -> list[dict]:
        """
        Δέχεται την απάντηση του getBusLocation για μία διαδρομή.
        Επιστρέφει τις νέες διελεύσεις που προέκυψαν.
        """
        g = self.geom.get(route_code)
        if g is None or not g.usable:
            return []

        out: list[dict] = []
        now_mono = time.monotonic()

        for f in fixes:
            veh = normalize_vehicle_no(f.get("VEH_NO") or "")
            if not veh:
                continue
            ts = _parse_cs_date(f.get("CS_DATE") or "", poll_utc)
            if ts is None:
                self.stats["invalid_date"] += 1
                continue
            try:
                lat = float(f["CS_LAT"])
                lng = float(f["CS_LNG"])
            except (KeyError, TypeError, ValueError):
                continue

            try:
                heading = float(f.get("VEH_HEADING"))
            except (TypeError, ValueError):
                heading = None

            self.stats["fixes"] += 1
            key = (route_code, veh)
            prev = self.state.get(key)

            # Ρωτάμε πιο συχνά από όσο ανανεώνει ο ΟΑΣΑ (~35 s), οπότε το ίδιο
            # στίγμα επιστρέφεται πολλές φορές. Χωρίς αυτό, κάθε επανάληψη θα
            # μετρούσε ως «νέα» μέτρηση με μηδενική κίνηση.
            if prev is not None and ts <= prev["ts"]:
                self.stats["dup"] += 1
                prev["seen"] = now_mono
                continue

            near = prev["dist"] if prev is not None else None
            proj = g.shape.project(lat, lng, near_dist=near)
            if proj is None:
                self.stats["unprojectable"] += 1
                continue
            dist, _err = proj

            # ΕΛΕΓΧΟΣ ΠΟΡΕΙΑΣ: αν το όχημα κοιτά αντίθετα από τη φορά της
            # διαδρομής σε αυτό το σημείο, η προβολή δεν περιγράφει την
            # πραγματική του θέση σε ΑΥΤΗ τη διαδρομή. Δεν παράγουμε διελεύσεις
            # και δεν μετακινούμε την κατάσταση — περιμένουμε καθαρό στίγμα.
            if heading is not None:
                brg = g.shape.bearing_at(dist)
                if brg is not None:
                    diff = abs(((heading - brg + 180.0) % 360.0) - 180.0)
                    if diff > MAX_HEADING_DIFF_DEG:
                        self.stats["wrong_heading"] += 1
                        continue

            if prev is not None:
                gap_s = (ts - prev["ts"]).total_seconds()
                advance = dist - prev["dist"]
                kmh = (abs(advance) / gap_s * 3.6) if gap_s > 0 else 0.0

                # ΡΑΦΗ vs ΠΡΑΓΜΑΤΙΚΗ ΚΙΝΗΣΗ: το «άλμα > μισή διαδρομή» ΔΕΝ
                # αρκεί από μόνο του — με μεγάλο κενό στιγμάτων ένα όχημα
                # μπορεί κάλλιστα να διανύσει μισή διαδρομή κανονικά. Αυτό που
                # ξεχωρίζει την αναδίπλωση ραφής είναι ότι απαιτεί ΑΔΥΝΑΤΗ
                # ταχύτητα. Χωρίς τον έλεγχο χρόνου, γνήσια κίνηση κατατασσόταν
                # ως νέος γύρος και οι διελεύσεις της χάνονταν.
                seam_wrap = advance > g.shape.total / 2 and kmh > MAX_SPEED_KMH
                if advance < -LAP_RESET_M or seam_wrap:
                    # ΝΕΟΣ ΓΥΡΟΣ. Αν το όχημα έχει ήδη προχωρήσει λίγο μέσα στη
                    # διαδρομή, οι στάσεις που μεσολαβούν έχουν ΣΙΓΟΥΡΑ περαστεί.
                    if 0 < dist <= ORIGIN_RECOVERY_M:
                        spd = prev.get("speed_ms") or FALLBACK_SPEED_MS
                        t_end = ts.timestamp()
                        for order, code, sd_ in g.stops_between(-1.0, dist):
                            # πόσο πριν από ΤΩΡΑ περάστηκε αυτή η στάση
                            back = max(0.0, (dist - sd_) / max(spd, 0.5))
                            if back > MAX_INTERP_GAP_S:
                                continue        # πολύ πίσω για να το ισχυριστούμε
                            out.append({
                                "route_code": route_code,
                                "stop_code":  code,
                                "stop_order": order,
                                "vehicle_no": veh,
                                "anchor": "OriginRecovered",
                                "gap_s": back,
                                "snap_err_m": _err,
                                "passed_at":  datetime.fromtimestamp(
                                    t_end - back, tz=timezone.utc),
                            })
                            self.stats["passages"] += 1
                            self.stats["origin_recovered"] += 1
                    # Επέστρεψε στην αρχή ⇒ νέα βόλτα. Καμία διέλευση δεν
                    # παράγεται «προς τα πίσω».
                    #
                    # ΡΑΦΗ ΚΥΚΛΙΚΗΣ: σε κυκλική διαδρομή το 0 και το ΜΗΚΟΣ είναι
                    # το ΙΔΙΟ φυσικό σημείο. Όχημα που κινείται με φθίνουσα
                    # απόσταση και περνά τη ραφή φαίνεται να ΠΗΔΑΕΙ ΜΠΡΟΣΤΑ σχεδόν
                    # ολόκληρη τη διαδρομή. Μετρημένο στη γραμμή 5366 (κυκλική,
                    # 33,2 km): άλμα +29.860 m σε 90 s — 1.194 km/h — που παρήγαγε
                    # 53 ΨΕΥΤΙΚΕΣ διελεύσεις από μία μετάβαση. Άλμα μεγαλύτερο από
                    # μισή διαδρομή είναι πάντα αναδίπλωση ραφής, ποτέ πραγματική
                    # κίνηση.
                    self.stats["laps"] += 1
                elif kmh > MAX_SPEED_KMH:   # σφάλμα προβολής, όχι ραφή
                    # Ό,τι δεν έπιασε ο έλεγχος ραφής: σφάλμα προβολής, GPS που
                    # ξεφεύγει, ή όχημα που άλλαξε διαδρομή. Δεν παράγουμε
                    # διελεύσεις — απλώς επαναπροσδιορίζουμε τη θέση.
                    self.stats["impossible"] += 1
                elif gap_s > MAX_INTERP_GAP_S:
                    self.stats["gap_skips"] += 1
                elif advance < MIN_ADVANCE_M:
                    # ΑΚΙΝΗΤΟ: ξεκινά (ή συνεχίζει) στάση. Κρατάμε ΠΟΤΕ άρχισε.
                    if prev.get("stall_since") is None:
                        prev["stall_since"] = prev["ts"]
                        prev["stall_dist"] = prev["dist"]
                elif advance >= MIN_ADVANCE_M:
                    t0 = prev["ts"].timestamp()
                    t1 = ts.timestamp()
                    stall_since = prev.get("stall_since")
                    stall_dist = prev.get("stall_dist")
                    for order, code, sd in g.stops_between(prev["dist"], dist):
                        secs = geo.interpolate_crossing(
                            prev["dist"], t0, dist, t1, sd)
                        dwell_s = None
                        # Αν το όχημα ήταν ΣΤΑΜΑΤΗΜΕΝΟ δίπλα σε αυτή τη στάση,
                        # η άφιξη είναι η στιγμή που ακινητοποιήθηκε — όχι μια
                        # παρεμβολή μέσα στο διάστημα που ξαναξεκίνησε.
                        # ΠΟΤΕ στην ΑΦΕΤΗΡΙΑ. Εκεί το ζητούμενο είναι η ώρα
                        # ΑΝΑΧΩΡΗΣΗΣ, όχι άφιξης — ένα λεωφορείο σταθμευμένο
                        # στην αφετηρία επί 20 λεπτά θα έπαιρνε ως «αναχώρηση»
                        # τη στιγμή που πάρκαρε. Στο τερματικό ισχύει το
                        # αντίθετο: εκεί η ακινητοποίηση ΕΙΝΑΙ η άφιξη.
                        is_origin = (order == g.stop_orders[0])
                        if (not is_origin
                                and stall_since is not None and stall_dist is not None
                                and abs(sd - stall_dist) <= DWELL_RADIUS_M):
                            d_s = (prev["ts"] - stall_since).total_seconds()
                            if d_s >= DWELL_MIN_S:
                                secs = stall_since.timestamp()
                                dwell_s = round(d_s, 1)
                                self.stats["dwells"] += 1
                        passed = datetime.fromtimestamp(secs, tz=timezone.utc)
                        out.append({
                            "route_code":  route_code,
                            "stop_code":   code,
                            "stop_order":  order,
                            "vehicle_no":  veh,
                            "passed_at":   passed,
                            "dwell_s":     dwell_s,
                            "anchor": "Dwell" if dwell_s is not None else "Interpolated",
                            "gap_s": 0.0 if dwell_s is not None else gap_s,
                            "snap_err_m": _err,
                        })
                        self.stats["passages"] += 1

            # The outgoing lap cannot inherit a dwell at the previous
            # terminal. A backward lap reset also counts as movement.
            moved = prev is not None and (advance >= MIN_ADVANCE_M or advance < -LAP_RESET_M)
            carry_since = None if (prev is None or moved) else prev.get("stall_since")
            carry_dist = None if (prev is None or moved) else prev.get("stall_dist")
            spd = None
            if prev is not None:
                _gap = (ts - prev["ts"]).total_seconds()
                _adv = dist - prev["dist"]
                if _gap > 0 and 0 < _adv < g.shape.total / 2:
                    spd = _adv / _gap
            self.state[key] = {"dist": dist, "ts": ts, "seen": now_mono,
                               "speed_ms": spd or (prev or {}).get("speed_ms"),
                               "stall_since": carry_since,
                               "stall_dist": carry_dist}

        if len(self.state) > 5000:
            self.prune(now_mono)
        return out


def load_geometries(conn, route_codes: list[str] | None = None
                    ) -> dict[str, RouteGeometry]:
    if route_codes is None:
        route_codes = [r["route_code"] for r in
                       conn.execute("SELECT route_code FROM routes")]
    out = {}
    skipped = 0
    for rc in route_codes:
        g = RouteGeometry(conn, rc)
        if g.usable:
            out[rc] = g
        else:
            skipped += 1
    log.info("Γεωμετρία: %d διαδρομές έτοιμες, %d χωρίς χρησιμοποιήσιμο σχήμα",
             len(out), skipped)
    return out


# ── Ενσωμάτωση με poller ────────────────────────────────────────────────────

def stop_type_for(order: int, lo: int, hi: int) -> str:
    """Ίδιες κατηγορίες με τον local_poller, ώστε οι δύο μέθοδοι να συγκρίνονται."""
    if order == lo:
        return "origin"
    if order == hi:
        return "terminus"
    if order < lo + EDGE_DEPTH:
        return "near_origin"
    if order > hi - EDGE_DEPTH:
        return "near_terminus"
    return "middle"


def passage_rows(passages, bounds):
    for p in passages:
        lo, hi = bounds.get(p["route_code"], (None, None))
        stype = (stop_type_for(p["stop_order"], lo, hi)
                 if lo is not None else "middle")
        yield (p["route_code"], p["stop_code"], stype, p["stop_order"],
               p["vehicle_no"], p["passed_at"].isoformat(),
               db.athens_service_date(p["passed_at"]), "gps", p.get("dwell_s"),
               p.get("anchor"), p.get("gap_s"), p.get("snap_err_m"))


def write_passages(conn, passages: list[dict], bounds: dict,
                   recorded_at: str) -> int:
    from passage_spool import INSERT
    return sum(conn.execute(INSERT, (*row, recorded_at)).rowcount
               for row in passage_rows(passages, bounds))


def route_bounds(conn) -> dict:
    return {r["route_code"]: (r["lo"], r["hi"]) for r in conn.execute(
        "SELECT route_code, MIN(stop_order) lo, MAX(stop_order) hi "
        "FROM stops GROUP BY route_code")}


def run(rate: float = 18.0, duration_s: float | None = None,
        route_codes: list[str] | None = None, store_pings: bool = False,
        limiter=None, stop_event: threading.Event | None = None, result_q=None, budget=None):
    """
    Βρόχος GPS: round-robin σε όλες τις διαδρομές, με όριο ρυθμού.

    rate: κλήσεις/δευτ. ΑΠΟΚΛΕΙΣΤΙΚΑ για το getBusLocation, αν δεν δοθεί κοινός
    limiter. Στο δίκτυο των ~715 διαδρομών, τα 18/s δίνουν κύκλο ~40 s — ίδια
    τάξη με τη συχνότητα ανανέωσης του ΟΑΣΑ (~35 s), άρα χάνονται ελάχιστα
    στίγματα ενώ ο ρυθμός μένει μέσα στην καθαρή ζώνη (<1% 403 έως ~20/s).
    """
    conn = db.get_connection()
    try:
        conn.execute("PRAGMA busy_timeout=5000")
    except Exception:
        pass

    if route_codes is None:
        route_codes = [r["route_code"] for r in
                       conn.execute("SELECT route_code FROM routes ORDER BY route_code")]
    geoms = load_geometries(conn, route_codes)
    active = [rc for rc in route_codes if rc in geoms]
    if not active:
        log.error("Καμία διαδρομή με γεωμετρία — τρέξε πρώτα sync_shapes.py")
        return {}

    bounds = route_bounds(conn)
    tracker = GpsTracker(geoms)
    lim = limiter or oasa._SimpleLimiter(rate)
    cycle_s = len(active) / rate
    log.info("GPS: %d διαδρομές στα %.0f req/s → κύκλος ~%.0fs",
             len(active), rate, cycle_s)

    started = time.time()
    i = 0
    written = 0
    errors = {"total": 0, "forbidden": 0, "empty": 0}
    last_commit = time.time()
    last_log = time.time()

    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            if duration_s is not None and time.time() - started >= duration_s:
                break

            rc = active[i % len(active)]
            i += 1
            if budget is not None:
                if not budget.acquire("gps", stop_event):
                    break
            else:
                lim.acquire()
            # ΜΕΤΡΑΜΕ τα σφάλματα αντί να τα καταπίνουμε. Μαθημένο ακριβά: ο
            # poller του getStopArrivals τυλίγει τα πάντα σε `except Exception:
            # pass`, οπότε το ποσοστό 403 του ήταν ΑΟΡΑΤΟ — και μια «διόρθωση»
            # που βασίστηκε στα συμπτώματα των logs αντί σε μέτρηση έκανε 66
            # γραμμές να αποτύχουν. Ένας μετρητής που δεν κοιτάς είναι το ίδιο
            # με μετρητή που δεν υπάρχει.
            try:
                poll_utc = datetime.now(timezone.utc)
                fixes = oasa.get_bus_location(rc)
            except oasa.OasaApiError as e:
                errors["total"] += 1
                if budget is not None:
                    budget.record("gps", e.outcome, e.retry_after)
                if e.outcome == "403":
                    errors["forbidden"] += 1
                continue
            except Exception:
                errors["total"] += 1
                if budget is not None:
                    budget.record("gps", "unexpected")
                log.exception("Failed GPS poll for %s", rc)
                continue
            if not fixes:
                if budget is not None:
                    budget.record("gps", "empty")
                errors["empty"] += 1
                continue

            invalid_before = tracker.stats["invalid_date"]
            new = tracker.ingest(rc, fixes, poll_utc=poll_utc)
            if budget is not None:
                budget.record("gps", "invalid_date" if tracker.stats["invalid_date"] > invalid_before else "ok")
            if new and result_q is not None:
                result_q.put(("gps", list(passage_rows(new, bounds))))
            elif new:
                written += write_passages(conn, new, bounds, db.now_utc_iso())

            if store_pings:
                polled = db.now_utc_iso()
                for f in fixes:
                    ts = _parse_cs_date(f.get("CS_DATE") or "", poll_utc)
                    if ts is None:
                        continue
                    try:
                        conn.execute(
                            "INSERT OR IGNORE INTO vehicle_pings "
                            "(route_code, vehicle_no, lat, lng, ts_utc, "
                            " polled_at, heading) VALUES (?,?,?,?,?,?,?)",
                            (rc, str(f.get("VEH_NO")), float(f["CS_LAT"]),
                             float(f["CS_LNG"]), ts.isoformat(), polled,
                             int(f.get("VEH_HEADING") or 0)))
                    except Exception:
                        pass

            if time.time() - last_commit > 2.0:
                conn.commit()
                last_commit = time.time()
            if time.time() - last_log > 60.0:
                s = tracker.stats
                pct403 = (100.0 * errors["forbidden"] / i) if i else 0.0
                log.info("GPS: κλήσεις=%d στίγματα=%d (διπλά=%d) διελεύσεις=%d "
                         "γραμμένες=%d | 403=%d (%.2f%%) σφάλματα=%d κενές=%d "
                         "| βόλτες=%d εκτός_σχήματος=%d κενά=%d οχήματα=%d",
                         i, s["fixes"], s["dup"], s["passages"], written,
                         errors["forbidden"], pct403, errors["total"],
                         errors["empty"], s["laps"], s["unprojectable"],
                         s["gap_skips"], len(tracker.state))
                last_log = time.time()
    finally:
        try:
            conn.commit()
        finally:
            conn.close()

    return {**tracker.stats, "written": written, "calls": i,
            "http_403": errors["forbidden"], "api_errors": errors["total"],
            "empty_routes": errors["empty"],
            "pct_403": round(100.0 * errors["forbidden"] / i, 3) if i else 0.0,
            "elapsed_s": round(time.time() - started, 1)}


def main():
    import argparse
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="GPS passage tracker")
    ap.add_argument("--rate", type=float, default=18.0)
    ap.add_argument("--minutes", type=float, default=None,
                    help="τρέξε τόση ώρα και σταμάτα (αλλιώς: για πάντα)")
    ap.add_argument("--routes", default=None, help="λίστα route_code χωρισμένη με κόμμα")
    ap.add_argument("--store-pings", action="store_true",
                    help="κράτα και τα ακατέργαστα στίγματα (μόνο για έλεγχο)")
    args = ap.parse_args()

    db.ensure_schema()
    rcs = args.routes.split(",") if args.routes else None
    stats = run(rate=args.rate,
                duration_s=args.minutes * 60 if args.minutes else None,
                route_codes=rcs, store_pings=args.store_pings)
    log.info("Τέλος: %s", stats)


if __name__ == "__main__":
    main()
