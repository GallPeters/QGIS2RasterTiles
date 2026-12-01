"""The run log: short messages in the Processing log panel, the same lines in log.txt next to the tiles."""

from __future__ import annotations

import time
from typing import Optional


def fmt_duration(seconds: float) -> str:
    """75 -> '1 min 15 s', 3725 -> '1 h 02 min', 8 -> '8 s'."""
    s = int(round(seconds))
    if s < 60:
        return f"{s} s"
    if s < 3600:
        return f"{s // 60} min {s % 60:02d} s"
    return f"{s // 3600} h {s % 3600 // 60:02d} min"


class RunLog:
    """Every line goes to the Processing feedback and is appended to ``path`` at once
    (so the file is complete up to the last step even if QGIS is closed during a run)."""

    def __init__(self, feedback, path: Optional[str] = None) -> None:
        self.feedback = feedback
        self.path = path
        self.started = time.monotonic()
        self._step_started = self.started

    def line(self, text: str = "", panel: bool = True) -> None:
        if panel and text:
            self.feedback.pushInfo(text)
        if self.path:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(text + "\n")

    def file_only(self, text: str = "") -> None:
        self.line(text, panel=False)

    def start(self, text: str) -> None:
        self._step_started = time.monotonic()
        self.line(text)

    def done(self, text: str) -> None:
        self.line(f"{text} ({fmt_duration(time.monotonic() - self._step_started)})")

    def elapsed(self) -> str:
        return fmt_duration(time.monotonic() - self.started)
