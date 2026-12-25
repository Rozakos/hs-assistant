"""Write the current game state to disk as plain text.

Coach mode (`--no-api`) uses this instead of calling Claude: the tracker does
all the work, dumps exactly what it would have sent, and a human reads it and
calls the play. It doubles as the debugging view -- if a suggestion ever looks
wrong, state/current.txt shows precisely what the model was told.
"""

from __future__ import annotations

import os
import time
from datetime import datetime
from pathlib import Path

from .advisor import describe_deck, describe_state
from .config import STATE_DIR
from .decks import TrackedDeck
from .gamestate import GameState
from .matchup import Matchup

CURRENT_PATH = STATE_DIR / "current.txt"
HISTORY_PATH = STATE_DIR / "session.log"
MAX_HISTORY_BYTES = 1_000_000
"""session.log is moved to session.log.1 past this; one old copy is kept."""


def atomic_write(path: Path, text: str) -> None:
    """Replace a file in one step, so a reader never sees half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    for _ in range(3):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # Windows: a reader has the target open
            time.sleep(0.01)
    path.write_text(text, encoding="utf-8")
    tmp.unlink(missing_ok=True)


def _rotate_history() -> None:
    try:
        if HISTORY_PATH.stat().st_size >= MAX_HISTORY_BYTES:
            os.replace(HISTORY_PATH, HISTORY_PATH.with_name(HISTORY_PATH.name + ".1"))
    except OSError:
        pass  # missing, or open elsewhere: try again next write


def signature(state: GameState) -> tuple:
    """Cheap fingerprint of everything worth re-rendering for."""
    me, them = state.local_player_id, state.opponent_player_id
    return (
        state.turn,
        state.step,          # so the mulligan phase registers as a change
        state.in_mulligan,
        state.is_local_turn(),
        state.mana(me),
        state.hero_health(me),
        state.hero_health(them),
        state.hand_size(me),
        state.hand_size(them),
        len(state.board(me)),
        len(state.board(them)),
        tuple(sorted(m.card_id for m in state.board(me))),
        tuple(sorted(m.card_id for m in state.board(them))),
        state.deck_count(me),
        state.game_over,
    )


def render(state: GameState, deck: TrackedDeck | None, matchup: Matchup) -> str:
    drawn = state.drawn_from_deck(state.local_player_id)
    stamp = datetime.now().strftime("%H:%M:%S")
    return "\n".join(
        [
            f"=== hs-assistant snapshot @ {stamp} ===",
            "",
            describe_state(state, matchup),
            "",
            "--- your deck ---",
            describe_deck(deck, drawn),
            "",
        ]
    )


def write(state: GameState, deck: TrackedDeck | None, matchup: Matchup) -> Path:
    """Overwrite current.txt and append to session.log."""
    text = render(state, deck, matchup)
    atomic_write(CURRENT_PATH, text)
    _rotate_history()
    with HISTORY_PATH.open("a", encoding="utf-8") as handle:
        handle.write(text + "\n")
    return CURRENT_PATH
