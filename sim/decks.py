"""Real decklists for the simulator.

HSReplay publishes what people actually queue, as dbfId lists. Those are the
decks worth training against -- `archetypes.json` only holds 6-8 *signature*
cards per archetype, which identifies a deck but cannot play one.

Decks land in `data/meta_decks.json` as names plus counts, so the file stays
readable and does not depend on the card DB being at a particular version.

    python -m sim.decks --list
    python -m sim.decks --coverage "Void Demon Hunter"
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from hs_assistant.config import DATA_DIR

from .cards import CardDef, CARDS

META_PATH = DATA_DIR / "meta_decks.json"


@dataclass
class MetaDeck:
    name: str
    hero_class: str
    cards: list[str]
    """One entry per copy, so len() is the deck size."""
    games: int = 0
    win_rate: float = 0.0

    @property
    def size(self) -> int:
        return len(self.cards)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "class": self.hero_class,
            "games": self.games,
            "win_rate": self.win_rate,
            "cards": self.cards,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "MetaDeck":
        return cls(
            name=raw["name"],
            hero_class=raw.get("class", ""),
            cards=list(raw.get("cards", [])),
            games=raw.get("games", 0),
            win_rate=raw.get("win_rate", 0.0),
        )


def save(decks: list[MetaDeck], path: Path = META_PATH) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "_comment": (
                    "Real decklists from HSReplay, used by sim/. One entry per "
                    "copy in `cards`. Refetch with the browser flow in CLAUDE.md."
                ),
                "decks": [d.to_dict() for d in decks],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def load(path: Path = META_PATH) -> list[MetaDeck]:
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    return [MetaDeck.from_dict(d) for d in raw.get("decks", [])]


def playable(deck: MetaDeck) -> tuple[list[CardDef], list[str]]:
    """Split a decklist into cards the engine has, and cards it does not.

    Returns (playable defs, missing names). A deck is only worth simulating
    when the missing list is short enough to hand-write.
    """
    have, missing = [], []
    for name in deck.cards:
        if name in CARDS:
            have.append(CARDS[name])
        else:
            missing.append(name)
    return have, missing


def report() -> str:
    decks = load()
    if not decks:
        return f"No decks yet. Fetch them into {META_PATH}."

    lines = [f"{len(decks)} decks in {META_PATH}\n"]
    lines.append(f"{'deck':<34} {'class':<14} {'have':>6} {'missing':>8}")
    for deck in sorted(decks, key=lambda d: -d.games):
        have, missing = playable(deck)
        lines.append(
            f"{deck.name[:33]:<34} {deck.hero_class[:13]:<14} "
            f"{len(have):>6} {len(set(missing)):>8}"
        )
    return "\n".join(lines)


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Meta decklists for the simulator")
    parser.add_argument("--list", action="store_true", help="show stored decks")
    parser.add_argument("--coverage", metavar="NAME", help="detail one deck")
    args = parser.parse_args()

    if args.coverage:
        for deck in load():
            if args.coverage.lower() in deck.name.lower():
                have, missing = playable(deck)
                print(f"{deck.name} ({deck.hero_class}) -- {deck.size} cards")
                print(f"  playable: {len(have)}/{deck.size}")
                if missing:
                    print("  needs a hook:")
                    for name in sorted(set(missing)):
                        print(f"    {name}")
                return 0
        print(f"No deck matching {args.coverage!r}")
        return 1

    print(report())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
