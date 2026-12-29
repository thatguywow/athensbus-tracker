-- Athens Bus Tracker — SQLite schema
-- Raw/high-volume tables pruned to rolling windows by compute_daily_report.py
-- Computed/summary tables kept forever (small, ~few KB/day)

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- ─────────────────────── Master data (synced weekly, locally) ───────────────────────

CREATE TABLE IF NOT EXISTS lines (
    line_code   TEXT PRIMARY KEY,
    line_id     TEXT,
    descr       TEXT,
    descr_eng   TEXT,
    last_synced TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS routes (
    route_code   TEXT PRIMARY KEY,
    line_code    TEXT NOT NULL REFERENCES lines(line_code),
    descr        TEXT,
    descr_eng    TEXT,
    route_type   TEXT,   -- '1'=outbound, '2'=inbound
    distance_m   REAL,
    last_synced  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_routes_line ON routes(line_code);

CREATE TABLE IF NOT EXISTS stops (
    route_code   TEXT NOT NULL REFERENCES routes(route_code),
    stop_order   INTEGER NOT NULL,
    stop_code    TEXT NOT NULL,
    stop_id      TEXT,
    descr        TEXT,
    descr_eng    TEXT,
    lat          REAL,
    lng          REAL,
    last_synced  TEXT NOT NULL,
    PRIMARY KEY (route_code, stop_order)
);
CREATE INDEX IF NOT EXISTS idx_stops_route ON stops(route_code);
CREATE INDEX IF NOT EXISTS idx_stops_code  ON stops(stop_code);

-- ─────────────────────── Schedule data (synced daily, locally) ──────────────────────

CREATE TABLE IF NOT EXISTS scheduled_trips (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    route_code      TEXT NOT NULL REFERENCES routes(route_code),
    schedule_date   TEXT NOT NULL,
    departure_time  TEXT,           -- HH:MM:SS theoretical departure from origin
    raw_sdd_code    TEXT,
    last_synced     TEXT NOT NULL,
    UNIQUE(route_code, schedule_date, departure_time, raw_sdd_code)
);
CREATE INDEX IF NOT EXISTS idx_sched_route_date ON scheduled_trips(route_code, schedule_date);

-- ─────────────────────── Raw live data (rolling 30-day window) ──────────────────────

CREATE TABLE IF NOT EXISTS vehicle_pings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    route_code  TEXT NOT NULL,
    vehicle_no  TEXT NOT NULL,
    lat         REAL NOT NULL,
    lng         REAL NOT NULL,
    ts_utc      TEXT NOT NULL,
    polled_at   TEXT NOT NULL,
    UNIQUE(route_code, vehicle_no, ts_utc)
);
CREATE INDEX IF NOT EXISTS idx_pings_route_ts   ON vehicle_pings(route_code, ts_utc);
CREATE INDEX IF NOT EXISTS idx_pings_vehicle_ts ON vehicle_pings(vehicle_no, ts_utc);
CREATE INDEX IF NOT EXISTS idx_pings_polled_at  ON vehicle_pings(polled_at);

-- Terminus arrival observations from getStopArrivals (rolling 30-day window)
CREATE TABLE IF NOT EXISTS terminus_observations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    route_code      TEXT NOT NULL,
    stop_code       TEXT NOT NULL,
    stop_type       TEXT NOT NULL,  -- 'origin' or 'terminus'
    vehicle_no      TEXT,           -- if OASA provides it
    predicted_mins  INTEGER,        -- minutes until arrival as reported by OASA
    observed_at     TEXT NOT NULL,  -- ISO8601 UTC when we polled
    UNIQUE(route_code, stop_code, vehicle_no, observed_at)
);
CREATE INDEX IF NOT EXISTS idx_terminus_route ON terminus_observations(route_code, observed_at);

-- ─────────────────────── Computed trips (see purge_details.py) ──────────────────────────────

