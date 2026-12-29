"""Travel-time samples shared by the learner and reconstruction."""
import json
import statistics

SAMPLE_DAYS = 30   # πόσες ημέρες κρατάμε δείγματα (ίδιο παράθυρο με το retention)


def _load_buckets(raw) -> dict[str, list[float]]:
    """
    Samples are stored per SERVICE DAY: {"2026-07-25": [39.0, 40.0], ...}.

    Why: compute runs ~96×/day, and the old code APPENDED today's samples on
    every run. The 200-slot window filled with duplicates of the current day,
    so the "learned" median was effectively one day old and drifted with every
    cycle (measured: 40 → 39.5 → 39.2 → 39.1 …). Keying by day makes each run
    REPLACE that day's bucket, so the median is genuinely multi-day and stable.

    Accepts the legacy flat-list format transparently.
    """
    if not raw:
        return {}
    try:
        v = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if isinstance(v, list):
        return {"legacy": [float(x) for x in v if isinstance(x, (int, float))]}
    if isinstance(v, dict):
        out = {}
        for k, vals in v.items():
            if isinstance(vals, list):
                out[k] = [float(x) for x in vals if isinstance(x, (int, float))]
        return out
    return {}


def prior_median(raw, service_date, fallback=None, *, first_day=False):
    """Treat the current day as provisional, even on the hundredth refresh.

    Reserve one slot of the rolling history for today's sample bucket. Thus
    appending it cannot evict a day used for the previous estimate.
    """
    buckets = _load_buckets(raw)
    if not buckets:
        return fallback
    days = sorted(d for d in buckets if d != "legacy" and d < service_date)
    values = [v for day in days[-(SAMPLE_DAYS - 1):] for v in buckets[day] if v > 0]
    if not values:
        values = [v for v in buckets.get("legacy", []) if v > 0]
    if not values and first_day:
        # Trip durations only: without any, long trips are cut in two. Anything
        # else learned today would move the results a little with every update.
        values = [v for v in buckets.get(service_date, []) if v > 0]
    return statistics.median(values) if values else None
