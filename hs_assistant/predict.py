"""Guess the opponent's deck and what they are holding.

Every real list of their class is weighed by how often it is played and how
well it explains the cards seen so far. Adding those weights up gives both the
likely deck type and, card by card, the chance it is in their hand right now.

Percentages are estimates from public statistics, not knowledge: a card the log
has actually shown us is marked as known instead.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from . import effects
from .cards import Card, CardDB, clean_card_text
from .gamestate import GameState
from .matchup import ArchetypeMatcher, Matchup
from .meta import MetaStore

MISS = 0.03
"""How well a list explains a card it does not run. Not zero: lists vary."""
UNKNOWN_SHARE = 0.06
UNKNOWN_FIT = 0.12
"""A homebrew hypothesis that explains anything a little, so that three odd
cards do not turn into a confident wrong answer."""

ROWS = 12
_CLEAR = re.compile(
    r"(destroy|return|transform) all (enemy )?minions|"
    r"deal \$?\d+ damage (to|(randomly )?split among) all (other |enemy )?(minions|enemies|characters)|"
    r"set the (attack|health)[^.]* of all",
    re.I,
)


@dataclass(frozen=True)
class Likely:
    card: Card
    chance: float
    """Chance that at least one copy is in hand right now."""
    danger: str = ""
    """clear | burst, when they can afford it next turn."""


def is_clear(card: Card) -> bool:
    return bool(_CLEAR.search(clean_card_text(card.text)))


def burst_of(card: Card) -> int:
    """Certain damage to our face from this one card."""
    total = sum(
        e.amount for e in effects.read(card).effects
        if e.kind == "damage" and e.scope in (effects.ANY, effects.ENEMY_HERO, effects.ALL_ENEMIES)
    )
    if card.card_type == "MINION" and "CHARGE" in card.mechanics:
        total += card.attack or 0
    return total


class Predictor:
    def __init__(self, card_db: CardDB, store: MetaStore):
        self.cards = card_db
        self.store = store
        self.fallback = ArchetypeMatcher()
        self._key: tuple | None = None
        self._last = Matchup()

    def reload(self) -> None:
        self._key = None
        self.fallback.reload()

    def update(self, state: GameState, my_deck=None) -> Matchup:
        them = state.opponent_player_id
        if them is None:
            return Matchup()
        hero_class = state.hero_class(them)
        seen = Counter(c.name for c in state.opponent_deck_cards())
        hand = state.opponent_hand()
        # Cards from their own deck that we cannot see: the only hiding places.
        hidden = sum(1 for s in hand if s.card is None and not s.created_by and not s.coin)
        deck_left = state.deck_count(them)
        crystals = state.mana(them)[1]
        coin = any(s.coin for s in hand)
        key = (
            state.game_kind, hero_class, tuple(sorted(seen.items())), hidden, deck_left,
            crystals, coin, state.is_local_turn(), self.store.version,
        )
        if key == self._key:
            return self._last
        self._key = key

        next_mana = min(10, crystals + 1) if state.is_local_turn() else crystals
        reach = next_mana + (1 if coin else 0)
        share = hidden / (hidden + deck_left) if hidden + deck_left else 0.0

        if state.game_kind == "arena":
            result = self._arena(hero_class, seen, share, reach)
        else:
            result = self._constructed(state, hero_class, seen, share, reach)
        self._last = result
        return result

    # -- constructed -------------------------------------------------------

    def _constructed(self, state, hero_class, seen, share, reach) -> Matchup:
        data = self.store.get(state.game_kind) or {}
        lists = data.get("classes", {}).get(hero_class)
        if not lists:
            # No statistics for this mode: the bundled archetype file still helps.
            old = self.fallback.identify(hero_class, state.opponent_revealed_cards())
            old.note = "No current deck data"
            return old

        games = sum(entry[1] for entry in lists)
        unknown = UNKNOWN_SHARE
        for name, copies in seen.items():
            unknown *= UNKNOWN_FIT ** copies

        weights = []
        for _name, played, counts in lists:
            weight = (1 - UNKNOWN_SHARE) * played / games
            for name, copies in seen.items():
                weight *= MISS ** max(0, copies - counts.get(name, 0))
            weights.append(weight)
        total = sum(weights) + unknown
        if total <= 0:
            return Matchup(hero_class=hero_class, note="Unusual deck")

        kinds: dict[str, float] = defaultdict(float)
        present: dict[str, float] = defaultdict(float)
        holding: dict[str, float] = defaultdict(float)
        absent = 1 - share
        for (kind, _played, counts), weight in zip(lists, weights):
            part = weight / total
            kinds[kind] += part
            if part < 1e-5:
                continue
            for name, copies in counts.items():
                left = copies - seen.get(name, 0)
                if left > 0:
                    present[name] += part
                    holding[name] += part * (1 - absent ** left)

        ranked = sorted(kinds.items(), key=lambda kv: -kv[1])
        guesses = [(n, round(p * 100)) for n, p in ranked[:3] if p >= 0.05]
        result = Matchup(hero_class=hero_class, guesses=guesses)
        if unknown / total > 0.5:
            result.note = "Unusual deck, does not match the common lists"
        elif not seen:
            result.note = "Most played decks of this class"
        if ranked and guesses and seen:
            result.archetype, result.confidence = ranked[0]
        top = next((c for k, _g, c in lists if ranked and k == ranked[0][0]), {})
        result.matched_cards = sorted(n for n in seen if n in top)
        self._fill(result, present, holding, reach)
        return result

    # -- arena -------------------------------------------------------------

    def _arena(self, hero_class, seen, share, reach) -> Matchup:
        result = Matchup(hero_class=hero_class, note="Arena: no fixed deck, showing common picks")
        pool = (self.store.get("arena", hero_class) or {}).get("pool", {})
        present, holding = {}, {}
        for name, copies in pool.items():
            left = max(copies - seen.get(name, 0), copies * 0.2)
            present[name] = min(1.0, left)
            holding[name] = min(1.0, left) * share
        self._fill(result, present, holding, reach)
        return result

    def _fill(self, result: Matchup, present: dict, holding: dict, reach: int) -> None:
        entries = []
        for name, chance in holding.items():
            card = self.cards.by_name(name)
            if card is None or chance < 0.02:
                continue
            danger = ""
            if (card.cost or 0) <= reach:
                danger = "clear" if is_clear(card) else "burst" if burst_of(card) >= 4 else ""
            entries.append(Likely(card, chance, danger))

        def rank(entry: Likely) -> float:
            return entry.chance * (2.2 if entry.danger else 1.0)

        entries.sort(key=rank, reverse=True)
        result.likely = entries[:ROWS]
        result.threats = [e.card.name for e in result.likely if e.danger]
        result.unseen = [e.card.name for e in result.likely]


def opponent_rows(state: GameState, matchup: Matchup, card_db: CardDB) -> tuple[list, str]:
    """Rows for the overlay: what they hold, what may come, what is gone."""
    rows: list[tuple] = []
    known = state.opponent_known_hand()
    if known:
        rows.append(("", "KNOWN IN HAND", 0, "caption"))
        rows += [(c.card_id, c.short(), 1, "threat", "seen") for c in known]

    if matchup.likely:
        rows.append(("", "MAY BE HOLDING", 0, "caption"))
        for entry in matchup.likely:
            style = "danger" if entry.danger and entry.chance >= 0.08 else "normal"
            rows.append((entry.card.card_id, entry.card.short(), 1, style, f"{round(entry.chance * 100)}%"))
    elif matchup.unseen:
        rows.append(("", "STILL TO COME", 0, "caption"))
        for name in matchup.unseen:
            card = card_db.by_name(name)
            if card is not None:
                rows.append((card.card_id, card.short(), 1,
                             "threat" if name in matchup.threats else "normal"))

    played = state.opponent_revealed_cards()
    if played:
        rows.append(("", f"PLAYED ({len(played)})", 0, "caption"))
        counts = Counter(c.name for c in played)
        done = set()
        for card in reversed(played):  # most recent first
            if card.name not in done:
                done.add(card.name)
                rows.append((card.card_id, card.short(), counts[card.name], "played"))
    return rows, ""


def hand_slots(state: GameState) -> list[dict]:
    return [
        {
            "known": s.card.name if s.card else "",
            "held": s.held,
            "kept": s.kept,
            "created_by": s.created_by,
            "coin": s.coin,
        }
        for s in state.opponent_hand()
    ]
