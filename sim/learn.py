"""Self-play training.

The agent evaluates **afterstates**: for each legal action it applies the action
to a copy of the game and scores the resulting position. The best-scoring
afterstate wins. This sidesteps the awkward part of card games -- the action
space changes shape every turn, so a fixed-width policy head does not fit --
and it is the same trick TD-Gammon used.

The target is the final game result seen from the acting player: 1 for a win,
0 for a loss. Monte Carlo rather than TD, because games here are short and
finish cleanly, so the unbiased return is worth more than the lower variance.

    python -m sim.learn --iterations 20 --games 400
"""

from __future__ import annotations

import argparse
import os
import random
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from .agents import GreedyAgent, RandomAgent
from .arena import DECKS
from .cards import CARDS
from .features import N_FEATURES, encode
from .game import END_TURN, Game

MODEL_PATH = Path("data/sim_value.npz")
ACTION_LIMIT = 400
"""Actions per game before it is abandoned. A policy that never ends its turn
is a bug, and it should surface as a discarded game rather than a hang."""


class LinearValue:
    """V(s) as a logistic on a linear combination of features.

    Deliberately the simplest thing that can learn: it trains in seconds, it
    cannot overfit 39 features to thousands of games, and it gives an honest
    baseline. If a network cannot beat this, the network is wrong, not the
    features.
    """

    def __init__(self, weights: np.ndarray | None = None):
        self.w = np.zeros(N_FEATURES, dtype=np.float32) if weights is None else weights

    def predict(self, x: np.ndarray) -> np.ndarray:
        return 1.0 / (1.0 + np.exp(-np.clip(x @ self.w, -30, 30)))

    def fit(self, X: np.ndarray, y: np.ndarray, epochs: int = 12,
            lr: float = 0.5, weight_decay: float = 1e-4) -> float:
        n = len(X)
        for _ in range(epochs):
            order = np.random.permutation(n)
            for start in range(0, n, 256):
                batch = order[start:start + 256]
                xb, yb = X[batch], y[batch]
                pred = self.predict(xb)
                grad = xb.T @ (pred - yb) / len(batch) + weight_decay * self.w
                self.w -= lr * grad
        return float(np.mean((self.predict(X) - y) ** 2))

    def save(self, path: Path = MODEL_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        np.savez(path, w=self.w)

    @classmethod
    def load(cls, path: Path = MODEL_PATH) -> "LinearValue":
        return cls(np.load(path)["w"]) if path.exists() else cls()


class ValueAgent:
    """Greedy over afterstates, with epsilon-greedy exploration."""

    name = "value"

    def __init__(self, weights: np.ndarray, epsilon: float = 0.0,
                 seed: int | None = None):
        self.model = LinearValue(weights)
        self.epsilon = epsilon
        self.rng = random.Random(seed)

    def act(self, game: Game):
        actions = game.legal_actions()
        if len(actions) == 1:
            return actions[0]
        if self.epsilon and self.rng.random() < self.epsilon:
            return self.rng.choice(actions)

        me = game.current
        best, best_value = END_TURN, -1.0
        for action in actions:
            twin = game.clone()
            twin.step(action)
            if twin.winner == me:
                return action           # never pass up a win
            value = -1.0 if twin.winner is not None else float(
                self.model.predict(encode(twin, me)[None, :])[0]
            )
            if value > best_value:
                best, best_value = action, value
        return best


def _build(seed: int, deck_a: str, deck_b: str) -> Game:
    cards_a, class_a = DECKS[deck_a]
    cards_b, class_b = DECKS[deck_b]
    return Game(
        [CARDS[n] for n in cards_a],
        [CARDS[n] for n in cards_b],
        class_a=class_a, class_b=class_b,
        seed=seed,
    )


def _play_and_record(seed: int, weights: np.ndarray, epsilon: float,
                     deck_a: str = "void_dh", deck_b: str = "void_dh"):
    """One self-play game. Returns (features, outcomes) for both seats.

    One shared value function plays both sides. The features are written from
    the mover's perspective, so the same weights answer "is this good for me"
    regardless of which deck is holding them -- which is what lets a single
    model learn a real matchup rather than a mirror.
    """
    game = _build(seed, deck_a, deck_b)
    agents = [
        ValueAgent(weights, epsilon, seed * 2 + 1),
        ValueAgent(weights, epsilon, seed * 2 + 2),
    ]
    trace: list[tuple[np.ndarray, int]] = []

    for _ in range(ACTION_LIMIT):
        if game.over:
            break
        mover = game.current
        game.step(agents[mover].act(game))
        # Record the position *after* the move, labelled with who made it.
        trace.append((encode(game, mover), mover))

    if game.winner is None:
        return np.zeros((0, N_FEATURES), np.float32), np.zeros(0, np.float32)

    X = np.stack([f for f, _ in trace])
    y = np.asarray([1.0 if m == game.winner else 0.0 for _, m in trace], np.float32)
    return X, y


def _worker(args):
    start, count, weights, epsilon, deck_a, deck_b = args
    parts = [_play_and_record(start + i, weights, epsilon, deck_a, deck_b)
             for i in range(count)]
    parts = [(X, y) for X, y in parts if len(X)]
    if not parts:
        return np.zeros((0, N_FEATURES), np.float32), np.zeros(0, np.float32)
    return np.concatenate([X for X, _ in parts]), np.concatenate([y for _, y in parts])


def generate(games: int, weights: np.ndarray, epsilon: float,
             workers: int, base_seed: int, deck_a: str, deck_b: str):
    if workers <= 1:
        return _worker((base_seed, games, weights, epsilon, deck_a, deck_b))
    per = games // workers
    slices = [
        (base_seed + w * per, per + (games % workers if w == workers - 1 else 0),
         weights, epsilon, deck_a, deck_b)
        for w in range(workers)
    ]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        parts = [p for p in pool.map(_worker, slices) if len(p[0])]
    return np.concatenate([X for X, _ in parts]), np.concatenate([y for _, y in parts])


def _duel(seed: int, weights: np.ndarray, opponent: str,
          deck_a: str = "void_dh", deck_b: str = "void_dh") -> int | None:
    """One evaluation game: the model as player A against a scripted agent."""
    game = _build(seed, deck_a, deck_b)
    other = {"greedy": GreedyAgent, "random": RandomAgent}[opponent](seed + 7)
    agents = [ValueAgent(weights, 0.0, seed), other]
    for _ in range(ACTION_LIMIT):
        if game.over:
            break
        game.step(agents[game.current].act(game))
    return game.winner


def _duel_slice(args) -> tuple[int, int]:
    start, count, weights, opponent, deck_a, deck_b = args
    wins = decided = 0
    for i in range(count):
        winner = _duel(start + i, weights, opponent, deck_a, deck_b)
        if winner is not None:
            decided += 1
            wins += (winner == 0)
    return wins, decided


def _mirror_slice(args) -> tuple[int, int]:
    start, count, weights, deck_a, deck_b = args
    wins = decided = 0
    for i in range(count):
        seed = start + i
        game = _build(seed, deck_a, deck_b)
        agents = [ValueAgent(weights, 0.0, seed * 3 + 1),
                  ValueAgent(weights, 0.0, seed * 3 + 2)]
        for _ in range(ACTION_LIMIT):
            if game.over:
                break
            game.step(agents[game.current].act(game))
        if game.winner is not None:
            decided += 1
            wins += (game.winner == 0)
    return wins, decided


def head_to_head(weights: np.ndarray, games: int, workers: int,
                 deck_a: str, deck_b: str, base_seed: int = 7_000_000) -> tuple[int, int]:
    """Both seats played by the trained model.

    The only honest read on a matchup. Measuring against Greedy says more about
    Greedy than about the decks -- it scores trades above face damage, so it
    runs an aggro deck like a midrange one and loses matchups it should win.
    """
    workers = max(workers, 1)
    per = max(1, games // workers)
    slices = [(base_seed + w * per, per, weights, deck_a, deck_b)
              for w in range(workers)]
    wins = decided = 0
    if workers <= 1:
        return _mirror_slice(slices[0])
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for w, d in pool.map(_mirror_slice, slices):
            wins += w
            decided += d
    return wins, decided


def evaluate(weights: np.ndarray, games: int, opponent: str,
             workers: int, base_seed: int = 900_000,
             deck_a: str = "void_dh", deck_b: str = "void_dh") -> float:
    workers = max(workers, 1)
    per = max(1, games // workers)
    slices = [
        (base_seed + w * per,
         per + (games - per * workers if w == workers - 1 else 0),
         weights, opponent, deck_a, deck_b)
        for w in range(workers)
    ]
    wins = decided = 0
    if workers <= 1:
        wins, decided = _duel_slice(slices[0])
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            for w, d in pool.map(_duel_slice, slices):
                wins += w
                decided += d
    return wins / decided if decided else 0.0


def main() -> int:
    parser = argparse.ArgumentParser(description="Train a value function by self-play")
    parser.add_argument("--iterations", type=int, default=15)
    parser.add_argument("--games", type=int, default=300, help="self-play games per iteration")
    parser.add_argument("--eval-games", type=int, default=200)
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--epsilon", type=float, default=0.15)
    parser.add_argument("--fresh", action="store_true", help="ignore any saved model")
    parser.add_argument("--deck-a", default="void_dh", choices=sorted(DECKS))
    parser.add_argument("--deck-b", default="void_dh", choices=sorted(DECKS))
    args = parser.parse_args()

    model = LinearValue() if args.fresh else LinearValue.load()
    print(f"training {args.deck_a} vs {args.deck_b} on {args.workers} workers, "
          f"{args.games} games/iteration\n")
    print(f"{'iter':>4} {'samples':>8} {'loss':>7} {'vs greedy':>10} {'vs random':>10} {'sec':>6}")

    seed = 0
    history: list[float] = []
    for it in range(1, args.iterations + 1):
        started = time.perf_counter()
        # Anneal exploration: wide early, sharp once the model is worth trusting.
        epsilon = args.epsilon * max(0.15, 1.0 - it / args.iterations)
        X, y = generate(args.games, model.w, epsilon, args.workers, seed,
                        args.deck_a, args.deck_b)
        seed += args.games
        if len(X) == 0:
            print(f"{it:>4}  no completed games -- check the action limit")
            continue

        loss = model.fit(X, y)
        vs_greedy = evaluate(model.w, args.eval_games, "greedy", args.workers,
                             deck_a=args.deck_a, deck_b=args.deck_b)
        vs_random = evaluate(model.w, args.eval_games, "random", args.workers,
                             deck_a=args.deck_a, deck_b=args.deck_b)
        history.append(vs_greedy)
        elapsed = time.perf_counter() - started
        print(f"{it:>4} {len(X):>8,} {loss:>7.4f} {vs_greedy:>9.1%} {vs_random:>9.1%} {elapsed:>6.1f}")

    model.save()
    print(f"\nsaved {MODEL_PATH}")
    if history:
        print(f"vs greedy: {history[0]:.1%} -> {history[-1]:.1%} (best {max(history):.1%})")

    if args.deck_a != args.deck_b:
        wins, decided = head_to_head(
            model.w, args.eval_games, args.workers, args.deck_a, args.deck_b
        )
        if decided:
            print(f"\nboth seats played by the model ({decided} games):")
            print(f"  {args.deck_a}: {wins / decided:.1%}   "
                  f"{args.deck_b}: {1 - wins / decided:.1%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
