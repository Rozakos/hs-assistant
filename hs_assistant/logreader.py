"""Tail Hearthstone's log files, following across session-folder rotations.

Hearthstone creates a new Logs/Hearthstone_<timestamp>/ folder each launch and
truncates files within a session, so a naive tail loses the stream whenever the
game restarts. This module watches for the newest session folder and re-opens.
"""

from __future__ import annotations

import codecs
import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path


def newest_session_dir(logs_dir: Path) -> Path | None:
    """The Logs/Hearthstone_* folder for the most recent game launch."""
    newest: Path | None = None
    newest_mtime = 0.0
    try:
        with os.scandir(logs_dir) as entries:
            for entry in entries:
                if not entry.name.startswith("Hearthstone_") or not entry.is_dir():
                    continue
                mtime = entry.stat().st_mtime
                if newest is None or mtime > newest_mtime:
                    newest, newest_mtime = Path(entry.path), mtime
    except OSError:
        return None
    return newest


class LogTailer:
    """Yields lines from a named log file in the newest session folder.

    Bytes are read incrementally, so a multi-byte character cut in half by a
    write that is still in progress is completed on the next read.

    Set `from_start=True` to replay the file from the beginning -- useful for
    Decks.log, where the deckstring was written before we started watching.
    A session folder found by the watcher is always read from the start.
    """

    ROTATION_INTERVAL = 1.0
    """Seconds between looks for a newer session folder."""

    def __init__(
        self,
        logs_dir: Path,
        filename: str,
        from_start: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.logs_dir = logs_dir
        self.filename = filename
        self.from_start = from_start
        self.clock = clock
        self.session_dir: Path | None = None
        self.backlog = 0
        """Bytes still unread after the last read_available()."""
        self.generation = 0
        """Goes up each time the stream restarts (new file or truncation)."""
        self._handle = None
        self._buffer = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._next_check = 0.0

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def _restart_stream(self) -> None:
        self._buffer = ""
        self._decoder.reset()
        self.generation += 1

    def _open(self, session_dir: Path, from_start: bool) -> bool:
        try:
            handle = (session_dir / self.filename).open("rb")
        except OSError:
            return False
        self.close()
        self._handle = handle
        if not from_start:
            handle.seek(0, os.SEEK_END)  # skip history, start from live tail
        self.session_dir = session_dir
        self._restart_stream()
        return True

    def _check_rotation(self) -> None:
        """Re-open if the game restarted. Listing Logs/ is not free, so this
        runs about once a second rather than on every read."""
        now = self.clock()
        if now < self._next_check:
            return
        self._next_check = now + self.ROTATION_INTERVAL
        newest = newest_session_dir(self.logs_dir)
        if newest is not None and newest != self.session_dir:
            # A new launch: always read the new file from the top, since
            # anything already in it belongs to the session we just joined.
            self._open(newest, from_start=True)

    def read_available(self, max_bytes: int | None = None) -> list[str]:
        """Return the complete lines ready right now. Never blocks.

        With `max_bytes` only that much is consumed; `backlog` says how much is
        left, so a large catch-up can be processed in slices.
        """
        self._check_rotation()
        self.backlog = 0
        if self._handle is None:
            return []

        size = os.fstat(self._handle.fileno()).st_size
        position = self._handle.tell()
        if size < position:  # truncated within the session
            self._handle.seek(0)
            self._restart_stream()
            position = 0
        if size == position:
            return []

        wanted = size - position
        if max_bytes is not None:
            wanted = min(wanted, max_bytes)
        chunk = self._handle.read(wanted)
        self.backlog = max(0, size - position - len(chunk))

        self._buffer += self._decoder.decode(chunk)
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
