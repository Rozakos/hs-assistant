"""Infer the opponent's archetype from the cards they have revealed.

Two layers:
  1. A rule-based score against data/archetypes.json (fast, free, deterministic).
  2. Claude, which sees the same revealed cards in the prompt and can name an
     archetype the local file doesn't know about.

The local file ships with a small starter set and is meant to be edited -- it
is the only part of this project that goes stale as the meta rotates.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .cards import Card
from .config import DATA_DIR

ARCHETYPES_PATH = DATA_DIR / "archetypes.json"

STARTER_ARCHETYPES: dict = {
    "_comment": (
        "Edit this file to match the current meta. 'signature' cards are worth "
        "2 points each, 'common' cards 1 point. The highest scoring archetype "
        "for the opponent's class wins. Card names must match exactly."
    ),
    "archetypes": [],
}


@dataclass
class Matchup:
    hero_class: str = ""
    archetype: str = ""
    confidence: float = 0.0
    matched_cards: list[str] = None
    threats: list[str] = None
    unseen: list[str] = None
    """Signature cards of the matched archetype we have NOT seen yet -- i.e.
    still in their hand or deck. This is the prediction."""
    guesses: list[tuple[str, int]] = None
    """Up to three likely decks with a percentage."""
    note: str = ""
    likely: list = None
    """predict.Likely entries: cards they may hold, most relevant first."""

    def __post_init__(self) -> None:
        if self.matched_cards is None:
            self.matched_cards = []
        if self.threats is None:
            self.threats = []
        if self.unseen is None:
            self.unseen = []
        if self.guesses is None:
            self.guesses = []
        if self.likely is None:
            self.likely = []

    def describe(self) -> str:
        if not self.hero_class:
            return "Unknown opponent"
        if not self.archetype:
            return self.hero_class
        return f"{self.archetype} ({int(self.confidence * 100)}%)"


def _ensure_file() -> dict:
    if not ARCHETYPES_PATH.exists():
        ARCHETYPES_PATH.parent.mkdir(parents=True, exist_ok=True)
        ARCHETYPES_PATH.write_text(json.dumps(STARTER_ARCHETYPES, indent=2), encoding="utf-8")
        return STARTER_ARCHETYPES
    try:
        return json.loads(ARCHETYPES_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return STARTER_ARCHETYPES


class ArchetypeMatcher:
    def __init__(self, path: Path | None = None):
        self.path = path or ARCHETYPES_PATH
        self._definitions: list[dict] = _ensure_file().get("archetypes", [])

    def reload(self) -> None:
        self._definitions = _ensure_file().get("archetypes", [])

    def identify(self, hero_class: str, revealed: list[Card]) -> Matchup:
        matchup = Matchup(hero_class=hero_class)
        if not revealed:
            return matchup

        names = {card.name for card in revealed}
        best_score = 0.0
        best: dict | None = None
        best_matches: list[str] = []

        for definition in self._definitions:
            if hero_class and definition.get("class") and definition["class"] != hero_class:
                continue
            signature = set(definition.get("signature", []))
            common = set(definition.get("common", []))
            hits_sig = names & signature
            hits_common = names & common
            score = 2.0 * len(hits_sig) + 1.0 * len(hits_common)
            if score > best_score:
                best_score = score
                best = definition
                best_matches = sorted(hits_sig) + sorted(hits_common)

        if best is None:
            return matchup

        # Confidence saturates: 3 signature cards is about as sure as we get.
        matchup.archetype = best.get("name", "")
        matchup.confidence = min(1.0, best_score / 6.0)
        matchup.matched_cards = best_matches
        matchup.threats = best.get("threats", [])
        # What the archetype runs that we haven't seen: still in hand or deck.
        matchup.unseen = [n for n in best.get("signature", []) if n not in names]
        return matchup
