"""What people are actually playing this week.

Firestone, an open Hearthstone companion app, publishes its aggregated
statistics as plain JSON. We fetch it at most once a day, boil it down to what
the predictor needs and keep that on disk. Nothing is sent but the request.

Downloads run on their own thread. Without a connection the last copy is used,
and without any copy the predictor simply has nothing to say.
"""

from __future__ import annotations

import json
import threading
import time
from collections import defaultdict
from pathlib import Path

import requests

from . import deckstring
from .cards import CardDB, pretty_class
from .config import DATA_DIR

META_DIR = DATA_DIR / "meta"
BASE = "https://static.zerotoheroes.com/api"
MAX_AGE = 24 * 3600
RETRY_AFTER = 1800
FORMAT = 2
"""Bump when the shape of the boiled-down file changes."""

_HEADERS = {"User-Agent": "hs-assistant (personal deck tracker)"}
MIN_GAMES = 30


def pretty_archetype(raw: str) -> str:
    words = [w.upper() if w in ("dk", "dh", "xl", "otk") else w.capitalize() for w in raw.split("-")]
    return " ".join(words)


def compile_constructed(decks: dict, archetypes: dict, cards: CardDB) -> dict:
    """Deck lists by class, plus mulligan results by deck type."""
    classes: dict[str, list] = defaultdict(list)
    for entry in decks.get("deckStats", []):
        games = int(entry.get("totalGames") or 0)
        if games < MIN_GAMES:
            continue
        try:
            decoded = deckstring.decode(entry["decklist"])
        except (deckstring.DeckstringError, KeyError, ValueError):
            continue
        counts: dict[str, int] = {}
        for dbf_id, count in decoded.cards.items():
            card = cards.by_dbf_id(dbf_id)
            if card is not None:
                counts[card.name] = counts.get(card.name, 0) + count
        if len(counts) >= 10:
            classes[pretty_class(entry.get("playerClass", ""))].append(
                [pretty_archetype(entry.get("archetypeName") or "unknown"), games, counts]
            )

    mulligan: dict[str, dict] = {}
    for entry in archetypes.get("archetypeStats", []):
        sides = {}
        for side in entry.get("coinPlayInfo") or []:
            table = {}
            for row in side.get("cardsData") or []:
                kept = int(row.get("inHandAfterMulligan") or 0)
                card = cards.by_card_id(row.get("cardId", ""))
                if card is not None and kept >= 100:
                    table[card.name] = [kept, int(row.get("inHandAfterMulliganThenWin") or 0)]
            if table:
                sides[side.get("coinPlay", "")] = table
        if sides:
            mulligan[pretty_archetype(entry.get("name", ""))] = sides
    return {"classes": dict(classes), "mulligan": mulligan}


def compile_arena(raw: dict, cards: CardDB) -> dict:
    """Average copies per draft and mulligan results for one class."""
    rows = raw.get("stats", [])
    total = sum(int(r["stats"].get("inStartingDeck") or 0) for r in rows) / 30 or 1
    pool, mulligan = {}, {}
    for row in rows:
        card = cards.by_card_id(row.get("cardId", ""))
        stats = row["stats"]
        copies = int(stats.get("inStartingDeck") or 0) / total
        if card is None or copies < 0.01:
            continue
        pool[card.name] = round(pool.get(card.name, 0) + copies, 4)
        kept = int(stats.get("inHandAfterMulligan") or 0)
        if kept >= 60:
            mulligan[card.name] = [kept, int(stats.get("inHandAfterMulliganThenWin") or 0)]
    return {"pool": pool, "mulligan": mulligan}


class MetaStore:
    def __init__(self, card_db: CardDB | None = None, folder: Path | None = None):
        self.cards = card_db
        self.folder = folder or META_DIR
        self.version = 0
        self._data: dict[str, dict] = {}
        self._tried: dict[str, float] = {}
        self._lock = threading.Lock()

    @staticmethod
    def key(kind: str, hero_class: str = "") -> str:
        if kind == "arena":
            return f"arena-{hero_class.lower().replace(' ', '')}" if hero_class else ""
        return kind if kind in ("standard", "wild") else ""

    def get(self, kind: str, hero_class: str = "") -> dict | None:
        return self._data.get(self.key(kind, hero_class))

    def ensure(self, kind: str, hero_class: str = "") -> None:
        """Have this data ready soon. Returns at once; safe to call often."""
        key = self.key(kind, hero_class)
        if not key:
            return
        with self._lock:
            last = self._tried.get(key)
            if last is not None and time.monotonic() - last < RETRY_AFTER:
                return
            self._tried[key] = time.monotonic()
        threading.Thread(target=self._load, args=(key,), daemon=True, name=f"meta-{key}").start()

    def _load(self, key: str) -> None:
        path = self.folder / f"{key}.json"
        saved = None
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if saved.get("format") != FORMAT:
                saved = None
        except (OSError, ValueError):
            pass
        if saved is not None:
            self._publish(key, saved)
            if time.time() - saved.get("fetched", 0) < MAX_AGE:
                return
        try:
            fresh = self._fetch(key)
        except Exception:
            return  # offline or changed upstream: keep what we have
        fresh.update(format=FORMAT, fetched=time.time())
        self._publish(key, fresh)
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".part")
            tmp.write_text(json.dumps(fresh), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    def _publish(self, key: str, data: dict) -> None:
        self._data[key] = data
        self.version += 1

    def _download(self, path: str) -> dict:
        response = requests.get(f"{BASE}/{path}", headers=_HEADERS, timeout=40)
        response.raise_for_status()
        return response.json()

    def _fetch(self, key: str) -> dict:
        if self.cards is None:
            from . import cards

            self.cards = cards.load()
        if key.startswith("arena-"):
            raw = self._download(f"arena/stats/cards/arena/last-patch/{key[6:]}.gz.json")
            data = compile_arena(raw, self.cards)
            if not data["pool"]:
                raise ValueError("empty arena data")
        else:
            tail = f"{key}/all/last-patch/overview-from-hourly.gz.json"
            decks = self._download(f"constructed/stats/decks/{tail}")
            try:
                archetypes = self._download(f"constructed/stats/archetypes/{tail}")
            except Exception:
                archetypes = {}  # only the mulligan advice needs it
            raw = decks
            data = compile_constructed(decks, archetypes, self.cards)
            if not data["classes"]:
                raise ValueError("empty deck data")
        data["updated"] = raw.get("lastUpdated", "")
        return data
