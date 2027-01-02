import importlib.util
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("mira_train", Path(__file__).parents[1] / "tools/hearthmagician/train.py")
train = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(train)
CFG = {"ppo": {"start_iter": 1302, "iterations": 10}, "init": "weights/a.pt", "decks": "mine", "device": "cuda"}


def flags(ppo):
    return [f"--iterations={ppo['iterations']}"]


def test_first_start_uses_the_published_network(tmp_path):
    found = train.command(CFG, flags, tmp_path)
    assert "--init" in found and "--resume" not in found and "--iterations=10" in found


def test_continues_after_the_last_whole_round(tmp_path):
    for name in ("iter-1303.pt", "iter-1303.state.pt", "iter-1304.pt"):  # 1304 was cut off before its state
        (tmp_path / name).touch()
    found = train.command(CFG, flags, tmp_path)
    assert found[found.index("--resume") + 1].endswith("iter-1303.pt") and "--iterations=8" in found


def test_ends_when_all_rounds_are_done(tmp_path):
    for name in ("iter-1311.pt", "iter-1311.state.pt"):
        (tmp_path / name).touch()
    assert train.command(CFG, flags, tmp_path) is None
