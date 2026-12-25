"""Screen capture of the Hearthstone window.

This is a recording artifact and an optional vision fallback -- the game state
comes from the logs, not from here. Frames are written as PNGs into a
per-session folder with a ring buffer so a long session can't fill the disk.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import logging
import queue
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import mss
import mss.tools

from .config import CAPTURE_DIR

log = logging.getLogger(__name__)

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


@dataclass
class _Job:
    region: dict
    path: Path
    ring: str
    """Session key for the ring buffer, or "" for calibration frames."""
    done: threading.Event


class ScreenCapture:
    """Queues frames for one background thread.

    PNG-encoding an ultrawide frame takes long enough to stall the overlay, so
    the calling thread only looks up the window and hands over the job. The
    worker owns its own mss instance (mss handles are per thread). If it is
    busy the periodic frame is simply dropped.
    """

    def __init__(self, interval: float = 5.0, keep_frames: int = 400):
        self.interval = interval
        self.keep_frames = keep_frames
        self.session_dir: Path | None = None
        self.latest_frame: Path | None = None
        self.frame_count = 0
        self.dropped = 0
        self._last_capture = 0.0
        self._jobs: queue.Queue[_Job | None] = queue.Queue(maxsize=2)
        self._busy = threading.Event()
        self._thread: threading.Thread | None = None
        self._waiting: dict[Path, threading.Event] = {}

    def start_session(self, label: str = "") -> Path:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        name = f"{stamp}_{label}" if label else stamp
        self.session_dir = CAPTURE_DIR / name
        self.frame_count = 0
        return self.session_dir

    def close(self) -> None:
        if self._thread is None:
            return
        try:
            self._jobs.put(None, timeout=1.0)
        except queue.Full:
            pass
        self._thread.join(timeout=2.0)
        self._thread = None

    def _submit(
        self, region: dict, path: Path, ring: str, done: threading.Event | None = None
    ) -> Path | None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._worker, name="capture", daemon=True)
            self._thread.start()
        job = _Job(region, path, ring, done or threading.Event())
        try:
            self._jobs.put_nowait(job)
        except queue.Full:
            self.dropped += 1
            return None
        return path

    def capture_now(self, tag: str = "frame") -> Path | None:
        """Queue a frame immediately. Use wait() before reading the file."""
        return self._frame(tag, waitable=True)

    def _frame(self, tag: str, waitable: bool) -> Path | None:
        region = find_hearthstone_window()
        if region is None:
            return None
        if self.session_dir is None:
            self.start_session()
        self.frame_count += 1
        path = self.session_dir / f"{self.frame_count:05d}_{tag}.png"
        self._last_capture = time.monotonic()
        done = threading.Event()
        if waitable:
            self._waiting[path] = done
        if self._submit(region, path, str(self.session_dir), done) is None:
            self._waiting.pop(path, None)
            return None
        return path

    def wait(self, path: Path, timeout: float = 3.0) -> bool:
        """Block until a frame from capture_now() is on disk (worker threads only)."""
        done = self._waiting.pop(path, None)
        if done is not None:
            done.wait(timeout)
        return path.exists()

    def capture_calibration(self, tag: str) -> Path | None:
        """Full-window frame into captures/calibration/, outside the ring buffer.

        The window can extend past the screen edge, and mss returns black for
        anything off-screen, so clip the region to the desktop first.
        """
        region = find_hearthstone_window()
        if region is None or _user32 is None:
            return None

        screen_w = _user32.GetSystemMetrics(0)
        screen_h = _user32.GetSystemMetrics(1)
        region = dict(region)
        region["width"] = min(region["width"], screen_w - region["left"])
        region["height"] = min(region["height"], screen_h - region["top"])
        if region["width"] <= 0 or region["height"] <= 0:
            return None

        return self._submit(region, CAPTURE_DIR / "calibration" / f"{tag}.png", "")

    def tick(self) -> Path | None:
        """Queue a frame if the interval has elapsed. Safe to call every loop."""
        if (time.monotonic() - self._last_capture) < self.interval:
            return None
        if self._busy.is_set() or not self._jobs.empty():
            self.dropped += 1
            self._last_capture = time.monotonic()
            return None
        return self._frame("frame", waitable=False)

    # -- worker thread -----------------------------------------------------

    def _worker(self) -> None:
        sct = None
        ring = ""
        frames: list[Path] = []
        while True:
            job = self._jobs.get()
            if job is None:
                break
            self._busy.set()
            try:
                if sct is None:
                    sct = mss.MSS()
                job.path.parent.mkdir(parents=True, exist_ok=True)
                shot = sct.grab(job.region)
                mss.tools.to_png(shot.rgb, shot.size, output=str(job.path))
                if job.ring:
                    self.latest_frame = job.path
                    if job.ring != ring:
                        ring, frames = job.ring, []
                    frames.append(job.path)
                    self._prune(frames)
            except Exception:
                # A capture failure must never take the assistant down -- the
                # log feed is what actually matters. Reopen mss next time.
                log.warning("screen capture failed", exc_info=True)
                if sct is not None:
                    sct.close()
                    sct = None
            finally:
                job.done.set()
                self._busy.clear()
        if sct is not None:
            sct.close()

    def _prune(self, frames: list[Path]) -> None:
        while len(frames) > self.keep_frames:
            stale = frames.pop(0)
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass
