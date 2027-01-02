"""A turn plan: an ordered list of concrete actions, rendered as UI.

Prose advice makes you parse a paragraph while a timer runs. A plan is a list
of steps the overlay can draw with card art and arrows, so the turn reads at a
glance: play this, swing that into this, end.

The plan lives in state/plan.json so it works in coach mode too -- anything
that can write that file (the API advisor, or a human) drives the UI.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from pathlib import Path

from .config import STATE_DIR

PLAN_PATH = STATE_DIR / "plan.json"

# What the model is asked to emit. Kept flat on purpose: every field is either
# a short string or absent, so a partial/truncated response still renders.
PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {
            "type": "string",
            "description": "The whole turn in one imperative line.",
        },
        "steps": {
            "type": "array",
            "description": "Actions in the exact order to click them.",
            "items": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": (
                            "During the mulligan use only keep/toss, one step "
                            "per card offered. Otherwise use the play actions."
                        ),
                        "enum": [
                            "keep",
                            "toss",
                            "play",
                            "attack",
                            "hero_power",
                            "equip",
                            "end_turn",
                        ],
                    },
                    "card": {"type": "string", "description": "Card or minion acting."},
                    "target": {
                        "type": "string",
                        "description": "Target, or 'face'. Empty if none.",
                    },
                    "note": {"type": "string", "description": "Six words max."},
                },
                "required": ["action", "card", "target", "note"],
                "additionalProperties": False,
            },
        },
        "watch_for": {
            "type": "array",
            "description": "Opponent cards this line plays around.",
            "items": {"type": "string"},
        },
        "mana_spent": {"type": "integer"},
        "for_turn": {
            "type": "integer",
            "description": "The turn number this line was computed for.",
        },
        "provisional": {
            "type": "boolean",
            "description": (
                "True when written during the opponent's turn, before their "
                "plays and your draw are known. Such a plan is a draft."
            ),
        },
    },
    "required": ["summary", "steps", "watch_for", "mana_spent", "for_turn", "provisional"],
    "additionalProperties": False,
}

ACTION_VERBS = {
    "keep": "KEEP",
    "toss": "TOSS",
    "play": "Play",
    "attack": "Attack",
    "hero_power": "Hero Power",
    "equip": "Equip",
    "pick": "Pick",
    "end_turn": "End turn",
}

MULLIGAN_ACTIONS = {"keep", "toss"}


@dataclass
class Step:
    action: str = "play"
    card: str = ""
    target: str = ""
    note: str = ""

    def label(self) -> str:
        verb = ACTION_VERBS.get(self.action, self.action.title())
        if self.action == "end_turn":
            return "End turn"
        if self.action in MULLIGAN_ACTIONS:
            return f"{verb}   {self.card}"
        if self.action == "attack" and self.target:
            return f"{self.card}  →  {self.target}"
        if self.target:
            return f"{verb} {self.card}  →  {self.target}"
        return f"{verb} {self.card}"

    @property
    def badge_style(self) -> str:
        """How the overlay should colour this step's number badge."""
        if self.action == "keep":
            return "good"
        if self.action == "toss":
            return "bad"
        return "normal"


@dataclass
class Plan:
    summary: str = ""
    steps: list[Step] = field(default_factory=list)
    watch_for: list[str] = field(default_factory=list)
    mana_spent: int = 0
    for_turn: int = 0
    """Turn this line was computed for. 0 = unknown (legacy plans)."""
    provisional: bool = False
    """Written during the opponent's turn, so it predates their plays and your
    draw. Shown as a draft until recomputed against the real board."""
    source: str = "claude"
    """Who wrote it: local (built-in planner) | claude."""
    lethal: bool = False
    more: bool = False
    """The turn goes on after these steps, with a card not in hand yet."""
    others: list[tuple[str, float]] = field(default_factory=list)
    """Other first moves and what they change in the chance to win."""
    choices: list[tuple[str, str, float]] = field(default_factory=list)
    """Every card of a "pick one": name, what comes with it, how much Mira prefers it."""
    replies: list[tuple[str, float]] = field(default_factory=list)
    """Cards the opponent may answer with and how often that came up."""
    reply_damage: float = 0
    """Damage to your hero in those answers, on average."""

    @property
    def is_empty(self) -> bool:
        return not self.steps and not self.summary

    def status_for(self, current_turn: int, is_your_turn: bool) -> str:
        """How much this plan can still be trusted: fresh | draft | stale.

        A draft was written ahead of time and hasn't been checked against the
        real board yet. A stale plan was computed for a turn that has passed --
        the board it assumed is gone.
        """
        if self.for_turn and current_turn > self.for_turn:
            return "stale"
        if self.provisional and is_your_turn:
            return "draft"
        if self.provisional:
            return "draft"
        return "fresh"

    @classmethod
    def from_dict(cls, data: dict) -> "Plan":
        steps = [
            Step(
                action=s.get("action", "play"),
                card=s.get("card", ""),
                target=s.get("target", ""),
                note=s.get("note", ""),
            )
            for s in data.get("steps", [])
            if isinstance(s, dict)
        ]
        return cls(
            summary=data.get("summary", ""),
            steps=steps,
            watch_for=[w for w in data.get("watch_for", []) if isinstance(w, str)],
            mana_spent=int(data.get("mana_spent") or 0),
            for_turn=int(data.get("for_turn") or 0),
            provisional=bool(data.get("provisional")),
            source=str(data.get("source") or "claude"),
            lethal=bool(data.get("lethal")),
        )

    def write(self, path: Path | None = None) -> Path:
        target = path or PLAN_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        return target


def load(path: Path | None = None) -> Plan | None:
    target = path or PLAN_PATH
    if not target.exists():
        return None
    try:
        return Plan.from_dict(json.loads(target.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return None
