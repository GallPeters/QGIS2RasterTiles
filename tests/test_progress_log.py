"""Run log: durations and the log file (no QGIS)."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.run_log import RunLog, fmt_duration  # noqa: E402


class Feedback:
    def __init__(self):
        self.lines = []

    def pushInfo(self, text):  # noqa: N802
        self.lines.append(text)


class RunLogTest(unittest.TestCase):
    def test_fmt_duration(self):
        self.assertEqual(fmt_duration(8.4), "8 s")
        self.assertEqual(fmt_duration(75), "1 min 15 s")
        self.assertEqual(fmt_duration(3725), "1 h 02 min")
        self.assertEqual(fmt_duration(3 * 3600 + 48 * 60), "3 h 48 min")

    def test_panel_and_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "log.txt")
            fb = Feedback()
            log = RunLog(fb, path)
            log.file_only("header")
            log.start("[2/4] Starting Package Layers...")
            log.done("[2/4] Packaged 3 layer(s)")
            with open(path, encoding="utf-8") as fh:
                text = fh.read().splitlines()
            self.assertEqual(fb.lines, ["[2/4] Starting Package Layers...", "[2/4] Packaged 3 layer(s) (0 s)"])
            self.assertEqual(text, ["header"] + fb.lines)  # the file has the header too, the panel not


if __name__ == "__main__":
    unittest.main()
