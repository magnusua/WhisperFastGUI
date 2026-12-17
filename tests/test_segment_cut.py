"""Segment ranges and subtitle slicing. A full-file row is not a new cut."""
import unittest

from whisperfast.core.segment_cut import folder_name, select_ranges, slice_cues


class TestSelectRanges(unittest.TestCase):
    def test_full_file_is_unchanged(self):
        status, ranges = select_ranges([("00:00:00,000", "00:01:10,000")], 70)
        self.assertEqual(status, "unchanged")
        self.assertEqual(ranges, [])

    def test_changed_row_and_extra_full_row(self):
        status, ranges = select_ranges(
            [
                ("00:00:00,000", "00:01:10,000"),
                ("00:00:10,000", "00:00:40,000"),
            ],
            70,
        )
        self.assertEqual(status, "")
        self.assertEqual(ranges, [(10.0, 40.0)])

    def test_start_after_end_is_invalid(self):
        status, ranges = select_ranges([("00:00:50,000", "00:00:10,000")], 70)
        self.assertEqual(status, "invalid")
        self.assertEqual(ranges, [])

    def test_outside_file_is_invalid(self):
        status, ranges = select_ranges([("00:00:00,000", "00:02:00,000")], 70)
        self.assertEqual(status, "invalid")
        self.assertEqual(ranges, [])


class TestSliceCues(unittest.TestCase):
    def test_overlap_is_shifted_to_zero(self):
        cues = [
            {"start": 0, "end": 5, "text": "early"},
            {"start": 8, "end": 12, "text": "mid"},
            {"start": 20, "end": 22, "text": "late"},
        ]
        out = slice_cues(cues, 10, 21)
        self.assertEqual([c["text"] for c in out], ["mid", "late"])
        self.assertAlmostEqual(out[0]["start"], 0.0)
        self.assertAlmostEqual(out[0]["end"], 2.0)
        self.assertAlmostEqual(out[1]["start"], 10.0)
        self.assertAlmostEqual(out[1]["end"], 11.0)

    def test_folder_name(self):
        self.assertEqual(folder_name(0, 20), "00-00-00_00-00-20")


if __name__ == "__main__":
    unittest.main()
