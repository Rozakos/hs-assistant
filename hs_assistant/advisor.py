"""Ask Claude what to play.

The prompt is split so the stable half (rules framing, your decklist) sits in a
cached system prompt and only the volatile board state changes per turn. That
keeps the per-turn cost to roughly the size of the board description.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import anthropic

from .cards import Card, clean_card_text
from .config import Config
from .decks import TrackedDeck
from .gamestate import GameState
from . import claude_cli
from . import plan as plan_mod
from . import planner, solver
from .matchup import Matchup

SYSTEM_PROMPT = """You are a Hearthstone coach watching a live game over the \
player's shoulder. The state below is read from the game's own log and is exact.
Commit to the single best line for this turn and return it as the plan.

Trust, in this order:
- Legal moves. Where the state lists them, they come from the game itself:
  choose only from that list. Without a list, check each minion's own flags:
  "can't attack" cannot attack this turn; RUSH may hit minions, never face.
- Card costs as shown. They include discounts and increases, which may differ
  from the printed cost. Never spend more mana than is available.
- Your weapon, if one is listed: a hero attack is a step too.
- SOLVED COMBAT, if present, comes from a search over every attack order,
  weapon included. It leaves out cards in hand and the hero power, so its face
  damage is a floor. If it does not say LETHAL, claim lethal only when spells or
  the hero power close the gap, and show the arithmetic in `note`.
- A local plan, if present, was computed offline. It is your baseline: keep it
  unless card text, the opponent's likely reply or a longer view beats it.

The overlay draws each step as one physical click:
- `summary`: the whole turn as one imperative line.
- `steps`: in click order. `card` is the acting card or minion, spelled exactly
  as in the state; `target` is what is hit ("face" for the enemy hero) or "";
  `note` is at most six words of arithmetic or reason.
- Attacks and plays are separate steps. Add `end_turn` only when mana is left
  unspent on purpose.
- Consider the hero power every turn (action "hero_power").
- During the mulligan, give one keep or toss step per offered card.
- `watch_for`: opponent cards this line plays around, judged from what they
  have actually played. Empty if none.

