"""Card art, fetched from HearthstoneJSON's CDN and cached on disk.

Tiles are the wide strips deck trackers use for list rows (roughly 256x64).
Downloading, decoding and compositing all happen on worker threads, so neither a
cold cache nor a resize ever stalls the overlay -- rows draw as plain panels
until their picture arrives, then upgrade in place.
"""

from __future__ import annotations

import itertools
import queue
import threading
import time
from functools import lru_cache
from pathlib import Path

import requests
from PIL import Image

from .config import DATA_DIR

TILE_URL = "https://art.hearthstonejson.com/v1/tiles/{card_id}.png"
TILE_DIR = DATA_DIR / "tiles"

_HEADERS = {"User-Agent": "hs-assistant/0.1 (personal deck tracker)"}

RETRY_DELAYS = (1.0, 4.0, 15.0)
"""Waits between attempts after a network hiccup."""
COOLDOWN = 300.0
"""After the last retry fails, leave the card alone this long."""
MISSING_COOLDOWN = 6 * 3600.0
"""The CDN said there is no such tile; asking again soon is pointless."""

# style -> (tile darkening colour, alpha under the text, alpha removed by the
# right edge). The name sits on the left, so the left stays near-solid.
STYLES: dict[str, tuple[tuple[int, int, int], int, int]] = {
    "normal": ((14, 18, 27), 240, 215),
    "played": ((14, 18, 27), 250, 90),
    "threat": ((52, 14, 22), 240, 200),
    "plan": ((22, 28, 40), 248, 80),
    "danger": ((122, 18, 30), 250, 150),
    "hand": ((14, 18, 27), 40, 0),
}

ImageKey = tuple[str, int, int, str]
"""(card_id, width, height, style)"""

_COMPOSE, _WANTED, _PREFETCH = 0, 1, 2


@lru_cache(maxsize=32)
def _gradient(width: int, style: str) -> Image.Image:
    """One-pixel-high alpha ramp, built once per width and style."""
    _, floor, span = STYLES[style]
    ramp = bytes(
        max(0, int(floor - span * (x / max(width - 1, 1)) ** 0.8)) for x in range(width)
    )
    return Image.frombytes("L", (width, 1), ramp)


def compose(path: Path, width: int, height: int, style: str = "normal") -> Image.Image:
    """Tile scaled to fill width x height without stretching, then darkened."""
    with Image.open(path) as opened:
        source = opened.convert("RGB")
    scale = max(width / source.width, height / source.height)
    size = (max(width, round(source.width * scale)), max(height, round(source.height * scale)))
    image = source.resize(size, Image.LANCZOS)
    left = size[0] - width
    top = round((size[1] - height) * 0.42)  # card art sits slightly above centre
    image = image.crop((left, top, left + width, top + height))
    dark = Image.new("RGB", image.size, STYLES[style][0])
    mask = _gradient(width, style).resize((width, height), Image.NEAREST)
    return Image.composite(dark, image, mask)


