"""Ask Claude what to play.

The prompt is split so the stable half (rules framing, your decklist) sits in a
cached system prompt and only the volatile board state changes per turn. That
keeps the per-turn cost to roughly the size of the board description.
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from pathlib import Path

import anthropic

from .cards import Card
from .config import Config
from .decks import TrackedDeck
from .gamestate import GameState
from . import plan as plan_mod
from .matchup import Matchup

SYSTEM_PROMPT = """You are a Hearthstone coach watching a live game over the \
player's shoulder. You see the exact game state, read from the game's own logs.

Commit to the single best line for this turn. Not options -- the line.

You answer as JSON matching the given schema. It renders as a numbered
checklist in an overlay, so each step must be one physical click.

Rules for your answer:
- `summary`: the whole turn as one imperative line. No preamble.
- `steps`: every click in order. `card` is the card or minion acting and must
  match its name exactly as given in the state. `target` is the thing being
  hit ("face" for the enemy hero), or "" when there is none. `note` is at most
  six words -- damage arithmetic or the reason, e.g. "kills it, survives 5/1".
- Attacks are separate steps from plays. Order them exactly as they should be
  clicked, including trades before or after developing.
- Before writing any attack step, check the minion's own line in the state.
  "can't attack" means it cannot attack at all this turn. A minion marked
  RUSH can attack minions but NOT the enemy hero -- never send one to face.
- End with an `end_turn` step only when mana is deliberately left unspent.
- `mana_spent` must not exceed the mana available. Check it before answering.
- `watch_for`: opponent cards this line plays around. Empty list if none.
- NEVER offer alternatives. Weigh the branches internally and emit only the
  winner. There is no field for options because there must not be any.
- Name specific cards and exact numbers. "Two Raptors into the 5/5, it
  survives at 5/1, Stinger finishes it" beats "trade efficiently".
- Respect the mana. Never suggest a line costing more than they have.
- Tailor to THIS opponent. Use the cards they have actually played this game
  to infer what they are holding and what they do next turn, and say how the
  line accounts for it. Generic advice is a failure.
