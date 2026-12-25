"""Screen capture of the Hearthstone window.

This is a recording artifact and an optional vision fallback -- the game state
comes from the logs, not from here. Frames are written as PNGs into a
per-session folder with a ring buffer so a long session can't fill the disk.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import time
from datetime import datetime
from pathlib import Path

import mss
import mss.tools

from .config import CAPTURE_DIR

_user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None
"""None off Windows, so the module still imports for tests."""


class _Rect(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def find_hearthstone_window() -> dict | None:
    """Bounding box of the Hearthstone window, or None if it isn't running."""
    if _user32 is None:
        return None
    handle = _user32.FindWindowW(None, "Hearthstone")
    if not handle or not _user32.IsWindowVisible(handle):
        return None

    rect = _Rect()
    if not _user32.GetClientRect(handle, ctypes.byref(rect)):
        return None

    # GetClientRect is window-relative; map its origin to screen coordinates so
    # we capture the play area without the title bar or borders.
    origin = ctypes.wintypes.POINT(0, 0)
    _user32.ClientToScreen(handle, ctypes.byref(origin))

    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 0 or height <= 0:
        return None
    return {"left": origin.x, "top": origin.y, "width": width, "height": height}


class ScreenCapture:
    def __init__(self, interval: float = 5.0, keep_frames: int = 400):
        self.interval = interval
        self.keep_frames = keep_frames
        self.session_dir: Path | None = None
        self.latest_frame: Path | None = None
        self.frame_count = 0
        self._frames: list[Path] = []
        self._last_capture = 0.0
        self._sct: mss.base.MSSBase | None = None

    def start_session(self, label: str = "") -> Path:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        name = f"{stamp}_{label}" if label else stamp
        self.session_dir = CAPTURE_DIR / name
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self._frames = []
        self.frame_count = 0
        return self.session_dir

    def close(self) -> None:
        if self._sct is not None:
            self._sct.close()
            self._sct = None

    def _grab(self, region: dict, path: Path) -> bool:
        try:
            if self._sct is None:
                self._sct = mss.MSS()
            shot = self._sct.grab(region)
            mss.tools.to_png(shot.rgb, shot.size, output=str(path))
            return True
        except Exception:
            # A capture failure must never take the assistant down -- the log
            # feed is what actually matters.
            self.close()
            return False

    def capture_now(self, tag: str = "frame") -> Path | None:
        """Grab a frame immediately, ignoring the interval."""
        region = find_hearthstone_window()
        if region is None:
            return None
        if self.session_dir is None:
            self.start_session()

        self.frame_count += 1
        path = self.session_dir / f"{self.frame_count:05d}_{tag}.png"
        if not self._grab(region, path):
            return None

        self._last_capture = time.monotonic()
        self.latest_frame = path
        self._frames.append(path)
        self._prune()
        return path

    def capture_calibration(self, tag: str) -> Path | None:
        """Full-window frame into captures/calibration/, outside the ring buffer.

        The window can extend past the screen edge, and mss returns black for
        anything off-screen, so clip the region to the desktop first.
        """
        region = find_hearthstone_window()
        if region is None:
            return None

        screen_w = _user32.GetSystemMetrics(0)
        screen_h = _user32.GetSystemMetrics(1)
        region = dict(region)
        region["width"] = min(region["width"], screen_w - region["left"])
        region["height"] = min(region["height"], screen_h - region["top"])
        if region["width"] <= 0 or region["height"] <= 0:
            return None

        folder = CAPTURE_DIR / "calibration"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{tag}.png"
        return path if self._grab(region, path) else None

    def tick(self) -> Path | None:
        """Capture if the interval has elapsed. Safe to call every loop."""
        if (time.monotonic() - self._last_capture) < self.interval:
            return None
        return self.capture_now()

    def _prune(self) -> None:
        while len(self._frames) > self.keep_frames:
            stale = self._frames.pop(0)
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass
