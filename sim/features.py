"""Encode a position as a fixed-length vector.

Always written from the perspective of one player, so the same weights serve
both seats: the network learns "is this good for me", not "is this good for the
Demon Hunter". Every feature is scaled to roughly [0, 1] because a linear model
trained by gradient descent is badly behaved when one input ranges over 0..30
and another over 0..1.

Aggregates rather than per-card one-hots. A one-hot over the card pool would be
far more expressive, but it also multiplies the parameter count by the pool
size and needs vastly more games to fit. Aggregates first -- upgrade when the
aggregate model plateaus, not before.
"""

from __future__ import annotations

import numpy as np

from .game import Game, Player

FEATURE_NAMES = [
    "my_health", "my_armor", "opp_health", "opp_armor",
    "health_lead",
    "my_mana", "my_crystals", "turn",
    "my_hand", "opp_hand", "my_deck", "opp_deck",
    "my_board_count", "opp_board_count", "board_count_lead",
    "my_attack", "opp_attack", "attack_lead",
    "my_board_health", "opp_board_health",
    "my_taunts", "opp_taunts",
    "my_dormant", "opp_dormant",
    "my_ready_attack", "opp_ready_attack",
    "my_weapon_attack", "my_weapon_durability",
    "my_divine_shields", "opp_divine_shields",
    "my_lifesteal", "opp_lifesteal",
    "my_playable_cards", "my_hand_cost",
    "my_fatigue", "opp_fatigue",
    "opp_lethal_next", "i_can_kill_now",
    "bias",
]
N_FEATURES = len(FEATURE_NAMES)


def _side(player: Player) -> dict:
    board = player.board
    live = [m for m in board if not m.dormant]
    return {
        "count": len(board),
        "attack": sum(m.attack for m in live),
        "health": sum(m.health for m in live),
        "taunts": sum(1 for m in live if m.taunt),
        "dormant": sum(1 for m in board if m.dormant),
        "ready": sum(m.attack for m in live if m.can_attack),
        "shields": sum(1 for m in live if m.divine_shield),
        "lifesteal": sum(1 for m in live if m.lifesteal),
    }


def encode(game: Game, perspective: int) -> np.ndarray:
    me = game.players[perspective]
    opp = game.players[1 - perspective]
    mine, theirs = _side(me), _side(opp)

    my_hp = me.hero.health + me.armor
    opp_hp = opp.hero.health + opp.armor

    # Reach checks, because the value of a position is dominated by whether
    # somebody dies next. These are cheap approximations, not the exact solver.
    opp_swing = theirs["ready"] + (opp.hero_attack if opp.can_hero_attack else 0)
    my_swing = mine["ready"] + (me.hero_attack if me.can_hero_attack else 0)

    values = [
        my_hp / 30.0, me.armor / 10.0, opp_hp / 30.0, opp.armor / 10.0,
        (my_hp - opp_hp) / 30.0,
        me.mana / 10.0, me.crystals / 10.0, min(game.turn, 40) / 40.0,
        len(me.hand) / 10.0, len(opp.hand) / 10.0,
        len(me.deck) / 30.0, len(opp.deck) / 30.0,
        mine["count"] / 7.0, theirs["count"] / 7.0,
        (mine["count"] - theirs["count"]) / 7.0,
        mine["attack"] / 20.0, theirs["attack"] / 20.0,
        (mine["attack"] - theirs["attack"]) / 20.0,
        mine["health"] / 25.0, theirs["health"] / 25.0,
        mine["taunts"] / 3.0, theirs["taunts"] / 3.0,
        mine["dormant"] / 3.0, theirs["dormant"] / 3.0,
        mine["ready"] / 20.0, theirs["ready"] / 20.0,
        (me.weapon.attack if me.weapon else 0) / 5.0,
        (me.weapon.durability if me.weapon else 0) / 3.0,
        mine["shields"] / 3.0, theirs["shields"] / 3.0,
        mine["lifesteal"] / 3.0, theirs["lifesteal"] / 3.0,
        sum(1 for c in me.hand if c.cost <= me.mana) / 10.0,
        sum(c.cost for c in me.hand) / 40.0,
        me.fatigue / 10.0, opp.fatigue / 10.0,
        1.0 if opp_swing >= my_hp else 0.0,
        1.0 if my_swing >= opp_hp else 0.0,
        1.0,
    ]
    return np.asarray(values, dtype=np.float32)


def encode_batch(games, perspectives) -> np.ndarray:
    return np.stack([encode(g, p) for g, p in zip(games, perspectives)])
