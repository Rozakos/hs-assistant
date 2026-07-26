"""Tail Hearthstone's log files, following across session-folder rotations.

Hearthstone creates a new Logs/Hearthstone_<timestamp>/ folder each launch and
truncates files within a session, so a naive tail loses the stream whenever the
game restarts. This module watches for the newest session folder and re-opens.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path


def newest_session_dir(logs_dir: Path) -> Path | None:
    """The Logs/Hearthstone_* folder for the most recent game launch."""
    if not logs_dir.is_dir():
        return None
    candidates = [p for p in logs_dir.iterdir() if p.is_dir() and p.name.startswith("Hearthstone_")]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


class LogTailer:
    """Yields lines from a named log file in the newest session folder.

    Set `from_start=True` to replay the file from the beginning -- useful for
    Decks.log, where the deckstring was written before we started watching.
    """

    def __init__(self, logs_dir: Path, filename: str, from_start: bool = False):
        self.logs_dir = logs_dir
        self.filename = filename
        self.from_start = from_start
        self._session_dir: Path | None = None
        self._handle = None
        self._buffer = ""

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def _open(self, session_dir: Path) -> bool:
        path = session_dir / self.filename
        if not path.exists():
            return False
        self.close()
        self._handle = path.open("r", encoding="utf-8", errors="replace")
        if not self.from_start:
            self._handle.seek(0, 2)  # skip history, start from live tail
        self._session_dir = session_dir
        self._buffer = ""
        return True

    def _check_rotation(self) -> None:
        """Re-open if the game restarted, or if the file was truncated."""
        newest = newest_session_dir(self.logs_dir)
        if newest is None:
            return
        if newest != self._session_dir:
            # A new launch: always read the new file from the top, since
            # anything already in it belongs to the session we just joined.
            was_from_start, self.from_start = self.from_start, True
            opened = self._open(newest)
            self.from_start = was_from_start
            if opened:
                return

        if self._handle is not None and self._session_dir is not None:
            path = self._session_dir / self.filename
            try:
                if path.stat().st_size < self._handle.tell():
                    self._handle.seek(0)
                    self._buffer = ""
            except OSError:
                pass

    def read_available(self) -> list[str]:
        """Return whatever complete lines are ready right now. Never blocks."""
        self._check_rotation()
        if self._handle is None:
            return []

        chunk = self._handle.read()
        if not chunk:
            return []

        self._buffer += chunk
        *lines, self._buffer = self._buffer.split("\n")
        return [line.rstrip("\r") for line in lines]

    def follow(self, poll_interval: float = 0.25) -> Iterator[str]:
        """Blocking generator over new lines. Use read_available() in a GUI."""
        while True:
            lines = self.read_available()
            if not lines:
                time.sleep(poll_interval)
                continue
            yield from lines