CREATE TABLE IF NOT EXISTS trips (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    route_code      TEXT NOT NULL,
    vehicle_no      TEXT NOT NULL,
    service_date    TEXT NOT NULL,
    started_at      TEXT NOT NULL,      -- ISO8601 UTC, departure from origin
    ended_at        TEXT NOT NULL,      -- ISO8601 UTC, last observed ping
    terminus_arrived_at TEXT,           -- arrival at terminus; NULL if trip never completed
    stop_count      INTEGER NOT NULL,
    computed_at     TEXT NOT NULL,
    -- Times from the passages of this trip alone, before chain_consistency
    -- compares the trips of one bus. NULL on rows from before 2026-12-30.
    built_started_at TEXT,
    built_arrived_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_trips_route_date   ON trips(route_code, service_date);
CREATE INDEX IF NOT EXISTS idx_trips_vehicle_date ON trips(vehicle_no, service_date);
CREATE INDEX IF NOT EXISTS idx_trips_date         ON trips(service_date);

CREATE TABLE IF NOT EXISTS trip_stop_times (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id     INTEGER NOT NULL REFERENCES trips(id),
    stop_code   TEXT NOT NULL,
    stop_order  INTEGER NOT NULL,
    passed_at   TEXT NOT NULL,
    distance_m  REAL,
    method      TEXT,   -- 'passage', 'interpolated', 'snapped', 'terminus_observed'
    -- Raw passage source is NULL when unavailable on historical rows.
    source_method TEXT,
    gps_anchor TEXT,
    gps_gap_s REAL,
    gps_error_m REAL
);
CREATE INDEX IF NOT EXISTS idx_tst_trip ON trip_stop_times(trip_id);

CREATE TABLE IF NOT EXISTS vehicle_departures (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    vehicle_no      TEXT NOT NULL,
    route_code      TEXT NOT NULL,
    service_date    TEXT NOT NULL,
    departed_at     TEXT NOT NULL,
    trip_id         INTEGER REFERENCES trips(id),
    computed_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vd_date          ON vehicle_departures(service_date);
CREATE INDEX IF NOT EXISTS idx_vd_vehicle_date  ON vehicle_departures(vehicle_no, service_date);
-- Deleting a trip checks this foreign key. Without the index every deleted trip
-- reads the whole table, and one recalculation takes over an hour.
CREATE INDEX IF NOT EXISTS idx_vd_trip          ON vehicle_departures(trip_id);
CREATE INDEX IF NOT EXISTS idx_vd_route_date    ON vehicle_departures(route_code, service_date);

-- ─────────────────────── Rotation slots (kept forever) ──────────────────────────────

-- The inferred rotation pattern for a route: how many slots, what headway
CREATE TABLE IF NOT EXISTS rotation_patterns (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    route_code      TEXT NOT NULL,
    service_date    TEXT NOT NULL,
    slot_count      INTEGER NOT NULL,   -- how many buses in rotation
    headway_mins    REAL NOT NULL,      -- average gap between consecutive departures (mins)
    cycle_mins      REAL NOT NULL,      -- full round-trip cycle time (headway * slot_count)
    computed_at     TEXT NOT NULL,
    UNIQUE(route_code, service_date)
);
CREATE INDEX IF NOT EXISTS idx_rp_route_date ON rotation_patterns(route_code, service_date);

-- Each observed trip assigned to a rotation slot
CREATE TABLE IF NOT EXISTS slot_assignments (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id             INTEGER NOT NULL REFERENCES trips(id),
    route_code          TEXT NOT NULL,
    service_date        TEXT NOT NULL,
    slot_number         INTEGER NOT NULL,   -- 1-based, slot 1 = first departure of day
    scheduled_departure TEXT,               -- matched theoretical departure time HH:MM:SS
    departure_deviation_mins REAL,          -- actual - scheduled in minutes (+ = late)
    computed_at         TEXT NOT NULL,
    UNIQUE(trip_id)
);
CREATE INDEX IF NOT EXISTS idx_sa_route_date ON slot_assignments(route_code, service_date);
CREATE INDEX IF NOT EXISTS idx_sa_slot       ON slot_assignments(route_code, service_date, slot_number);
CREATE INDEX IF NOT EXISTS idx_sa_date       ON slot_assignments(service_date);

-- When a different vehicle takes over a slot mid-day (shift change / break / handoff)
CREATE TABLE IF NOT EXISTS slot_handoffs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    route_code      TEXT NOT NULL,
    service_date    TEXT NOT NULL,
    slot_number     INTEGER NOT NULL,
    outgoing_vehicle TEXT NOT NULL,
    incoming_vehicle TEXT NOT NULL,
    handoff_time    TEXT NOT NULL,      -- ISO8601 UTC
    gap_mins        REAL,               -- gap between last outgoing trip and first incoming trip
    computed_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sh_route_date ON slot_handoffs(route_code, service_date);

-- Daily summary per vehicle: all routes it ran, all slots it covered
CREATE TABLE IF NOT EXISTS vehicle_activity (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    vehicle_no      TEXT NOT NULL,
    service_date    TEXT NOT NULL,
    route_code      TEXT NOT NULL,
    slot_number     INTEGER,
    trip_count      INTEGER NOT NULL DEFAULT 0,
    first_departure TEXT,           -- ISO8601 UTC
    last_departure  TEXT,           -- ISO8601 UTC
    total_mins      REAL,           -- total time on this route this day
    computed_at     TEXT NOT NULL,
    UNIQUE(vehicle_no, service_date, route_code, slot_number)
);
CREATE INDEX IF NOT EXISTS idx_va_date    ON vehicle_activity(service_date);
CREATE INDEX IF NOT EXISTS idx_va_vehicle ON vehicle_activity(vehicle_no, service_date);

-- ─────────────────────── Daily rollup stats (kept forever) ──────────────────────────

CREATE TABLE IF NOT EXISTS daily_route_stats (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    route_code              TEXT NOT NULL,
    service_date            TEXT NOT NULL,
    actual_trip_count       INTEGER NOT NULL DEFAULT 0,
    scheduled_trip_count    INTEGER NOT NULL DEFAULT 0,
    completion_pct          REAL,
    distinct_vehicles       INTEGER NOT NULL DEFAULT 0,
    avg_deviation_mins      REAL,   -- average lateness across all trips
    slot_count              INTEGER,
    computed_at             TEXT NOT NULL,
    UNIQUE(route_code, service_date)
);
CREATE INDEX IF NOT EXISTS idx_drs_date  ON daily_route_stats(service_date);
CREATE INDEX IF NOT EXISTS idx_drs_route ON daily_route_stats(route_code);

-- Pipeline bookkeeping
CREATE TABLE IF NOT EXISTS job_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_name    TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    status      TEXT,
    detail      TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobruns_name_time ON job_runs(job_name, started_at);

-- ─────────────────────── Persistent slot definitions (kept forever) ──────────
-- Stores the stable slot structure per route: how many slots, what cycle.
-- Updated weekly from observed data. Used to label slots consistently
-- across days even before today's vehicle assignments are known.
CREATE TABLE IF NOT EXISTS slot_definitions (
    route_code      TEXT NOT NULL,
    slot_number     INTEGER NOT NULL,
    typical_first_dep TEXT,     -- typical first departure of day for this slot HH:MM
    typical_interval_mins REAL, -- typical interval between this slot's departures
    last_updated    TEXT NOT NULL,
    PRIMARY KEY (route_code, slot_number)
);

-- ─────────────────── Persistent rotation per route+direction ─────────────────
-- Accumulates the stable slot_count (number of καρτελάκια) across many days.
-- The pattern locks once enough clean days confirm the same count.
-- Only changes when the timetable changes (summer/winter).
CREATE TABLE IF NOT EXISTS route_rotation (
    route_code       TEXT PRIMARY KEY,
    slot_count       INTEGER NOT NULL,
    median_cycle_mins REAL,
    median_headway_mins REAL,
    median_trip_duration_mins REAL,   -- typical origin→terminus time (persistent)
    duration_samples TEXT,            -- JSON list of recent duration observations
    confidence_days  INTEGER DEFAULT 1,   -- how many days confirmed this count
    cycle_samples    TEXT,                -- JSON list of recent cycle observations
    last_updated     TEXT NOT NULL
);

-- ─────────── Exact stop passages via "disappearance detection" ───────────────
-- When a vehicle's arrival prediction at a stop DISAPPEARS between two polls,
-- it means the vehicle passed that stop. The pass time is the prediction from
-- the last poll (last_poll + btime2), which is OASA's own estimate — far more
-- accurate than the poll time. Used for exact departure (origin) and arrival
-- (terminus) times. Adapted from fragkakis/athensbus StopSyncer.
CREATE TABLE IF NOT EXISTS stop_passages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    route_code   TEXT NOT NULL,
    stop_code    TEXT NOT NULL,
    stop_type    TEXT NOT NULL,        -- 'origin' | 'near_origin' | 'near_terminus' | 'terminus'
    stop_order   INTEGER,              -- position in route (for back-calculation)
    vehicle_no   TEXT NOT NULL,
    passed_at    TEXT NOT NULL,        -- ISO8601 UTC, OASA-predicted exact pass time
    service_date TEXT NOT NULL,
    recorded_at  TEXT NOT NULL,
    -- stop_order IS part of the key: on LOOP routes the same stop_code is both
    -- the origin (order 1) and the terminus (order N). Without stop_order the
    -- terminus row collided with the origin row and was silently dropped by
    -- INSERT OR IGNORE — every lap lost its measured arrival.
    method TEXT NOT NULL DEFAULT 'disappearance',
    dwell_s REAL,
    gps_anchor TEXT,
    gps_gap_s REAL,
    gps_error_m REAL,
    -- Keep independent sensors even if they agree to the microsecond.
    UNIQUE(route_code, stop_code, stop_order, vehicle_no, passed_at, method)
);
CREATE INDEX IF NOT EXISTS idx_passages_route_date ON stop_passages(route_code, service_date);
-- Reconstruction spans service-day boundaries and filters on UTC time.
CREATE INDEX IF NOT EXISTS idx_passages_route_time ON stop_passages(route_code, passed_at);
CREATE INDEX IF NOT EXISTS idx_passages_vehicle ON stop_passages(vehicle_no, service_date);
-- Finding expired rows must not read the whole table while holding the lock.
CREATE INDEX IF NOT EXISTS idx_passages_time ON stop_passages(passed_at);

-- ─────────── Normal (theoretical) timetable for three-way comparison ─────────
-- The standard schedule that SHOULD run (Προβλεπόμενα), from getSchedLines with
-- the day-type sdc_code. Compared against the daily revised plan (scheduled_trips)
-- and the executed trips to reveal planned cuts vs unplanned failures.
CREATE TABLE IF NOT EXISTS normal_schedule (
    route_code     TEXT NOT NULL,
    schedule_date  TEXT NOT NULL,
    departure_time TEXT NOT NULL,
    sdc_code       TEXT,
    last_synced    TEXT NOT NULL,
    UNIQUE(route_code, schedule_date, departure_time)
);
CREATE INDEX IF NOT EXISTS idx_normal_sched_route_date ON normal_schedule(route_code, schedule_date);

-- ─────────── Persistent per-segment travel times (origin → near stops) ───────
-- Median minutes from the origin to each near-origin stop_order, accumulated
-- across days. Lets us subtract the REAL origin→stop time when back-calculating
-- departure, instead of assuming uniform speed (removes the early-bias).
CREATE TABLE IF NOT EXISTS segment_times (
    route_code   TEXT NOT NULL,
    stop_order   INTEGER NOT NULL,
    median_mins  REAL,
    samples      TEXT,
    last_updated TEXT NOT NULL,
    UNIQUE(route_code, stop_order)
);

-- ── Data-quality audit ─────────────────────────────────────────────────────
-- Physical-law violations found in the computed result. Bounded by design:
-- per-day COUNTS live in audit_summary (a handful of rows), while individual
-- examples in audit_findings are capped per type per day, so the tables stay
-- in the low-MB range forever under the usual 30-day retention.
CREATE TABLE IF NOT EXISTS audit_summary (
    service_date  TEXT NOT NULL,
    finding_type  TEXT NOT NULL,
    count         INTEGER NOT NULL,
    computed_at   TEXT NOT NULL,
    PRIMARY KEY (service_date, finding_type)
);

CREATE TABLE IF NOT EXISTS audit_findings (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    service_date  TEXT NOT NULL,
    finding_type  TEXT NOT NULL,
    route_code    TEXT,
    line_id       TEXT,
    vehicle_no    TEXT,
    trip_id       INTEGER,
    detail        TEXT,
    computed_at   TEXT NOT NULL,
    UNIQUE(service_date, finding_type, route_code, trip_id, detail)
);
CREATE INDEX IF NOT EXISTS idx_audit_findings_date
    ON audit_findings(service_date, finding_type);

-- ── Terminal identity per stop (from OASA getStopNameAndXY → isTerminal) ────
-- Two routes whose ends share the same terminal_id physically end at the SAME
-- place: the arrival of one and the departure of the other are one event. This
-- is the authoritative replacement for the 300m distance heuristic, and it is
-- refreshed automatically by sync_master_data (weekly or manual).
CREATE TABLE IF NOT EXISTS stop_terminals (
    stop_code    TEXT PRIMARY KEY,
    terminal_id  TEXT,
    last_synced  TEXT NOT NULL
);

-- ── Route geometry: the actual driven path ──────────────────────────────────
-- From webGetRoutesDetailsAndStops (`details` array: routed_x/routed_y/
-- routed_order). Until now the only geometry we had was the stop coordinates,
-- and _stop_distances approximated the route as straight lines BETWEEN stops —
-- which under-measures every curve and every one-way detour. That approximation
-- is the x-axis of every linear fit and every distance-weighted estimate, so
-- its error propagates into departure/arrival times everywhere.
--
-- dist_m is the cumulative along-shape distance, precomputed at sync time: the
-- projection runs on every GPS fix, so it must not recompute the whole
-- polyline each call.
CREATE TABLE IF NOT EXISTS route_shapes (
    route_code  TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    lat         REAL NOT NULL,
    lng         REAL NOT NULL,
    dist_m      REAL NOT NULL,
    last_synced TEXT NOT NULL,
    PRIMARY KEY (route_code, seq)
);

-- Where each stop sits ALONG that shape. This is the join that makes GPS
-- useful: a ping projects to a scalar "metres travelled", and a stop is just
-- another scalar, so the passage time is a linear interpolation between the
-- two fixes that straddle it — no guessing which stop a bus is "near".
--
-- snap_err_m records how far the stop was from the polyline. A large value
-- means the shape and the stop list disagree (stale sync, or OASA returned a
-- detour shape with the normal stop list); the GPS derivation skips those
-- routes rather than emitting confident nonsense.
CREATE TABLE IF NOT EXISTS stop_shape_offsets (
    route_code  TEXT NOT NULL,
    stop_order  INTEGER NOT NULL,
    stop_code   TEXT NOT NULL,
    dist_m      REAL NOT NULL,
    snap_err_m  REAL,
    last_synced TEXT NOT NULL,
    PRIMARY KEY (route_code, stop_order)
);
CREATE INDEX IF NOT EXISTS idx_sso_route ON stop_shape_offsets(route_code);

-- ── Scout promotions (#8) ─────────────────────────────────────────────────
-- A demoted origin stop is polled once every SCOUT_EVERY cycles, so its
-- measured yield is ~10× lower than a normally polled stop and it would never
-- clear the promotion threshold on its own. When a scout poll shows a vehicle
-- about to pass (small btime2), that is direct evidence the stop works: record
-- it here and the next stop-selection promotes it back immediately.
CREATE TABLE IF NOT EXISTS stop_promotions (
    route_code  TEXT NOT NULL,
    stop_code   TEXT NOT NULL,
    seen_at     TEXT NOT NULL,
    PRIMARY KEY (route_code, stop_code)
);

-- Capture an ingestion frontier before computing. Writes committed during
-- computation always remain eligible for the following cycle.
CREATE TABLE IF NOT EXISTS report_cursor (
    service_date TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    passage_id INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS report_retry (
    service_date TEXT NOT NULL,
    route_code TEXT NOT NULL,
    PRIMARY KEY (service_date, route_code)
) WITHOUT ROWID;
-- Real changes of a timetable, for the recalculation. The hourly sync used to
-- touch every row, and every route was recalculated once an hour.
CREATE TABLE IF NOT EXISTS schedule_changes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    route_code    TEXT NOT NULL,
    schedule_date TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS schedule_cursor (
    service_date TEXT PRIMARY KEY,
    change_id    INTEGER NOT NULL
) WITHOUT ROWID;
-- Fragments that chain_consistency removed. They count as trips of the bus as
-- long as their route is not rebuilt, and come back if nothing covers them.
CREATE TABLE IF NOT EXISTS dropped_fragments (
    service_date TEXT NOT NULL,
    route_code   TEXT NOT NULL,
    vehicle_no   TEXT NOT NULL,
    first_obs    TEXT NOT NULL,
    last_obs     TEXT NOT NULL,
    points       INTEGER NOT NULL,
    PRIMARY KEY (service_date, route_code, vehicle_no, first_obs)
) WITHOUT ROWID;
