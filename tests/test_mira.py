"""Mira's board conversion and the long-lived search worker (with a fake one)."""

import sys
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from hs_assistant import geometry, mira
from hs_assistant.powerlog import PowerLogParser
from test_core import Game, steps

# Behaves as the card named in request["Turn"] says.
FAKE = r'''
import json, sys, time
for line in sys.stdin:
    request = json.loads(line)
    mode, ident = request["Turn"], request["Id"]
    def say(**reply):
        print("COACH " + json.dumps(reply), flush=True)
    if mode == "hang":
        time.sleep(60)
    if mode == "crash":
        print("boom: no such card", flush=True)
        sys.exit(1)
    if mode == "old":
        print("COACH null", flush=True)
        continue
    if mode == "stale":
        say(id=ident - 1, index=0, mode="search")
    if mode == "error":
        say(id=ident, error="bad board")
    elif mode == "skip":
        say(id=ident, index=-1, position=-1, mode="skip")
    else:
        print("AUTOSTONE_DECKS {}", flush=True)
        say(id=ident, index=1, position=-1, mode="search")
'''


def request(mode):
    return SimpleNamespace(search={"Turn": mode}, steps=[None, None])


@pytest.fixture
def worker(tmp_path):
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE)
    made = mira.SearchWorker([sys.executable, str(script)], tmp_path)
    yield made
    made.close()


def test_worker_stays_warm_and_skips_an_earlier_answer(worker):
    assert worker.choose(request("ok"))["index"] == 1
    first = worker.process.pid
    assert worker.choose(request("stale"))["index"] == 1
    assert worker.choose(request("skip")) is None
    assert worker.process.pid == first


@pytest.mark.parametrize("mode, error", [
    ("crash", "boom"), ("error", "bad board"), ("old", "out of date")])
def test_worker_is_replaced_after_a_failure(worker, mode, error):
    worker.choose(request("ok"))
    process = worker.process
    with pytest.raises(RuntimeError, match=error):
        worker.choose(request(mode))
    assert process.poll() is not None and worker.process is None
    assert worker.choose(request("ok"))["index"] == 1


def test_worker_timeout_kills_the_process(worker):
    worker.TIMEOUT = .3
    worker.choose(request("ok"))
    process = worker.process
    with pytest.raises(TimeoutError):
        worker.choose(request("hang"))
    assert process.poll() is not None and worker.process is None
    assert worker.choose(request("ok"))["index"] == 1


def test_kill_unblocks_a_search_and_nothing_restarts(worker):
    worker.choose(request("ok"))
    process = worker.process
    threading.Timer(.3, worker.kill).start()
    started = time.monotonic()
    with pytest.raises(RuntimeError):
        worker.choose(request("hang"))
    assert time.monotonic() - started < 5 and process.poll() is not None
    with pytest.raises(RuntimeError, match="closed"):
        worker.choose(request("ok"))


def wait_until(done):
    deadline = time.monotonic() + 10
    while not done():
        assert time.monotonic() < deadline
        time.sleep(.01)


def legend(tmp_path):
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE)
    servers, results = [], []

    @contextmanager
    def server():
        made = mira.SearchWorker([sys.executable, str(script)], tmp_path)
        servers.append("open")
        number = len(servers) - 1
        try:
            yield made
        finally:
            made.close()
            servers[number] = "closed"

    return mira.Legend(server, results.append), servers, results


def test_legend_answers_restarts_the_server_and_gives_up(tmp_path):
    runner, servers, results = legend(tmp_path)
    runner.submit(1, 1, request("ok"))
    wait_until(lambda: len(results) == 1)
    assert results[0][3]["index"] == 1
    for ticket in range(2, 7):
        runner.submit(ticket, 1, request("crash"))
        wait_until(lambda: len(results) == ticket)
        assert results[-1][0] == ticket and results[-1][3] is None
    runner.thread.join(10)
    assert runner.dead and not runner.thread.is_alive()
    assert len(servers) > 1 and set(servers) == {"closed"}


def test_legend_close_does_not_wait_for_a_search(tmp_path):
    runner, servers, results = legend(tmp_path)
    runner.submit(1, 1, request("ok"))
    wait_until(lambda: results)
    process = runner.worker.process
    runner.submit(2, 1, request("hang"))
    time.sleep(.3)
    runner.close()
    runner.thread.join(5)
    assert not runner.thread.is_alive() and process.poll() is not None
    assert servers == ["closed"] and len(results) == 1


