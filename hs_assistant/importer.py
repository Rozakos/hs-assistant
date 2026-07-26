"""Build data/archetypes.json from pasted decklists.

Feed it the deck exports you copy off HSReplay (or anywhere else that emits the
standard "### Name / # Class: X / <deckstring>" block) and it works out which
cards actually discriminate between archetypes:

  - a card in exactly one archetype of its class is a SIGNATURE (2 points)
  - a card in some but not all archetypes of that class is COMMON (1 point)
  - a card every archetype of that class runs is dropped -- seeing Fireball in
    a Mage deck tells you nothing, so scoring it would only add noise

That last rule is the whole point. Hand-written archetype lists tend to include
staples, which makes every archetype match every opponent.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .cards import CardDB, pretty_class
from .decks import build_deck
from .matchup import ARCHETYPES_PATH

NAME_RE = re.compile(r"^#{3}\s*(?P<name>.+?)\s*$")
CLASS_RE = re.compile(r"^#\s*Class:\s*(?P<cls>.+?)\s*$")
DECKSTRING_RE = re.compile(r"^[A-Za-z0-9+/]{24,}={0,2}$")


@dataclass
class ParsedDeck:
    name: str
    hero_class: str
    deckstring: str
    card_names: list[str] = field(default_factory=list)


def parse(text: str) -> list[ParsedDeck]:
    """Pull every '### Name ... <deckstring>' block out of a blob of text."""
    decks: list[ParsedDeck] = []
    name = ""
    hero_class = ""

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue

        match = NAME_RE.match(line)
        if match:
            name, hero_class = match["name"], ""
            continue

        match = CLASS_RE.match(line)
        if match:
            hero_class = pretty_class(match["cls"].replace(" ", ""))
            continue

        if line.startswith("#"):
            continue

        if DECKSTRING_RE.match(line) and name:
            decks.append(ParsedDeck(name=name, hero_class=hero_class, deckstring=line))
            name, hero_class = "", ""

    return decks


def build(text: str, card_db: CardDB) -> tuple[list[dict], list[str]]:
    """Returns (archetype definitions, warnings)."""
    warnings: list[str] = []
    parsed = parse(text)
    if not parsed:
        return [], ["No decklists found. Expected '### Name' followed by a deckstring."]

    for deck in parsed:
        decoded = build_deck(deck.deckstring, card_db, deck.name)
        if decoded is None:
            warnings.append(f"{deck.name}: deckstring did not decode")
            continue
        deck.card_names = sorted({card.name for card in decoded.cards.values()})
        if not deck.hero_class:
            deck.hero_class = decoded.hero_class

    parsed = [d for d in parsed if d.card_names]

    # How many archetypes of each class run each card.
    by_class: dict[str, list[ParsedDeck]] = defaultdict(list)
    for deck in parsed:
        by_class[deck.hero_class].append(deck)

    definitions: list[dict] = []
    for hero_class, decks in by_class.items():
        usage: dict[str, int] = defaultdict(int)
        for deck in decks:
            for name in deck.card_names:
                usage[name] += 1
        total = len(decks)

        for deck in decks:
            signature = [n for n in deck.card_names if usage[n] == 1]
            common = [n for n in deck.card_names if 1 < usage[n] < total]

            if total == 1:
                warnings.append(
                    f"{deck.name}: only archetype for {hero_class}, so every card "
                    "counts as signature. Import a rival list to sharpen it."
                )
            elif not signature:
                warnings.append(f"{deck.name}: no unique cards vs other {hero_class} decks")

            definitions.append(
                {
                    "name": deck.name,
                    "class": hero_class,
                    "signature": signature,
                    "common": common,
                    "threats": _threats(deck, signature, card_db),
                    "deckstring": deck.deckstring,
                }
            )

    definitions.sort(key=lambda d: (d["class"], d["name"]))
    return definitions, warnings


def _threats(deck: ParsedDeck, signature: list[str], card_db: CardDB) -> list[str]:
    """The three most expensive signature cards -- what you play around."""
    lookup = {c.name: c for c in card_db._by_card_id.values() if c.name in signature}
    ranked = sorted(
        lookup.values(),
        key=lambda c: (-(c.cost or 0), c.name),
    )
    seen: list[str] = []
    for card in ranked:
        if card.name not in seen:
            seen.append(card.name)
        if len(seen) == 3:
            break
    return seen


def write(definitions: list[dict], path: Path | None = None, merge: bool = True) -> Path:
    """Write archetypes.json, replacing same-named entries when merging."""
    target = path or ARCHETYPES_PATH
    target.parent.mkdir(parents=True, exist_ok=True)

    existing: list[dict] = []
    if merge and target.exists():
        try:
            existing = json.loads(target.read_text(encoding="utf-8")).get("archetypes", [])
        except (OSError, json.JSONDecodeError):
            existing = []

    incoming = {(d["class"], d["name"]) for d in definitions}
    kept = [d for d in existing if (d.get("class"), d.get("name")) not in incoming]

    payload = {
        "_comment": (
            "Generated by `python main.py --import-decks`. Signature cards score 2 "
            "points, common cards 1; the highest-scoring archetype for the "
            "opponent's class wins. Re-import when the meta rotates."
        ),
        "archetypes": sorted(kept + definitions, key=lambda d: (d.get("class", ""), d.get("name", ""))),
    }
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return target
