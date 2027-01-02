"""Run the real network and Legend search over the newest Hearthstone logs.

    .venv\\Scripts\\python tools\\replay_mira.py [positions to search, default 25] [cpu|gpu]

Reads the logs only. Shows why positions are skipped, what fails and how long it takes.
"""

import statistics
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hs_assistant import cards, mira  # noqa: E402
from hs_assistant.config import Config  # noqa: E402
from hs_assistant.decks import DeckWatcher  # noqa: E402
from hs_assistant.gamestate import GameState  # noqa: E402
from hs_assistant.logreader import newest_session_dir  # noqa: E402
from hs_assistant.powerlog import PowerLogParser  # noqa: E402


def decisions(folder, db):
    """Every different position in which the game offered a move."""
    def read(name):
        return [(line[2:18], name, line) for line in
                (folder / name).read_text("utf-8", "replace").splitlines() if line[:2] in ("D ", "I ", "W ")]

    state, parser, watcher, last = GameState(db), PowerLogParser(), DeckWatcher(db), None
    for _, name, line in sorted(read("Power.log") + read("Decks.log"), key=lambda row: row[0]):
        if name == "Decks.log":
            watcher.feed(line)
            continue
        for event in parser.feed(line):
            state.apply(event)
            if not (state.in_game and (state.options or state.choice)):
                continue
            found = mira.decision(state, watcher.deck)
            if found is not None and found != last:
                last = found
                yield state.turn, found


def main():
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 25
    config = Config.load()
    folder = newest_session_dir(config.logs_dir)
    found = list(decisions(folder, cards.load()))
    policy = mira.Policy(Path(config.hearthmagician_dir), sys.argv[2] if len(sys.argv) > 2 else config.mira_device)
    times, picks = [], []
    for _, request in found:
        start = time.perf_counter()
        picks.append(policy.judge(request).index)
        times.append(time.perf_counter() - start)
    print(f"{len(found)} positions on the {policy.device}, network median {statistics.median(times)*1000:.0f} ms, worst {max(times)*1000:.0f} ms")
    search = [(turn, r, p) for (turn, r), p in zip(found, picks) if r.search]
    print(f"{len(search)} of them can be searched")
    search = search[::max(1, len(search) // limit)][:limit]
    results, times = Counter(), []
    with policy.search_server() as worker:
        for turn, request, pick in search:
            start = time.perf_counter()
            try:
                move = worker.choose(request)
                result = f"skipped: {worker.missing}" if move is None else \
                    "same move as the network" if move["index"] == pick else "another move"
            except Exception as exc:  # the list of failures is the point of this tool
                result = f"FAILED {str(exc).strip().splitlines()[0][:150]}"
            times.append(time.perf_counter() - start)
            results[result] += 1
            print(f"turn {turn}: {len(request.steps)} moves, {times[-1]:.1f} s, {result}", flush=True)
    for result, count in results.most_common():
        print(f"{count:3} {result}")
    if len(times) > 1:
        print(f"search median {statistics.median(times[1:]):.1f} s, worst {max(times[1:]):.1f} s")


if __name__ == "__main__":
    main()
