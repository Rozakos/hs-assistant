"""Read the deck you queued with from Decks.log.

When you hit Play, Hearthstone writes the selected deck to Decks.log as a
human-readable list followed by its deckstring. Decoding that deckstring gives
us your full 30 cards up front, which is what makes "cards left in deck"
tracking possible from turn one.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from . import deckstring
from .cards import Card, CardDB, pretty_class

DECKSTRING_RE = re.compile(r"^[A-Za-z0-9+/]{24,}={0,2}$")
DECK_NAME_RE = re.compile(r"^###\s*(?P<name>.+?)\s*$")
LOG_PREFIX_RE = re.compile(r"^\w \d[\d:.]* ")

# Hearthstone announces a decklist under several headings depending on what you
# did: opened the deck, finished editing it, or queued with it. All of them are
# followed by the same "### name / # comments / <deckstring>" block, and the
# last one seen wins -- so queuing overrides whatever you were browsing.
MARKERS = (
    "Finding Game With Deck",
    "Deck Contents Received",
    "Finished Editing Deck",
    "Starting Arena Deck",
)


@dataclass
class TrackedDeck:
    name: str = "Unknown deck"
    format: str = ""
    hero_class: str = ""
    deckstring: str = ""
    counts: dict[str, int] = field(default_factory=dict)
    """card_id -> copies in the starting deck."""
    cards: dict[str, Card] = field(default_factory=dict)
    sideboard: dict[str, list[Card]] = field(default_factory=dict)

    @property
    def size(self) -> int:
        return sum(self.counts.values())

    def remaining(self, drawn_card_ids: list[str]) -> list[tuple[Card, int]]:
        """Cards still in the deck, given what has already left it.

        Sorted by mana cost then name -- the order a tracker would show.
        """
        left = dict(self.counts)
        for card_id in drawn_card_ids:
            if card_id in left:
                left[card_id] = max(0, left[card_id] - 1)

        rows = [
            (self.cards[card_id], count)
            for card_id, count in left.items()
            if count > 0 and card_id in self.cards
        ]
        rows.sort(key=lambda row: (row[0].cost if row[0].cost is not None else 99, row[0].name))
        return rows


def _strip_prefix(line: str) -> str:
    return LOG_PREFIX_RE.sub("", line).strip()


def build_deck(code: str, card_db: CardDB, name: str = "") -> TrackedDeck | None:
    try:
        decoded = deckstring.decode(code)
    except deckstring.DeckstringError:
        return None

    deck = TrackedDeck(name=name or "Unknown deck", format=decoded.format, deckstring=code)
    for dbf_id, count in decoded.cards.items():
        card = card_db.by_dbf_id(dbf_id)
        if card is None:
            continue
        deck.counts[card.card_id] = count
        deck.cards[card.card_id] = card
        if card.card_class not in ("NEUTRAL", "") and not deck.hero_class:
            deck.hero_class = pretty_class(card.card_class)

    for hero_dbf_id in decoded.hero_dbf_ids:
        hero = card_db.by_dbf_id(hero_dbf_id)
        if hero and hero.card_class not in ("NEUTRAL", ""):
            deck.hero_class = pretty_class(hero.card_class)
            break

    for owner_dbf_id, member_dbf_ids in decoded.sideboard.items():
        owner = card_db.by_dbf_id(owner_dbf_id)
        if owner is None:
            continue
        members = [c for c in (card_db.by_dbf_id(i) for i in member_dbf_ids) if c]
        deck.sideboard[owner.name] = members

    return deck if deck.counts else None


class DeckWatcher:
    """Feed it Decks.log lines; it keeps the most recently queued deck."""

    def __init__(self, card_db: CardDB):
        self.cards = card_db
        self.deck: TrackedDeck | None = None
        self._armed = False
        self._pending_name = ""

    def feed(self, line: str) -> TrackedDeck | None:
        """Returns the deck if this line completed a new one, else None."""
        content = _strip_prefix(line)
        if not content:
            return None

        if any(marker in content for marker in MARKERS):
            self._armed = True
            self._pending_name = ""
            return None

        if not self._armed:
            return None

        name_match = DECK_NAME_RE.match(content)
        if name_match:
            self._pending_name = name_match["name"]
            return None

        if DECKSTRING_RE.match(content):
            deck = build_deck(content, self.cards, self._pending_name)
            self._armed = False
            if deck is not None:
                self.deck = deck
                return deck
        return None

    def feed_all(self, lines: list[str]) -> TrackedDeck | None:
        found = None
        for line in lines:
            result = self.feed(line)
            if result is not None:
                found = result
        return found
