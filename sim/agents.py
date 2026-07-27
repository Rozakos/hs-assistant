"""Policies that pick an action given a game state.

Every agent takes the same shape -- `act(game) -> Action` -- so a learned
policy can be dropped in beside the scripted ones and measured against them
without changing the arena. Random and Greedy are the baselines: a network that
cannot beat Greedy has not learned anything.
"""

from __future__ import annotations

import random

from .game import Action, END_TURN, Game


class RandomAgent:
    """Uniform over legal actions. The floor -- anything must beat this."""

    name = "random"

    def __init__(self, seed: int | None = None):
        self.rng = random.Random(seed)

    def act(self, game: Game) -> Action:
        return self.rng.choice(game.legal_actions())


class GreedyAgent:
    """One-ply search on a hand-written score.

    No lookahead beyond the immediate result of a single action, which is
    exactly the weakness a trained agent should exploit: it will happily trade
    a 5/5 into a 1/1 to clear a board it did not need to clear.
    """

    name = "greedy"

    def __init__(self, seed: int | None = None):
        self.rng = random.Random(seed)

    def act(self, game: Game) -> Action:
        actions = game.legal_actions()
        best, best_score = END_TURN, float("-inf")
        for action in actions:
            score = self._score(game, action)
            if score > best_score:
                best, best_score = action, score
        return best

    def _score(self, game: Game, action: Action) -> float:
        player = game.active
        enemy = game.opponent_of(player)

        if action.kind == "end":
            # Only worth taking when nothing else scores, so keep it lowest.
            return -1.0

        if action.kind == "attack":
            attacker_atk = (
                player.hero_attack if action.index == -1
                else player.board[action.index].attack
            )
            if action.target == -1:
                # Face damage is worth more the closer it is to lethal.
                lethal = attacker_atk >= enemy.hero.health + enemy.armor
                return 100.0 if lethal else 2.0 * attacker_atk
            if action.target >= len(enemy.board):
                return -1.0
            defender = enemy.board[action.target]
            kills = attacker_atk >= defender.health
            survives = (
                action.index == -1
                or defender.attack < player.board[action.index].health
            )
            return 3.0 * (defender.attack + defender.health) * kills + 2.0 * survives

        if action.kind == "hero_power":
            return 1.5

        card = player.hand[action.index]
        # Spend mana; prefer bigger plays, and prefer removal that kills.
        score = 1.0 + card.cost
        if action.target >= 0 and not action.friendly_target:
            if action.target < len(enemy.board):
                score += 2.0
        elif action.friendly_target:
            score -= 5.0  # damaging your own board is almost never right
        return score
