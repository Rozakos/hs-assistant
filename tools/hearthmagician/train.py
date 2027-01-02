"""Keep training Mira's network in rounds, continuing from the last saved round.

Run it inside a HearthMagician checkout:  python train.py RECIPE.yaml [--yield-to Hearthstone.exe]

It runs at low priority, so other programs go first. With --yield-to it also waits while that game is open and
stops the trainer when the game starts. Only the round in progress is lost. Create a file called STOP next to
the recipe's output folder to end it.
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path.cwd()


def last_round(folder: Path) -> int:
    """The newest round with both its network and its training state saved."""
    done = [int(f.name[5:9]) for f in folder.glob("iter-????.state.pt") if (folder / f"{f.name[:9]}.pt").is_file()]
    return max(done, default=0)


def command(cfg: dict, options, out: Path) -> list[str] | None:
    """The trainer command for the rounds still to do, or None when all are done."""
    ppo = dict(cfg["ppo"])
    end = ppo["start_iter"] + ppo["iterations"] - 1
    last = last_round(out)
    if last >= end:
        return None
    if last:
        ppo["iterations"] = end - last
    start = ["--resume", str(out / f"iter-{last:04d}.pt")] if last else ["--init", str(ROOT / cfg["init"])]
    decks = ROOT / "exp/decks/ladder-3722" / cfg["decks"] / "decks.json"
    return [sys.executable, str(ROOT / "exp/train_autostone.py"), "ppo", *options(ppo), *start,
            "--out", str(out), "--device", cfg["device"], "--decks", str(decks)]


def running(name: str) -> bool:
    if not name or sys.platform != "win32":
        return False
    found = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {name}", "/NH"], capture_output=True, text=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
    return name.lower() in found.stdout.lower()


def end_tree(process: subprocess.Popen) -> None:
    if sys.platform == "win32":  # the trainer has helper processes of its own
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
    else:
        process.terminate()
    process.wait()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recipe", type=Path)
    parser.add_argument("--yield-to", default="", help="Program that has priority, e.g. Hearthstone.exe")
    args = parser.parse_args()
    sys.path.insert(0, str(ROOT / "training"))
    from run import options
    import yaml

    cfg = yaml.safe_load(args.recipe.read_text(encoding="utf-8"))
    out = ROOT / cfg["out"] / "ppo"
    out.mkdir(parents=True, exist_ok=True)
    stop = out.parent.parent / "STOP"
    env = {**os.environ, "AUTOSTONE_PREPACK": "cpu", "AUTOSTONE_PREPACK_WORKERS": "1", "OMP_NUM_THREADS": "2",
           "MKL_NUM_THREADS": "2"}
    low = subprocess.BELOW_NORMAL_PRIORITY_CLASS if sys.platform == "win32" else 0
    failed = 0
    while not stop.exists():
        if running(args.yield_to):
            print(time.strftime("%H:%M"), "waiting,", args.yield_to, "is open", flush=True)
            while running(args.yield_to) and not stop.exists():
                time.sleep(30)
            continue
        before = last_round(out)
        todo = command(cfg, options, out)
        if todo is None:
            print("All rounds are done:", out)
            return 0
        print(time.strftime("%H:%M"), "training from round", before or cfg["ppo"]["start_iter"] - 1, flush=True)
        process = subprocess.Popen(todo, cwd=ROOT, env=env, creationflags=low)
        while process.poll() is None:
            if stop.exists() or running(args.yield_to):
                end_tree(process)
                break
            time.sleep(5)
        else:
            if process.returncode:
                failed = 0 if last_round(out) > before else failed + 1
                print("The trainer stopped with code", process.returncode, flush=True)
                if failed == 2:
                    print("Two failures without a finished round. Giving up.")
                    return 1
                time.sleep(20)
    print("Stopped. Saved up to round", last_round(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
