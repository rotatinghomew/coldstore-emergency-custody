import unittest

from custody.records import TempSegment
from custody.temperature import SegmentBook, assess, coverage_gaps

T = "2026-11-27T%s:00+08:00"


def seg(trip="H1", instrument="TT1", seq=1, start="07:00", end="07:30",
        min_c=2, max_c=3, reported_at=None):
    raw = {
        "trip": trip,
        "instrument": instrument,
        "seq": seq,
        "start": T % start,
        "end": T % end,
        "min_c": min_c,
        "max_c": max_c,
    }
    if reported_at is not None:
        raw["reported_at"] = T % reported_at
    return TempSegment.from_dict(raw)


class SegmentBookTest(unittest.TestCase):
    def test_revision_replaces_and_keeps_original(self):
        book = SegmentBook()
        original = seg(seq=1, max_c=3)
        book.add(original)
        revised = seg(seq=1, max_c=6)
        replaced = book.add(revised)
        self.assertIs(replaced, original)
        valid = book.valid("H1")
        self.assertEqual([s.max_c for s in valid], [6.0])
        history = book.history("H1")
        self.assertEqual(len(history), 2)
        self.assertEqual(book.superseded("H1"), [original])

    def test_revision_only_matches_same_instrument_and_seq(self):
        book = SegmentBook()
        book.add(seg(instrument="TT1", seq=1))
        book.add(seg(instrument="TT2", seq=1, start="07:10", end="07:20"))
        self.assertEqual(len(book.valid("H1")), 2)

    def test_reported_at_filters_future_evidence(self):
        book = SegmentBook()
        book.add(seg(seq=1, end="07:30"))  # 无 reported_at,按片段结束即知
        book.add(seg(seq=2, start="07:30", end="08:00", reported_at="09:00"))
        from custody.records import parse_instant

        early = parse_instant(T % "08:00")
        late = parse_instant(T % "09:05")
        self.assertEqual([s.seq for s in book.valid("H1", at=early)], [1])
        self.assertEqual([s.seq for s in book.valid("H1", at=late)], [1, 2])


class CoverageTest(unittest.TestCase):
    def test_gaps_between_segments(self):
        segments = [
            seg(seq=1, start="07:00", end="07:10"),
            seg(seq=2, start="07:20", end="07:40"),
        ]
        from custody.records import parse_instant

        gaps = coverage_gaps(segments, parse_instant(T % "07:00"), parse_instant(T % "08:00"))
        self.assertEqual(
            [(g[0].isoformat(), g[1].isoformat()) for g in gaps],
            [(T % "07:10", T % "07:20"), (T % "07:40", T % "08:00")],
        )

    def test_half_open_intervals_chain_without_gap(self):
        segments = [
            seg(seq=1, start="07:00", end="07:20"),
            seg(seq=2, start="07:20", end="07:40"),
        ]
        from custody.records import parse_instant

        gaps = coverage_gaps(segments, parse_instant(T % "07:00"), parse_instant(T % "07:40"))
        self.assertEqual(gaps, [])


class AssessTest(unittest.TestCase):
    def test_missing_and_over_limit(self):
        from custody.records import parse_instant

        segments = [seg(seq=1, start="07:00", end="07:30", min_c=2, max_c=4.6)]
        verdict = assess(1, 4, segments, parse_instant(T % "07:00"), parse_instant(T % "08:00"))
        self.assertEqual(verdict.status, "missing+over_limit")
        self.assertFalse(verdict.ok)
        self.assertEqual(len(verdict.gaps), 1)
        self.assertEqual(verdict.exceedances[0]["max_c"], 4.6)

    def test_ok_when_covered_and_within_limits(self):
        from custody.records import parse_instant

        segments = [
            seg(seq=1, start="07:00", end="07:20", min_c=2, max_c=3),
            seg(seq=2, start="07:20", end="07:40", min_c=3, max_c=4.6),
        ]
        wide = assess(1, 5, segments, parse_instant(T % "07:00"), parse_instant(T % "07:40"))
        self.assertTrue(wide.ok)
        narrow = assess(1, 4, segments, parse_instant(T % "07:00"), parse_instant(T % "07:40"))
        self.assertEqual(narrow.status, "over_limit")


if __name__ == "__main__":
    unittest.main()