def test_only_the_newest_position_is_searched(tmp_path):
    runner, servers, results = legend(tmp_path)
    runner.jobs.put((1, 1, request("ok")))
    wait_until(lambda: results)
    for ticket in (2, 3, 4):
        runner.jobs.put((ticket, 1, request("ok")))
    assert runner._next(runner.jobs.get())[0] in (2, 3, 4)
    runner.close()
    runner.thread.join(5)


def test_skins_and_basic_powers_map_to_simulator_ids():
    assert [mira.model_id(i) for i in (
        "HERO_08c", "HERO_06bp", "HERO_09aqhp", "HERO_08aabp2", "CS1h_001_H1",
        "HERO_11bp", "CORE_EDR_004", "EDR_449p")] == [
        "HERO_08", "CS2_017", "CS1h_001", "HERO_08bp2", "CS1h_001",
        "HERO_11bp", "CORE_EDR_004", "EDR_449p"]


def test_a_sub_option_does_not_lend_its_targets_to_the_titan():
    parser = PowerLogParser()
    for body in ("id=3", "  option 1 type=POWER mainEntity=[name=Titan id=40 zone=PLAY] error=NONE",
                 "    subOption 0 entity=[name=Beam id=41 zone=SETASIDE] error=NONE",
                 "      target 0 entity=[name=Wall id=50 zone=PLAY] error=NONE"):
        parser.feed(f"D 12:00:00.0000000 GameState.DebugPrintOptions() - {body}")
    option = parser.flush()[-1].options[40]
    assert option.targets == [] and not option.has_target_list


def test_a_location_moves_the_marks_and_can_be_used():
    game = Game()
    game.minion(40, 1, 7, 0, 3)          # a plain minion, second in the row
    game.minion(41, 1, 5, 0, 4)          # stands first; becomes the location
    game.minion(42, 2, 6, 0, 4)
    state = game.start()
    state.format_type = "FT_STANDARD"
    game.tag(41, "ZONE_POSITION", 1)
    game.tag(40, "ZONE_POSITION", 2)
    game.tag(41, "CARDTYPE", "LOCATION")
    game.feed("DebugPrintOptions", "id=9",
              "option 0 type=END_TURN mainEntity= error=INVALID errorParam=",
              "option 1 type=POWER mainEntity=[name=Wall id=41 zone=PLAY] error=NONE",
              "target 0 entity=[name=Wall id=42 zone=PLAY] error=NONE",
              "option 2 type=POWER mainEntity=[name=Yeti id=40 zone=PLAY] error=NONE",
              "target 0 entity=[name=Wall id=42 zone=PLAY] error=NONE")
    decision = mira.decision(game.read())
    kinds = [a["ActionType"] for a in decision.sample["Actions"]]
    assert kinds == [8, 1, 5]
    assert decision.plan(0)._move == ((4, 0, 2), (5, 0, 1))
    assert decision.plan(1)._move == ((4, 1, 2), (5, 0, 1))
    assert decision.plan(1).steps[0].note == "Board #2"
    assert decision.search is None


def test_a_minion_with_nothing_to_target_is_still_playable():
    game = Game()
    game.hand(30, 3, 2)
    state = game.start()
    state.format_type = "FT_STANDARD"
    game.tag(30, "CARDTYPE", "MINION")
    game.feed("DebugPrintOptions", "id=9",
              "option 0 type=END_TURN mainEntity= error=INVALID errorParam=",
              "option 1 type=POWER mainEntity=[name=Yeti id=30 zone=HAND] error=NONE",
              "target 0 entity=[name=Hero id=5 zone=PLAY] error=REQ_TARGET")
    decision = mira.decision(game.read())
    assert [s[0] for s in steps(decision.plan(0))] == ["play"]
    assert decision.plan(0)._move[1] is None


@pytest.mark.parametrize("size", [(1920, 1080), (2560, 1080), (1920, 1200)])
def test_marks_stay_inside_the_picture_and_in_order(size):
    rect = geometry.render_rect(*size)
    for zone, most in ((3, 10), (4, 7), (5, 7)):
        for count in range(1, most + 1):
            spots = [geometry.move_point(zone, slot, count, *size) for slot in range(count)]
            assert all(rect.left < x < rect.right and rect.top < y < rect.bottom for x, y in spots)
            assert [x for x, _ in spots] == sorted(x for x, _ in spots)
        assert geometry.move_point(zone, count, count, *size) is None
    for zone in (0, 1, 2, 6, 7):
        x, y = geometry.move_point(zone, 0, 1, *size)
        assert rect.left < x < rect.right and rect.top < y < rect.bottom
