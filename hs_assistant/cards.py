"""Card database, sourced from HearthstoneJSON and cached on disk.

Two lookup keys matter:
  - card id string (e.g. "CS2_029"), which is what Power.log uses
  - dbfId (an integer), which is what deckstrings encode
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from .config import DATA_DIR

CARDS_URL = "https://api.hearthstonejson.com/v1/latest/enUS/cards.json"

# cardClass values are single tokens; two of them are two words in English.
CLASS_NAMES = {"DEMONHUNTER": "Demon Hunter", "DEATHKNIGHT": "Death Knight"}


def pretty_class(raw: str) -> str:
    return CLASS_NAMES.get(raw.upper(), raw.title()) if raw else ""


CACHE_PATH = DATA_DIR / "cards.json"
MAX_CACHE_AGE = 7 * 24 * 3600  # patches land about weekly


@dataclass(frozen=True)
class Card:
    card_id: str
    dbf_id: int
    name: str
    cost: int | None
    attack: int | None
    health: int | None
    card_type: str
    card_class: str
    rarity: str
    text: str
    collectible: bool
    mechanics: frozenset = frozenset()
    race: str = ""
    school: str = ""

    def short(self) -> str:
        """One-line form used in prompts, e.g. '(3) Fireball'."""
        cost = "?" if self.cost is None else self.cost
        return f"({cost}) {self.name}"

    def detailed(self) -> str:
        bits = [self.short()]
        if self.card_type == "MINION" and self.attack is not None:
            bits.append(f"{self.attack}/{self.health}")
        elif self.card_type not in ("MINION", "SPELL"):
            bits.append(self.card_type.title())
        if self.text:
            bits.append(clean_card_text(self.text))
        return " - ".join(bits)


def clean_card_text(text: str) -> str:
    """Strip the markup Blizzard embeds in card text."""
    out = text.replace("\n", " ")
    for tag in ("<b>", "</b>", "<i>", "</i>", "[x]"):
        out = out.replace(tag, "")
    return " ".join(out.split())


class CardDB:
    def __init__(self, cards: list[dict]):
        self._by_card_id: dict[str, Card] = {}
        self._by_dbf_id: dict[int, Card] = {}
        self._by_name: dict[str, Card] = {}
        for raw in cards:
            card_id = raw.get("id")
            dbf_id = raw.get("dbfId")
            if not card_id or dbf_id is None:
                continue
            card = Card(
                card_id=card_id,
                dbf_id=int(dbf_id),
                name=raw.get("name", card_id),
                cost=raw.get("cost"),
                attack=raw.get("attack"),
                health=raw.get("health") or raw.get("durability"),
                card_type=raw.get("type", "UNKNOWN"),
                card_class=raw.get("cardClass", "NEUTRAL"),
                rarity=raw.get("rarity", ""),
                text=raw.get("text", "") or "",
                collectible=bool(raw.get("collectible")),
                mechanics=frozenset(raw.get("mechanics") or ()),
                race=raw.get("race") or "",
                school=raw.get("spellSchool") or "",
            )
            self._by_card_id[card_id] = card
            self._by_dbf_id[card.dbf_id] = card
            # Several printings share a name (CORE_/VAN_ reprints). Prefer a
            # collectible one so art lookups land on the real card.
            existing = self._by_name.get(card.name)
            if existing is None or (card.collectible and not existing.collectible):
                self._by_name[card.name] = card

    def __len__(self) -> int:
        return len(self._by_card_id)

    def by_card_id(self, card_id: str) -> Card | None:
        return self._by_card_id.get(card_id)

    def by_dbf_id(self, dbf_id: int) -> Card | None:
        return self._by_dbf_id.get(dbf_id)

    def by_name(self, name: str) -> Card | None:
        return self._by_name.get(name)

    def name_for(self, card_id: str) -> str:
        card = self.by_card_id(card_id)
        return card.name if card else (card_id or "Unknown")


def _download(path: Path) -> list[dict]:
    response = requests.get(CARDS_URL, timeout=60)
    response.raise_for_status()
    payload = response.json()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Swap in whole: an interrupted write must not leave half a database.
    tmp = path.with_suffix(".part")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    tmp.replace(path)
    return payload


def load(force_refresh: bool = False) -> CardDB:
    """Load the card DB, downloading it if the cache is missing or stale.

    A stale cache is preferred over a failed download -- the assistant should
    still work offline.
    """
    fresh = (
        CACHE_PATH.exists()
        and (time.time() - CACHE_PATH.stat().st_mtime) < MAX_CACHE_AGE
    )
    if fresh and not force_refresh:
        return CardDB(json.loads(CACHE_PATH.read_text(encoding="utf-8")))

    try:
        return CardDB(_download(CACHE_PATH))
    except Exception:
        if CACHE_PATH.exists():
            return CardDB(json.loads(CACHE_PATH.read_text(encoding="utf-8")))
        raise
