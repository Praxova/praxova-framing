"""Tests for cut_optimizer. Run: python tests/test_cut_optimizer.py"""

import pathlib
import sys
import unittest
from collections import Counter

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import cut_optimizer  # noqa: E402

FT = [ft * 12 for ft in (8, 10, 12, 14, 16)]


class PackTests(unittest.TestCase):
    def check(self, cuts, stocks=FT):
        boards = cut_optimizer.pack(cuts, stocks)
        self.assertEqual(Counter(c for _, b in boards for c in b), Counter(cuts))
        for stock, row in boards:
            self.assertIn(stock, stocks)
            self.assertLessEqual(
                sum(row) + cut_optimizer.KERF_IN * (len(row) - 1), stock + 0.01)
        return boards

    def feet(self, boards):
        return sum(s for s, _ in boards) / 12

    def test_known_optimum(self):
        # Exact integer-program minimums for the solar shed's lumber.
        rims = [72.667] * 12 + [109] * 4 + [114] * 12
        self.assertEqual(self.feet(self.check(rims)), 232)
        studs = ([41] * 2 + [28.197, 44.197] + [63.25] * 9 + [83.5] * 2
                 + [85.197] * 2 + [101.197] * 2 + [115.697, 117.197]
                 + [136.011] * 2 + [133.197] + [141.25] * 9
                 + [158.644] * 18 + [144.031])
        self.assertEqual(self.feet(self.check(studs)), 536)

    def test_kerf_counts(self):
        self.assertEqual(len(self.check([48, 48], [96])), 2)
        self.assertEqual(len(self.check([47.9, 47.9], [96])), 1)

    def test_full_length_empty_and_too_long(self):
        self.assertEqual(self.check([96.0]), [(96.0, (96.0,))])
        self.assertEqual(cut_optimizer.pack([], FT), [])
        with self.assertRaises(ValueError):
            cut_optimizer.pack([200], FT)

    def test_large_varied_list(self):
        cuts = [10 + (i * 7919) % 18000 / 100 for i in range(1500)]
        boards = self.check(cuts)
        self.assertLess(1 - sum(cuts) / 12 / self.feet(boards), 0.05)

    def test_repeatable(self):
        cuts = [30 + (i * 37) % 120 for i in range(60)]
        self.assertEqual(self.check(cuts), self.check(cuts))


if __name__ == "__main__":
    unittest.main()