- If lethal is available, lead with it and show the damage arithmetic.
- If the correct play is to pass or hold, say so plainly and commit to it.
- Be terse. The player is on a turn timer."""


@dataclass
class Advice:
    text: str
    turn: int
    latency: float
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    error: str = ""
    plan: object | None = None

    @property
    def ok(self) -> bool:
        return not self.error


def _card_line(card: Card | None) -> str:
    return card.detailed() if card else "(hidden card)"


def describe_deck(deck: TrackedDeck | None, drawn: list[str]) -> str:
    if deck is None:
        return "Deck: unknown (no deck was read from Decks.log this session)."

    remaining = deck.remaining(drawn)
    total_left = sum(count for _, count in remaining)
    lines = [
        f"Your deck: {deck.name} ({deck.hero_class}, {deck.format}).",
        f"{total_left} cards still in the deck:",
    ]
    lines += [f"  {count}x {card.detailed()}" for card, count in remaining]
    if deck.sideboard:
        for owner, members in deck.sideboard.items():
            names = ", ".join(c.name for c in members)
            lines.append(f"Sideboard for {owner}: {names}")
    return "\n".join(lines)


def describe_state(state: GameState, matchup: Matchup) -> str:
    me = state.local_player_id
    them = state.opponent_player_id

    my_health, my_armor = state.hero_health(me)
    their_health, their_armor = state.hero_health(them)
    my_mana, my_crystals = state.mana(me)

    def health_str(health: int, armor: int) -> str:
        return f"{health} hp" + (f" + {armor} armor" if armor else "")

    def plural(count: int, noun: str) -> str:
        return f"{count} {noun}" if count == 1 else f"{count} {noun}s"

    if state.in_mulligan:
        header = (
            "*** MULLIGAN — the player is choosing which cards to KEEP or "
            "REPLACE right now. Advise on that, not on a turn. For each card "
            "say KEEP or TOSS. There is no board and no mana yet. ***"
        )
    else:
        whose_turn = "your turn" if state.is_local_turn() else "the opponent's turn"
        header = f"Turn {state.turn}. It is {whose_turn}."

    lines = [
        header,
        "",
        f"YOU ({state.hero_class(me) or 'unknown class'}): {health_str(my_health, my_armor)}, "
        f"{my_mana}/{my_crystals} mana available, {plural(state.deck_count(me), 'card')} in deck.",
    ]

    hand = state.hand(me)
    lines.append(
        f"Your hand ({len(hand)}), in left-to-right order. Only position 1 and "
        f"position {len(hand)} trigger Outcast:"
    )
    lines += [
        f"  {i}. {_card_line(card)}"
        + (
            "   <-- OUTCAST POSITION"
            if card is not None and i in (1, len(hand)) and "Outcast" in (card.text or "")
            else ""
        )
        for i, card in enumerate(hand, start=1)
    ] or ["  (empty)"]

    my_board = state.board(me)
    lines.append(f"Your board ({len(my_board)}):")
    lines += [f"  - {m.describe(with_text=True)}" for m in my_board] or ["  (empty)"]

    my_secrets = [c for c in state.secrets(me) if c]
    if my_secrets:
        lines.append("Your secrets: " + ", ".join(c.name for c in my_secrets))

    lines += [
        "",
        f"OPPONENT ({matchup.describe()}): {health_str(their_health, their_armor)}, "
        f"{plural(state.hand_size(them), 'card')} in hand, "
        f"{plural(state.deck_count(them), 'card')} in deck.",
    ]

    their_board = state.board(them)
    lines.append(f"Opponent board ({len(their_board)}):")
    lines += [f"  - {m.describe(with_text=True)}" for m in their_board] or ["  (empty)"]

    their_secrets = state.secrets(them)
    if their_secrets:
        known = [c.name for c in their_secrets if c]
        lines.append(
            f"Opponent secrets: {len(their_secrets)} active"
            + (f" ({', '.join(known)})" if known else " (unknown)")
        )

    revealed = state.opponent_revealed_cards()
    if revealed:
        lines.append("Opponent has PLAYED this game: " + ", ".join(c.name for c in revealed))

    known_hand = state.opponent_known_hand()
    if known_hand:
        lines.append("Known to be in their hand: " + ", ".join(c.name for c in known_hand))

    if matchup.matched_cards:
        lines.append("Archetype matched on: " + ", ".join(matchup.matched_cards))
    if matchup.unseen:
        lines.append(
            "LIKELY STILL TO COME (archetype cards not yet seen): "
            + ", ".join(matchup.unseen)
        )
    if matchup.threats:
        lines.append("Biggest threats in this archetype: " + ", ".join(matchup.threats))

    my_fatigue = state.fatigue(me)
    if my_fatigue:
        lines.append(f"You are in fatigue ({my_fatigue} damage per draw).")

    return "\n".join(lines)


class Advisor:
    def __init__(self, config: Config):
        self.config = config
        self._client: anthropic.Anthropic | None = None
        self._last_call = 0.0

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            # Resolves ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, or an
            # `ant auth login` profile -- in that order.
            self._client = anthropic.Anthropic(timeout=self.config.request_timeout)
        return self._client

    def rate_limited(self) -> bool:
        return (time.monotonic() - self._last_call) < self.config.min_seconds_between_calls

    def ask(
        self,
        state: GameState,
        deck: TrackedDeck | None,
        matchup: Matchup,
        question: str = "",
        frame_path: Path | None = None,
    ) -> Advice:
        started = time.monotonic()
        self._last_call = started

        deck_block = describe_deck(deck, state.drawn_from_deck(state.local_player_id))
        state_block = describe_state(state, matchup)
        ask = question.strip() or "What should I play this turn?"

        content: list[dict] = []
        if frame_path is not None and frame_path.exists():
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": base64.standard_b64encode(frame_path.read_bytes()).decode(),
                    },
                }
            )
            content.append(
                {
                    "type": "text",
                    "text": "A screenshot of the board is attached. The text state below "
                    "is authoritative; use the image only for anything it does not cover.",
                }
            )
        content.append({"type": "text", "text": f"{state_block}\n\n{ask}"})

        try:
            response = self.client.messages.create(
                model=self.config.model,
                max_tokens=self.config.max_tokens,
                thinking={"type": "adaptive"},
                # Structured output so the overlay can render numbered steps
                # with card art rather than making the player parse prose.
                output_config={
                    "effort": self.config.effort,
                    "format": {"type": "json_schema", "schema": plan_mod.PLAN_SCHEMA},
                },
                system=[
                    {"type": "text", "text": SYSTEM_PROMPT},
                    # The decklist is stable for the whole game, so it caches
                    # and every later turn only pays for the board state.
                    {
                        "type": "text",
                        "text": deck_block,
                        "cache_control": {"type": "ephemeral"},
                    },
                ],
                messages=[{"role": "user", "content": content}],
            )
        except anthropic.APIError as exc:
            return Advice(text="", turn=state.turn, latency=time.monotonic() - started, error=str(exc))
        except Exception as exc:  # network stack, auth resolution, etc.
            return Advice(text="", turn=state.turn, latency=time.monotonic() - started, error=repr(exc))

        if response.stop_reason == "refusal":
            return Advice(
                text="",
                turn=state.turn,
                latency=time.monotonic() - started,
                error="Request was declined by the model's safety classifiers.",
            )

        text = "\n".join(block.text for block in response.content if block.type == "text").strip()

        # The response is JSON matching PLAN_SCHEMA; persist it so the overlay's
        # file watcher renders the steps. Prose is kept as a fallback for the
        # text panel if the JSON ever fails to parse.
        turn_plan: plan_mod.Plan | None = None
        try:
            turn_plan = plan_mod.Plan.from_dict(json.loads(text))
            turn_plan.write()
        except (json.JSONDecodeError, ValueError, TypeError, OSError):
            turn_plan = None

        return Advice(
            text=turn_plan.summary if turn_plan else text,
            plan=turn_plan,
            turn=state.turn,
            latency=time.monotonic() - started,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            cached_tokens=response.usage.cache_read_input_tokens or 0,
        )
