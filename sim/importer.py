"""Turn real card data into simulator cards, and measure what is missing.

Two jobs:

  1. **Auto-import** every card the engine can already represent. A card whose
     mechanics are all supported keywords and whose text says nothing beyond
     those keywords is pure data -- stats plus flags -- and needs no code.
  2. **Report the gap.** For any decklist, say exactly which cards import for
     free and which need a hand-written hook. That number is the real cost of
     simulating a matchup, and it is far more useful than a guess.

The card database is the same one the tracker already downloads, so this stays
current without a separate source.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from hs_assistant import cards as carddb

from .cards import CARDS, CardDef, MINION, SPELL, WEAPON

KEYWORD_FLAGS = {
    "TAUNT": "taunt",
    "RUSH": "rush",
    "CHARGE": "charge",
    "DIVINE_SHIELD": "divine_shield",
    "LIFESTEAL": "lifesteal",
    "WINDFURY": "windfury",
}
"""Mechanics the engine implements as a flag on the minion. Anything outside
this set means the card does something the engine cannot express yet."""

KEYWORD_WORDS = {
    "taunt", "rush", "charge", "divine shield", "lifesteal", "windfury",
}

TYPE_MAP = {"MINION": MINION, "SPELL": SPELL, "WEAPON": WEAPON}


def _plain(text: str | None) -> str:
    """Strip markup and the game's own damage placeholders."""
    text = re.sub(r"<[^>]+>", "", text or "")
    text = text.replace("$", "").replace("#", "").replace("[x]", "")
    return " ".join(text.split()).strip()


def _is_keyword_only(text: str) -> bool:
    """True when the card's text is nothing but keyword names.

    'Taunt' and 'Taunt Divine Shield' qualify. 'Taunt. Battlecry: ...' does
    not -- the leftover words are behaviour the engine would silently drop.
    """
    if not text:
        return True
    remaining = text.lower().replace(".", " ").replace(",", " ")
    for word in sorted(KEYWORD_WORDS, key=len, reverse=True):
        remaining = remaining.replace(word, " ")
    return not remaining.strip()


@dataclass
class Coverage:
    supported: list[str]
    needs_hook: list[tuple[str, str]]
    unknown: list[str]

    @property
    def total(self) -> int:
        return len(self.supported) + len(self.needs_hook) + len(self.unknown)

    @property
    def fraction(self) -> float:
        return len(self.supported) / self.total if self.total else 0.0

    def report(self) -> str:
        lines = [
            f"{len(self.supported)}/{self.total} cards playable "
            f"({self.fraction:.0%})",
        ]
        if self.needs_hook:
            lines.append(f"\n{len(self.needs_hook)} need a hand-written hook:")
            lines += [f"  {name:<28} {text[:60]}" for name, text in self.needs_hook]
        if self.unknown:
            lines.append(f"\n{len(self.unknown)} not found in the card DB:")
            lines += [f"  {name}" for name in self.unknown]
        return "\n".join(lines)


def _raw_cards() -> list[dict]:
    """The card database as raw JSON.

    Deliberately not CardDB: that model drops `mechanics`, which is exactly the
    field that decides whether a card imports for free. Loading through
    carddb.load() first keeps the download/refresh logic in one place.
    """
    carddb.load()
    return json.loads(carddb.CACHE_PATH.read_text(encoding="utf-8"))


def to_card_def(raw: dict) -> CardDef | None:
    """Build a simulator card from a database entry, or None if it needs code."""
    if TYPE_MAP.get(raw.get("type", "")) != MINION:
        # Spells and weapons carry their whole effect in text, so a
        # "keyword-only" one would simply do nothing.
        return None

    mechanics = {m.upper() for m in (raw.get("mechanics") or [])}
    if not mechanics <= set(KEYWORD_FLAGS):
        return None
    if not _is_keyword_only(_plain(raw.get("text"))):
        return None

    flags = {field: (tag in mechanics) for tag, field in KEYWORD_FLAGS.items()}
    return CardDef(
        name=raw.get("name", "?"),
        cost=raw.get("cost") or 0,
        kind=MINION,
        attack=raw.get("attack") or 0,
        health=raw.get("health") or 0,
        **flags,
    )


def auto_import(limit: int | None = None) -> dict[str, CardDef]:
    """Every collectible card the engine can represent without new code."""
    seen: dict[str, CardDef] = {}
    for raw in _raw_cards():
        if not raw.get("collectible"):
            continue
        name = raw.get("name")
        if not name or name in seen or name in CARDS:
            continue
        built = to_card_def(raw)
        if built is not None:
            seen[name] = built
            if limit and len(seen) >= limit:
                break
    return seen


def coverage(decklist: list[str]) -> Coverage:
    """What would it cost to simulate this decklist?"""
    by_name: dict[str, dict] = {}
    for raw in _raw_cards():
        name = raw.get("name")
        if name and (name not in by_name or raw.get("collectible")):
            by_name[name] = raw

    supported, needs_hook, unknown = [], [], []
    for name in decklist:
        if name in CARDS:
            supported.append(name)
            continue
        raw = by_name.get(name)
        if raw is None:
            unknown.append(name)
        elif to_card_def(raw) is not None:
            supported.append(name)
        else:
            needs_hook.append((name, _plain(raw.get("text"))))
    return Coverage(supported, needs_hook, unknown)


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Simulator card coverage")
    parser.add_argument("--deck", help="file with one card name per line")
    args = parser.parse_args()

    if args.deck:
        from pathlib import Path

        names = [
            line.strip()
            for line in Path(args.deck).read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ]
        print(coverage(names).report())
        return 0

    imported = auto_import()
    print(f"hand-written cards : {len(CARDS)}")
    print(f"auto-imported      : {len(imported)}")
    print(f"total playable pool: {len(CARDS) + len(imported)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