Read card text before acting on a card, including what deathrattles and auras
do. If lethal is available, lead with it. If passing is right, say so. Never
offer alternatives. Be terse: the player is on a turn timer."""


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

    power, power_cost, power_used = state.hero_power(me)
    if power is not None:
        status = "ALREADY USED this turn" if power_used else "available"
        lines.append(
            f"Your hero power: ({power_cost}) {power.name} — {status}"
            + (f" — {clean_card_text(power.text)}" if power.text else "")
        )

    weapon = state.weapon(me)
    if weapon is not None:
        lines.append(f"Your weapon: {weapon.describe()}")

    hand = state.hand_cards(me)
    lines.append(
        f"Your hand ({len(hand)}), in left-to-right order, with costs as they "
        f"are now. Only position 1 and position {len(hand)} trigger Outcast:"
    )
    for i, held in enumerate(hand, start=1):
        line = f"  {i}. {_card_line(held.card)}"
        if held.card is not None and held.cost != held.card.cost:
            line += f"   <-- COSTS {held.cost} NOW"
        if held.card is not None and i in (1, len(hand)) and "Outcast" in (held.card.text or ""):
            line += "   <-- OUTCAST POSITION"
        if held.playable is False and held.reason:
            line += f"   [cannot be played: {held.reason}]"
        lines.append(line)
    if not hand:
        lines.append("  (empty)")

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

    their_power, their_cost, _ = state.hero_power(them)
    if their_power is not None:
        lines.append(
            f"Opponent hero power: ({their_cost}) {their_power.name}"
            + (f" — {clean_card_text(their_power.text)}" if their_power.text else "")
        )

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

    their_weapon = state.weapon(them)
    if their_weapon is not None:
        lines.append(f"Opponent weapon: {their_weapon.describe()}")
    if matchup.guesses:
        lines.append(
            "Likely decks, from public statistics: "
            + ", ".join(f"{name} {percent}%" for name, percent in matchup.guesses)
        )
    if matchup.likely:
        lines.append(
            "Chance they hold it right now (estimates, not knowledge): "
            + ", ".join(f"{e.card.name} {round(e.chance * 100)}%" for e in matchup.likely)
        )
    if matchup.matched_cards:
        lines.append("Archetype matched on: " + ", ".join(matchup.matched_cards))
    if matchup.unseen and not matchup.likely:
        lines.append(
            "LIKELY STILL TO COME (archetype cards not yet seen): "
            + ", ".join(matchup.unseen)
        )
    if matchup.threats and not matchup.likely:
        lines.append("Biggest threats in this archetype: " + ", ".join(matchup.threats))

    my_fatigue = state.fatigue(me)
    if my_fatigue:
        lines.append(f"You are in fatigue ({my_fatigue} damage per draw).")

    if not state.in_mulligan and state.is_local_turn():
        lines += ["", describe_attacks(state)]
        baseline = planner.quick_plan(state, matchup)
        if baseline is not None:
            lines += ["", "LOCAL PLAN (computed offline, cannot read every card):", f"  {baseline.summary}"]
            lines += [f"  {i}. {s.label()}" + (f" ({s.note})" if s.note else "")
                      for i, s in enumerate(baseline.steps, start=1)]

    return "\n".join(lines)


def describe_attacks(state: GameState) -> str:
    """The solver's verdict on this turn's combat.

    This is searched, not reasoned about: attack orders are tried with Taunt,
    Rush, Divine Shield and the weapon enforced. It is
    here because the expensive mistakes in this project were all arithmetic --
    a lethal called through five aura-granted Taunts, Rush minions pointed at
    the face. Those are not judgement calls and should not be left to one.
    """
    verdict = solver.solve_state(state)

    header = "SOLVED COMBAT (attacks only, weapon included; cards in hand can add to it):"
    if not verdict.swings:
        return header + "\n  No attack is worth making this turn."

    lines = [header]
    if verdict.lethal:
        lines.append(f"  *** LETHAL ON BOARD -- {verdict.face_damage} damage to face ***")
        if state.secrets(state.opponent_player_id):
            lines.append("  Their secret could still stop it.")
    for swing in verdict.swings:
        note = f"  ({swing.note})" if swing.note else ""
        lines.append(f"  - {swing.attacker} -> {swing.target}{note}")
    if not verdict.lethal:
        lines.append(f"  Face damage available from attacks: {verdict.face_damage}")
    return "\n".join(lines)


EFFORTS = ("low", "medium", "high", "xhigh", "max")
MIN_MAX_TOKENS = 16000
"""Thinking is always on and counts against max_tokens, so an old config with a
small value would truncate every plan."""

CLI_FORMAT = (
    "Reply with exactly one JSON object matching this JSON Schema, and nothing "
    "else: no prose, no code fence.\n"
)


@dataclass
class Job:
    """Everything one request needs, copied out of the game state so the network
    call can run on another thread while the state keeps changing."""

    turn: int
    deck_block: str
    prompt: str
    route: str
    frame_path: Path | None = None


class Advisor:
    def __init__(self, config: Config):
        self.config = config
        self._client: anthropic.Anthropic | None = None
        self._last_call = float("-inf")
        self._api_credential: bool | None = None

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            # Resolves ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, or an
            # `ant auth login` profile -- in that order.
            self._client = anthropic.Anthropic(timeout=self.config.request_timeout, max_retries=1)
        return self._client

    def rate_limited(self) -> bool:
        return (time.monotonic() - self._last_call) < self.config.min_seconds_between_calls

    def has_api_credential(self) -> bool:
        """Whether the SDK itself finds something to authenticate with."""
        if self._api_credential is None:
            try:
                client = self.client
                self._api_credential = bool(
                    client.api_key or client.auth_token or getattr(client, "credentials", None)
                )
            except Exception:
                self._api_credential = False
        return self._api_credential

    def route(self) -> str | None:
        """"api", "claude_code", or None when neither can be used."""
        via = self.config.claude_via
        if via == "api":
            return "api"
        if via == "auto" and self.has_api_credential():
            return "api"
        return "claude_code" if claude_cli.find_claude() else None

    def prepare(
        self,
        state: GameState,
        deck: TrackedDeck | None,
        matchup: Matchup,
        question: str = "",
        frame_path: Path | None = None,
        route: str | None = None,
    ) -> Job:
        """Render the prompt. Call on the thread that owns the state."""
        self._last_call = time.monotonic()
        ask = question.strip() or "What should I play this turn?"
        return Job(
            turn=state.turn,
            deck_block=describe_deck(deck, state.drawn_from_deck(state.local_player_id)),
            prompt=f"{describe_state(state, matchup)}\n\n{ask}",
            route=route or self.route() or "api",
            frame_path=frame_path,
        )

    def ask(
        self,
        state: GameState,
        deck: TrackedDeck | None,
        matchup: Matchup,
        question: str = "",
        frame_path: Path | None = None,
    ) -> Advice:
        return self.send(self.prepare(state, deck, matchup, question, frame_path))

    def send(self, job: Job, cancel: threading.Event | None = None) -> Advice:
        """Make the call. Safe on a worker thread; never raises."""
        started = time.monotonic()
        try:
            if job.route == "claude_code":
                advice = self._send_cli(job, cancel)
            else:
                advice = self._send_api(job)
        except claude_cli.ClaudeCLIError as exc:
            advice = Advice(text="", turn=job.turn, latency=0, error=str(exc))
        except Exception as exc:
            advice = Advice(text="", turn=job.turn, latency=0, error=friendly_error(exc))
        advice.latency = time.monotonic() - started
        return advice

    def _effort(self) -> str:
        return self.config.effort if self.config.effort in EFFORTS else "low"

    def _send_cli(self, job: Job, cancel: threading.Event | None) -> Advice:
        system = "\n\n".join(
            [SYSTEM_PROMPT, job.deck_block, CLI_FORMAT + json.dumps(plan_mod.PLAN_SCHEMA)]
        )
        reply = claude_cli.run(
            job.prompt,
            system,
            model=self.config.model,
            effort=self._effort(),
            timeout=max(self.config.request_timeout, 90.0),
            cancel=cancel,
        )
        turn_plan = plan_mod.Plan.from_dict(reply.plan) if reply.plan else None
        return Advice(
            text=turn_plan.summary if turn_plan else reply.text,
            plan=turn_plan,
            turn=job.turn,
            latency=0,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            cached_tokens=reply.cached_tokens,
        )

    def _send_api(self, job: Job) -> Advice:
        content: list[dict] = []
        if job.frame_path is not None and job.frame_path.exists():
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": base64.standard_b64encode(job.frame_path.read_bytes()).decode(),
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
        content.append({"type": "text", "text": job.prompt})

        for _attempt in range(2):
            # No `thinking` argument: it is always on for this model and cannot
            # be disabled; effort is the depth control.
            response = self.client.messages.create(
                model=self.config.model,
                max_tokens=max(self.config.max_tokens, MIN_MAX_TOKENS),
                # Structured output so the overlay can render numbered steps
                # with card art rather than making the player parse prose.
                output_config={
                    "effort": self._effort(),
                    "format": {"type": "json_schema", "schema": plan_mod.PLAN_SCHEMA},
                },
                system=[
                    {"type": "text", "text": SYSTEM_PROMPT},
                    # The decklist is stable for the whole game, so it caches
                    # and every later turn only pays for the board state.
                    {
                        "type": "text",
                        "text": job.deck_block,
                        "cache_control": {"type": "ephemeral"},
                    },
                ],
                messages=[{"role": "user", "content": content}],
            )
            if response.stop_reason != "schema_enforcement_failed":
                break

        failure = {
            "refusal": "Claude declined this request.",
            "max_tokens": "Claude's answer was cut off (max_tokens). Raise max_tokens or lower effort.",
            "schema_enforcement_failed": "Claude's answer did not fit the plan format twice. Press Ask again.",
        }.get(response.stop_reason)
        if failure:
            return Advice(text="", turn=job.turn, latency=0, error=failure)

        text = "\n".join(block.text for block in response.content if block.type == "text").strip()
        # Prose is kept as a fallback for the text panel if the JSON ever fails
        # to parse.
        try:
            turn_plan = plan_mod.Plan.from_dict(json.loads(text))
        except (ValueError, TypeError, AttributeError):
            turn_plan = None

        return Advice(
            text=turn_plan.summary if turn_plan else text,
            plan=turn_plan,
            turn=job.turn,
            latency=0,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            cached_tokens=response.usage.cache_read_input_tokens or 0,
        )


def friendly_error(exc: Exception) -> str:
    """A short line for the overlay. Most specific class first."""
    for kind, message in (
        (anthropic.AuthenticationError, "API key rejected. Check ANTHROPIC_API_KEY or run `ant auth login`."),
        (anthropic.PermissionDeniedError, "This API key may not use that model."),
        (anthropic.NotFoundError, "Model not found. Check `model` in config.json."),
        (anthropic.RateLimitError, "Claude is rate limited. Try again in a moment."),
        (anthropic.BadRequestError, "Claude rejected the request: {detail}"),
        (anthropic.InternalServerError, "Claude is having trouble (server error). Try again."),
        (anthropic.APIStatusError, "Claude API error: {detail}"),
        (anthropic.APITimeoutError, "Claude took too long to answer."),
        (anthropic.APIConnectionError, "Can't reach Claude. Check the internet connection."),
        (anthropic.APIError, "Claude API error: {detail}"),
        (anthropic.AnthropicError, "Claude credentials problem: {detail}"),
    ):
        if isinstance(exc, kind):
            return message.format(detail=str(getattr(exc, "message", exc))[:200])
    if "authentication" in str(exc).lower():
        return "No API credential. Set ANTHROPIC_API_KEY, run `ant auth login`, or install Claude Code."
    return f"Claude request failed: {type(exc).__name__}: {str(exc)[:200]}"
