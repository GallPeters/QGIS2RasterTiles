"""Scale-range logic of scale_visibility (no QGIS)."""

import math
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.scale_visibility import ALL, _interval, _intersect, drawable_rows, may_draw  # noqa: E402


class ScaleVisibilityTest(unittest.TestCase):
    def test_interval_follows_qgis_convention(self):
        # minimumScale = most zoomed out (big number), maximumScale = most zoomed in; 0 = no limit
        self.assertEqual(_interval(10000, 500), (500, 10000))
        self.assertEqual(_interval(0, 500), (500, math.inf))
        self.assertEqual(_interval(10000, 0), (0, 10000))
        self.assertEqual(_interval(0, 0), ALL)

    def test_intersect(self):
        self.assertEqual(_intersect((500, 10000), (2000, math.inf)), (2000, 10000))
        self.assertIsNone(_intersect((500, 1000), (2000, 5000)))

    def test_may_draw_with_margin(self):
        r = [(0, 10000)]  # visible from 1:10,000 inwards
        self.assertTrue(may_draw(r, 5000))
        self.assertTrue(may_draw(r, 10400))  # within 5 %: counted as visible (safe side)
        self.assertFalse(may_draw(r, 11000))
        self.assertFalse(may_draw([], 100))
        self.assertTrue(may_draw([ALL], 1e12))

    def test_drawable_rows(self):
        scales = {0: 20000.0, 1: 9000.0, 2: 15000.0}
        self.assertEqual(drawable_rows(scales, [(0, 10000)]), {1})
        self.assertEqual(drawable_rows(scales, [(0, 10000), (14000, 16000)]), {1, 2})
        self.assertEqual(drawable_rows(scales, []), set())


if __name__ == "__main__":
    unittest.main()