class TileCache:
    """Disk-backed cache of card tiles with background download and compositing.

    `get()` never blocks: it returns a path if the tile is already local, else
    None after queueing a fetch. `request_image()` queues a ready-to-draw
    picture; collect those with `drain_images()` while `busy()` is true.
    """

    def __init__(self, max_workers: int = 4):
        TILE_DIR.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._jobs: queue.PriorityQueue = queue.PriorityQueue()
        self._order = itertools.count()
        self._pending: dict[str, int] = {}  # card_id -> best priority queued
        self._active: set[str] = set()  # downloads a worker is on right now
        self._attempts: dict[str, int] = {}
        self._blocked: dict[str, float] = {}  # card_id -> monotonic retry time
        self._wanted: dict[str, set[ImageKey]] = {}  # waiting for a download
        self._outstanding: set[ImageKey] = set()
        self._images: queue.Queue = queue.Queue()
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
            self._queue_download(card_id, _PREFETCH)
        return None

    def prefetch(self, card_ids: list[str]) -> None:
        """Warm the cache for a whole decklist up front."""
        for card_id in card_ids:
            self.get(card_id)

    def request_image(self, key: ImageKey) -> bool:
        """Queue a composed picture. False if this card has no art for now."""
        card_id = key[0]
        if not card_id:
            return False
        cached = self.path_for(card_id).exists()
        with self._lock:
            if key in self._outstanding:
                return True
            if cached:
                self._outstanding.add(key)
                self._put(_COMPOSE, key)
                return True
            if not self._queue_download(card_id, _WANTED):
                return False
            self._outstanding.add(key)
            self._wanted.setdefault(card_id, set()).add(key)
            return True

    def drain_images(self) -> list[tuple[ImageKey, Image.Image | None]]:
        """Pictures finished since the last call; None means it could not be made."""
        out = []
        while True:
            try:
                out.append(self._images.get_nowait())
            except queue.Empty:
                break
        if out:
            with self._lock:
                self._outstanding.difference_update(key for key, _ in out)
        return out

    def busy(self) -> bool:
        """True while a requested picture has not been collected yet."""
        with self._lock:
            return bool(self._outstanding)

    def drain(self) -> list[str]:
        """card_ids whose tiles finished downloading since the last call."""
        landed: list[str] = []
        while True:
            try:
                landed.append(self._done.get_nowait())
            except queue.Empty:
                return landed

    # -- internals ---------------------------------------------------------

    def _put(self, priority: int, job) -> None:
        self._jobs.put((priority, next(self._order), job))

    def _queue_download(self, card_id: str, priority: int) -> bool:
        """Call with the lock held. False if the card is cooling down."""
        if time.monotonic() < self._blocked.get(card_id, 0.0):
            return False
        queued = self._pending.get(card_id)
        # A prefetched card that is now on screen jumps the queue.
        if queued is None or priority < queued:
            self._pending[card_id] = priority
            self._put(priority, card_id)
        return True

    def _worker(self) -> None:
        while True:
            _, _, job = self._jobs.get()
            try:
                if isinstance(job, str):
                    self._download(job)
                else:
                    self._compose(job)
            except Exception:  # a worker must never die
                if not isinstance(job, str):
                    self._images.put((job, None))

    def _compose(self, key: ImageKey) -> None:
        card_id, width, height, style = key
        path = self.path_for(card_id)
        try:
            image = compose(path, width, height, style)
        except (OSError, ValueError, SyntaxError):
            path.unlink(missing_ok=True)  # corrupt cache file: fetch it afresh next time
            image = None
        self._images.put((key, image))

    def _download(self, card_id: str) -> None:
        with self._lock:
            if card_id not in self._pending or card_id in self._active:
                return  # duplicate job from a priority bump
            self._active.add(card_id)
        path = self.path_for(card_id)
        status = 200
        if not path.exists():
            try:
                response = self._session.get(TILE_URL.format(card_id=card_id), timeout=20)
                status = response.status_code
                if status == 200 and response.content:
                    # Write via a temp name so a half-written file is never
                    # mistaken for a cached tile by another thread.
                    tmp = path.with_suffix(f".{threading.get_ident()}.part")
                    tmp.write_bytes(response.content)
                    tmp.replace(path)
                else:
                    status = status if status != 200 else 0
            except Exception:
                status = 0

        if status == 200:
            with self._lock:
                self._active.discard(card_id)
                self._pending.pop(card_id, None)
                self._attempts.pop(card_id, None)
                for key in self._wanted.pop(card_id, ()):
                    self._put(_COMPOSE, key)
            self._done.put(card_id)
            return

        missing = 400 <= status < 500 and status != 429
        with self._lock:
            self._active.discard(card_id)
            tries = self._attempts.get(card_id, 0)
            if not missing and tries < len(RETRY_DELAYS):
                self._attempts[card_id] = tries + 1
                priority = self._pending[card_id]
                timer = threading.Timer(RETRY_DELAYS[tries], self._put, (priority, card_id))
                timer.daemon = True
                timer.start()
                return
            self._pending.pop(card_id, None)
            self._attempts.pop(card_id, None)
            self._blocked[card_id] = time.monotonic() + (MISSING_COOLDOWN if missing else COOLDOWN)
            for key in self._wanted.pop(card_id, ()):
                self._images.put((key, None))
