"""Card art, fetched from HearthstoneJSON's CDN and cached on disk.

Tiles are the wide strips deck trackers use for list rows (roughly 256x64).
Fetching happens on a worker thread so a cold cache never stalls the overlay --
rows render as plain text until their tile arrives, then upgrade in place.
"""

from __future__ import annotations

import queue
import threading
from pathlib import Path

import requests

from .config import DATA_DIR

TILE_URL = "https://art.hearthstonejson.com/v1/tiles/{card_id}.png"
TILE_DIR = DATA_DIR / "tiles"

_HEADERS = {"User-Agent": "hs-assistant/0.1 (personal deck tracker)"}


class TileCache:
    """Disk-backed cache of card tiles with background download.

    `get()` never blocks: it returns a path if the tile is already local, else
    None after queueing a fetch. Call `drain()` from the UI loop to learn which
    tiles have landed since last time.
    """

    def __init__(self, max_workers: int = 4):
        TILE_DIR.mkdir(parents=True, exist_ok=True)
        self._pending: set[str] = set()
        self._failed: set[str] = set()
        self._lock = threading.Lock()
        self._requests: queue.Queue[str] = queue.Queue()
        self._done: queue.Queue[str] = queue.Queue()
        self._session = requests.Session()
        self._session.headers.update(_HEADERS)

        for _ in range(max_workers):
            threading.Thread(target=self._worker, daemon=True).start()

    def path_for(self, card_id: str) -> Path:
        return TILE_DIR / f"{card_id}.png"

    def get(self, card_id: str) -> Path | None:
        """Local path if cached, else None (and a download is queued)."""
        if not card_id:
            return None
        path = self.path_for(card_id)
        if path.exists():
            return path

        with self._lock:
            if card_id in self._pending or card_id in self._failed:
                return None
            self._pending.add(card_id)
        self._requests.put(card_id)
        return None

    def drain(self) -> list[str]:
        """card_ids whose tiles finished downloading since the last call."""
        landed: list[str] = []
        while True:
            try:
                landed.append(self._done.get_nowait())
            except queue.Empty:
                return landed

    def _worker(self) -> None:
        while True:
            card_id = self._requests.get()
            try:
                response = self._session.get(TILE_URL.format(card_id=card_id), timeout=20)
                if response.status_code == 200 and response.content:
                    # Write via a temp name so a half-written file is never
                    # mistaken for a cached tile by another thread.
                    tmp = self.path_for(card_id).with_suffix(".part")
                    tmp.write_bytes(response.content)
                    tmp.replace(self.path_for(card_id))
                    self._done.put(card_id)
                else:
                    with self._lock:
                        self._failed.add(card_id)
            except Exception:
                with self._lock:
                    self._failed.add(card_id)
            finally:
                with self._lock:
                    self._pending.discard(card_id)
                self._requests.task_done()

    def prefetch(self, card_ids: list[str]) -> None:
        """Warm the cache for a whole decklist up front."""
        for card_id in card_ids:
            self.get(card_id)
