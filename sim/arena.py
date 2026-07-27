"""Run many games, in parallel, and report who won.

This is the training substrate: the engine is pure Python and single-threaded,
so throughput comes from forking one process per core and giving each a
disjoint slice of the seed space. Seeds are explicit rather than inherited, so
a run is reproducible no matter how many workers it used.

    python -m sim.arena --games 2000
    python -m sim.arena --games 20000 --workers 8 --a greedy --b random
"""

from __future__ import annotations

import argparse
import os
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass

from .agents import GreedyAgent, RandomAgent
from .cards import CARDS, FACE_HUNTER, VOID_DEMON_HUNTER
from .game import Game

TURN_LIMIT = 120
"""Hard cap on actions per game. A policy that never ends its turn would
otherwise loop forever, and during training that is a bug you want surfaced as
a draw rather than a hang."""

AGENTS = {"random": RandomAgent, "greedy": GreedyAgent}

DECKS = {
    "void_dh": (VOID_DEMON_HUNTER, "DEMONHUNTER"),
    "face_hunter": (FACE_HUNTER, "HUNTER"),
}


@dataclass
class Tally:
    games: int = 0
    wins_a: int = 0
    wins_b: int = 0
    draws: int = 0
    turns: int = 0

    def merge(self, other: "Tally") -> "Tally":
        return Tally(
            self.games + other.games,
            self.wins_a + other.wins_a,
            self.wins_b + other.wins_b,
            self.draws + other.draws,
            self.turns + other.turns,
        )

    @property
    def win_rate_a(self) -> float:
        decided = self.wins_a + self.wins_b
        return self.wins_a / decided if decided else 0.0


def play_one(seed: int, agent_a: str, agent_b: str,
             deck_a: str, deck_b: str) -> tuple[int | None, int]:
    """Play a single game. Returns (winner index or None, turns played)."""
    cards_a, class_a = DECKS[deck_a]
    cards_b, class_b = DECKS[deck_b]
    game = Game(
        [CARDS[n] for n in cards_a],
        [CARDS[n] for n in cards_b],
        class_a=class_a,
        class_b=class_b,
        seed=seed,
    )
    agents = [AGENTS[agent_a](seed * 2 + 1), AGENTS[agent_b](seed * 2 + 2)]

    for _ in range(TURN_LIMIT * 40):
        if game.over or game.turn > TURN_LIMIT:
            break
        game.step(agents[game.current].act(game))

    return game.winner, game.turn


def _run_slice(args) -> Tally:
    start, count, agent_a, agent_b, deck_a, deck_b = args
    tally = Tally()
    for seed in range(start, start + count):
        winner, turns = play_one(seed, agent_a, agent_b, deck_a, deck_b)
        tally.games += 1
        tally.turns += turns
        if winner == 0:
            tally.wins_a += 1
        elif winner == 1:
            tally.wins_b += 1
        else:
            tally.draws += 1
    return tally


def run(games: int, workers: int, agent_a: str, agent_b: str,
        deck_a: str, deck_b: str, base_seed: int = 0) -> Tally:
    if workers <= 1:
        return _run_slice((base_seed, games, agent_a, agent_b, deck_a, deck_b))

    per = games // workers
    slices = []
    for w in range(workers):
        count = per + (games % workers if w == workers - 1 else 0)
        slices.append(
            (base_seed + w * per, count, agent_a, agent_b, deck_a, deck_b)
        )

    total = Tally()
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for tally in pool.map(_run_slice, slices):
            total = total.merge(tally)
    return total


def main() -> int:
    parser = argparse.ArgumentParser(description="Run simulated games")
    parser.add_argument("--games", type=int, default=1000)
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--a", default="greedy", choices=sorted(AGENTS))
    parser.add_argument("--b", default="greedy", choices=sorted(AGENTS))
    parser.add_argument("--deck-a", default="void_dh", choices=sorted(DECKS))
    parser.add_argument("--deck-b", default="face_hunter", choices=sorted(DECKS))
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()

    started = time.perf_counter()
    tally = run(args.games, args.workers, args.a, args.b,
                args.deck_a, args.deck_b, args.seed)
    elapsed = time.perf_counter() - started

    print(f"{tally.games:,} games in {elapsed:.2f}s "
          f"({tally.games / elapsed:,.0f} games/sec, {args.workers} workers)")
    print(f"  A ({args.a}, {args.deck_a}) : {tally.wins_a:,}")
    print(f"  B ({args.b}, {args.deck_b}) : {tally.wins_b:,}")
    print(f"  draws / unfinished       : {tally.draws:,}")
    print(f"  A win rate               : {tally.win_rate_a:.1%}")
    print(f"  mean turns               : {tally.turns / max(tally.games, 1):.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
