"""Cross-source deduplication around consecutive short laps."""
from datetime import datetime, timedelta, timezone
from itertools import combinations
import random
import unittest

from event_alignment import align
from trip_reconstruction_passages import _dedup_prefer_gps


def event(seconds, method="disappearance", code="X", order=1, vehicle="12345"):
    t = datetime(2026,12,12,5,tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return dict(stop_code=code, stop_order=order, vehicle_no=vehicle, passed_at=t.isoformat(),
                method=method)


class PairTests(unittest.TestCase):
    def test_one_gps_crossing_cannot_erase_two_laps(self):
        rows = [event(0),event(540),event(565,"gps")]
        original = [row.copy() for row in rows]
        self.assertEqual(_dedup_prefer_gps(rows), [rows[0],rows[2]])
        self.assertEqual(rows, original)

    def test_loop_aliases_and_other_stops_remain_distinct(self):
        rows = [event(0,"gps"),event(5,code="Y"),event(100,order=38),
                event(180,vehicle="11111"),event(901)]
        self.assertEqual(_dedup_prefer_gps(rows), sorted(rows,key=lambda r:(r["vehicle_no"],r["passed_at"])))

    def test_single_candidate_does_not_consume_the_only_later_option(self):
        self.assertEqual(align([0,8],[6,14],7),[(0,0),(1,1)])

    def test_optimal_score_against_exhaustive_enumeration(self):
        rng = random.Random(5)
        for _ in range(160):
            a,b = [sorted(rng.choices(range(15),k=rng.randrange(6))) for _ in range(2)]
            pairs = align(a,b,4)
            self.assertTrue(all(i<k and j<l for (i,j),(k,l) in zip(pairs,pairs[1:])))
            scores = [(n,-sum(abs(x-y) for x,y in zip(xs,ys)))
                      for n in range(1+min(len(a),len(b)))
                      for xs in combinations(a,n) for ys in combinations(b,n)
                      if all(abs(x-y)<=4 for x,y in zip(xs,ys))]
            self.assertEqual((len(pairs),-sum(abs(a[i]-b[j]) for i,j in pairs)),max(scores))


if __name__=="__main__":
    unittest.main()
