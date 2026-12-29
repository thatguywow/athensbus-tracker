"""Cross-check banded timetable matching against the full cost matrix."""
from datetime import date
import random
import unittest

from rotation_slots import (MAX_LATE_MINS, _iso_to_mins_since_midnight,
                            _time_to_mins, align_trips_to_slots, match_cost)


def full_grid(actual,schedule,forbidden=None):
    n,m = len(actual),len(schedule)
    penalty = MAX_LATE_MINS+1
    grid = [[0.]*(m+1) for _ in range(n+1)]
    trace = [[None]*(m+1) for _ in range(n+1)]
    for i,departure in enumerate(actual,1):
        grid[i][0] = i*penalty
        for j,clock in enumerate(schedule,1):
            cost = float("inf") if forbidden==(i-1,j-1) else match_cost(departure,clock)
            grid[i][j],trace[i][j] = min((grid[i][j-1],0),
                (grid[i-1][j-1]+cost,1),
                (grid[i-1][j]+penalty,2))
    answer = [None]*n
    i,j = n,m
    while i and j:
        step = trace[i][j]
        if step==1:
            answer[i-1] = j-1
        if step!=0:
            i-=1
        if step!=2:
            j-=1
    return answer


class ClockTests(unittest.TestCase):
    def test_owner_preserves_early_and_late_schedule_matches(self):
        day = date(2026,12,18)
        t = [_iso_to_mins_since_midnight(stamp,day) for stamp in
             ["2026-12-18T01:57:00+00:00","2026-12-19T02:02:00+00:00"]]
        self.assertEqual(t,[237.,1682.])
        self.assertEqual(align_trips_to_slots(t,[_time_to_mins("04:00:00"),
                                                   _time_to_mins("03:55:00")]),[0,1])

    def test_dst_owner(self):
        for stamp in ["2026-10-25T00:30:00Z","2026-10-25T01:30:00Z"]:
            self.assertEqual(_iso_to_mins_since_midnight(stamp,date(2026,10,24)),1650.)
        self.assertEqual(_iso_to_mins_since_midnight("2026-03-29T01:00:00Z",date(2026,3,28)),1680.)

    def test_disjoint_bands_ties_and_repeated_hour(self):
        for a,b in [([],[]),([300],[]),([],[300]),([111,111,200],[111,111]),
                    ([120,120],[120]),([200,400,700],[1,300,699,745]),
                    ([1600,1650,1620,1630],[1590,1620,1630,1655]),
                    ([100,110,200],[200,100,110]),([91,140,200],[100,100,209])]:
            self.assertEqual(align_trips_to_slots(a,b),full_grid(a,b))

    def test_random_service_tables(self):
        rng = random.Random(19930824)
        for _ in range(2500):
            span = rng.choice([8,80,900,1440])
            scale = rng.choice([1,60])
            def series():
                return sorted(rng.randrange(span*scale)/scale for _ in range(rng.randrange(25)))
            a,b = series(),series()
            self.assertEqual(align_trips_to_slots(a,b),full_grid(a,b),(a,b))


if __name__=="__main__":
    unittest.main()
