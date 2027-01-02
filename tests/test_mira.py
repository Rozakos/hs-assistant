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
    return SimpleNamespace(search={"Turn": mode}, steps=[None, None], prefer=-1)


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
    place = next(t for t in decision.search["Tokens"] if t["Slot"] == 9)  # after the minion, first in the row
    assert place["Attrs"][1] == place["Attrs"][15] == .8  # four uses left, in fifths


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
    for zone, most in ((3, 10), (4, 7), (5, 7), (8, 4)):
        for count in range(1, most + 1):
            spots = [geometry.move_point(zone, slot, count, *size) for slot in range(count)]
            assert all(rect.left < x < rect.right and rect.top < y < rect.bottom for x, y in spots)
            assert [x for x, _ in spots] == sorted(x for x, _ in spots)
        assert geometry.move_point(zone, count, count, *size) is None
    for zone in (0, 1, 2, 6, 7):
        x, y = geometry.move_point(zone, 0, 1, *size)
        assert rect.left < x < rect.right and rect.top < y < rect.bottom


def discover(game, player=1, count_max=1):
    for ident, number in ((70, 5), (71, 3), (72, 13)):
        game.entity(ident, player, number, "SETASIDE", CARDTYPE="MINION" if number == 5 else "SPELL")
    game.feed("DebugPrintEntityChoices",
              f"id=3 Player=Me TaskList=49 ChoiceType=GENERAL CountMin=1 CountMax={count_max}",
              "  Source=[entityName=Riddle id=31 zone=PLAY zonePos=0 cardId=T_9 player=1]",
              *(f"  Entities[{i}]=[entityName=X id={ident} zone=SETASIDE zonePos=0 cardId=T_{n} player={player}]"
                for i, (ident, n) in enumerate(((70, 5), (71, 3), (72, 13)))))
    return game.read()


def standard():
    game = Game()
    game.start().format_type = "FT_STANDARD"
    return game


def test_discover_offers_one_move_per_card():
    game = standard()
    decision = mira.decision(discover(game))
    assert [(a["ActionType"], a["SourceCardId"], a["TargetCardId"]) for a in decision.sample["Actions"]] == [
        (4, "T_9", "T_5"), (4, "T_9", "T_3"), (4, "T_9", "T_13")]
    state = decision.sample["State"]
    assert state["Dense128"][105] == 1
    yeti = state["Tokens"][decision.sample["Actions"][0]["TargetTokenIdx"]-1]
    assert yeti["Zone"] == 8 and yeti["Attrs"][2:4] == [.4, .5] and yeti["Attrs"][7:9] == [0, 1]
    assert decision.search is None
    assert decision.plan(1)._move == ((8, 1, 3), None)
    assert steps(decision.plan(1)) == [("pick", "Bolt", "")]
    # Our pick is sent: the advice must go.
    game.feed("SendChoices", "id=3 ChoiceType=GENERAL")
    assert mira.decision(game.state) is None


def test_only_our_own_single_picks_are_judged():
    assert mira.decision(discover(standard(), player=2)) is None
    assert mira.decision(discover(standard(), count_max=2)) is None


def choose_one(*subs):
    game = Game()
    game.hand(30, 22, 3)
    game.start().format_type = "FT_STANDARD"
    game.minion(40, 2, 5, 4, 5)
    for ident, number in ((80, 23), (81, 24)):
        game.entity(ident, 1, number, "SETASIDE", CARDTYPE="SPELL")
    game.feed("DebugPrintOptions", "id=9",
              "option 0 type=END_TURN mainEntity= error=INVALID errorParam=",
              "option 1 type=POWER mainEntity=[name=Claw id=30 zone=HAND] error=NONE", *subs)
    return mira.decision(game.read())


def test_each_half_of_choose_one_is_a_move_with_its_own_targets():
    decision = choose_one(
        "subOption 0 entity=[name=Maul id=80 zone=SETASIDE] error=NONE errorParam=",
        "target 0 entity=[name=Yeti id=40 zone=PLAY] error=NONE",
        "subOption 1 entity=[name=Grow id=81 zone=SETASIDE] error=NONE errorParam=")
    moves = [(a["ActionType"], a["ChooseOne"], a["HasTarget"]) for a in decision.sample["Actions"]]
    assert moves == [(0, 1, True), (0, 2, False), (5, -1, False)]
    assert [decision.plan(i).steps[0].note for i in (0, 1)] == ["Choose Maul, Hand #1", "Choose Grow, Hand #1"]


def test_a_refused_half_is_not_offered():
    decision = choose_one(
        "subOption 0 entity=[name=Maul id=80 zone=SETASIDE] error=REQ_TARGET_TO_PLAY errorParam=",
        "subOption 1 entity=[name=Grow id=81 zone=SETASIDE] error=NONE errorParam=")
    assert [a["ChooseOne"] for a in decision.sample["Actions"]] == [2, -1]


def offered(game, *lines):
    game.feed("DebugPrintOptions", "id=9", "option 0 type=END_TURN mainEntity= error=INVALID errorParam=", *lines)
    return mira.decision(game.read())


def test_the_move_sent_is_found_again():
    game = standard()
    game.hand(30, 3, 1)
    game.minion(42, 2, 6, 0, 4)
    found = offered(game, "option 1 type=POWER mainEntity=[name=Bolt id=30 zone=HAND] error=NONE",
                    "target 0 entity=[name=Wall id=42 zone=PLAY] error=NONE",
                    "target 1 entity=[name=Hero id=5 zone=PLAY] error=NONE")
    sent = [event for event in game.parser.feed(
        "D 12:00:00.0000000 GameState.SendOption() - selectedOption=1 selectedSubOption=-1 selectedTarget=5 "
        "selectedPosition=0") if event.kind == "sent"]
    assert [(e.entity_id, e.target, e.sub) for e in sent] == [(30, 5, -1)]
    index = found.find(30, 5)
    assert found.label(index) == "Play Bolt  →  face"
    assert found.label(found.find(0)) == "End turn"
    assert found.find(99) is None


def test_a_searched_turn_becomes_a_plan():
    game = standard()
    game.hand(31, 5, 4)
    game.minion(40, 1, 7, 2, 3)
    game.minion(41, 1, 6, 1, 4)
    game.minion(42, 2, 6, 0, 4)
    found = offered(game, "option 1 type=POWER mainEntity=[name=Yeti id=31 zone=HAND] error=NONE",
                    "option 2 type=POWER mainEntity=[name=Wall id=40 zone=PLAY] error=NONE",
                    "target 0 entity=[name=Wall id=42 zone=PLAY] error=NONE")
    # Searching needs a known deck; here only the wording is tested.
    found.search = dict(Tokens=found.sample["State"]["Tokens"])
    yeti, attack, end = range(3)
    action = found.sample["Actions"][attack]
    plan = found.line(dict(index=yeti, position=1, mode="search", moves={"0": .5, "1": .46, "2": .3}, line=[
        dict(type=0, source=3, target=-1, choose=-1, position=1),
        dict(type=1, source=action["SourceTokenIdx"], target=action["TargetTokenIdx"], choose=-1, position=-1),
        dict(type=1, source=0, target=2, choose=-1, position=-1),
        dict(type=5, source=-1, target=-1, choose=-1, position=-1)], replies=[["T_3", .5]], damage=3))
    assert [step.action for step in plan.steps] == ["play", "attack"] and plan.more
    left, right = (found.names[i] for i, t in enumerate(found.sample["State"]["Tokens"][:len(found.names)]) if t["Zone"] == 4)
    assert plan.steps[0].note.endswith(f"between {left} and {right}")
    assert plan._move == ((3, 0, 1), None, (1, 2))
    assert [round(change, 2) for _, change in plan.others] == [-.04, -.2]
    assert plan.replies == [("T_3", .5)] and plan.reply_damage == 3 and not plan.lethal


def test_their_hand_says_only_what_both_players_know():
    game = Game()
    game.entity(60, 2, 0, "DECK")
    game.start().format_type = "FT_STANDARD"
    game.tag(60, "ZONE", "HAND")
    game.entity(61, 2, 0, "HAND", DISPLAYED_CREATOR=42)
    game.minion(42, 2, 6, 0, 4)
    game.hand(30, 3, 1)
    found = offered(game, "option 1 type=POWER mainEntity=[name=Bolt id=30 zone=HAND] error=NONE",
                    "target 0 entity=[name=Hero id=5 zone=PLAY] error=NONE")
    drawn, made = [t for t in found.sample["State"]["Tokens"] if t["CardId"] == mira.HAND]
    assert drawn["Attrs"][3] == 1 and drawn["CompIds"] == ["", ""]
    assert made["CompIds"] == ["", "T_6"] and made["Attrs"][13] == 0


def test_plays_and_spells_reach_the_network():
    game = standard()
    game.hand(30, 3, 1)
    game.hand(33, 3, 1)
    game.tag(33, "JUST_PLAYED", 1)
    game.tag(33, "ZONE", "GRAVEYARD")
    found = offered(game, "option 1 type=POWER mainEntity=[name=Bolt id=30 zone=HAND] error=NONE",
                    "target 0 entity=[name=Hero id=5 zone=PLAY] error=NONE")
    state = found.sample["State"]
    assert game.state.plays == [(9, 1, 33)]
    assert state["Tokens"][0]["Attrs"][24] == .2  # one spell, which the simulator notes twice
    assert "GLOBAL_SPELLS_PLAYED" in [t["CardId"] for t in state["Tokens"]]
    assert state["Dense128"][64:66] == [1, 1]  # both can reach ten mana


def test_skins_seen_in_real_matches():
    assert mira.model_id("HERO_04fbp") == "CS2_101"
    assert {mira.model_id(card) for card in ("TIME_COIN1", "EDR_COIN2", "COIN_X", "GAME_005")} == {"GAME_005"}


def test_mulligan_answers_keep_the_order_on_screen():
    sample = dict(State=dict(Turn=1))
    hand = mira.Mulligan(sample, [(3, "A", "Yeti"), (4, "B", "Bolt"), (5, "A", "Yeti")], [2, 0, 1], "MAGE")
    plan = hand.advice(mira.Judgement(keep=[.97, .1, .2]))
    assert [(s.action, s.card, s.note) for s in plan.steps] == [
        ("keep", "Yeti", "Mira: 97% sure"), ("toss", "Bolt", "Mira: 90% sure"), ("toss", "Yeti", "Mira: 80% sure")]
    assert plan._verdicts == [True, False, False]


def test_a_dark_gift_changes_what_the_network_sees():
    game = standard()
    game.power("FULL_ENTITY - Creating ID=31 CardID=EDR_102t", "    tag=ZONE value=SETASIDE", "    tag=CONTROLLER value=1")
    for ident, gift in ((73, "EDR_100t1"), (74, "EDR_100t6")):
        game.power(f"FULL_ENTITY - Creating ID={ident} CardID={gift}", "    tag=ZONE value=SETASIDE", "    tag=CONTROLLER value=1")
    plain = mira.decision(discover(game))
    game.tag(70, "DARK_GIFT_ENTITY", 73)
    found = mira.decision(game.state)
    yeti, before = (d.sample["State"]["Tokens"][d.sample["Actions"][0]["TargetTokenIdx"]-1] for d in (found, plain))
    assert [round(a - b, 2) for a, b in zip(yeti["Attrs"][10:12], before["Attrs"][10:12])] == [.2, .2]
    assert yeti["CompIds"] == ["EDR_100t1e"] and "CompIds" not in before
    plan = found.advice(mira.Judgement(1, shares=[.25, .6, .15]))
    assert [round(share, 2) for _, _, share in plan.choices] == [.25, .6, .15]
    assert plan.choices[0][:2] == ("Yeti", "")  # this card list has no name for the gift


def test_quests_are_not_secrets():
    game = standard()
    state = game.state
    game.entity(50, 1, 9, "SECRET", QUEST_PROGRESS_TOTAL=3, QUEST_PROGRESS=2)
    game.entity(51, 2, 0, "SECRET")
    game.tag(50, "EXHAUSTED", 1)  # the block above is complete once another line follows
    assert state.secrets(1) == [] and len(state.secrets(2)) == 1
    assert [e.entity_id for e in state.quests(1)] == [50] and state.quests(2) == []


def test_a_window_narrower_than_16_to_9_keeps_the_height():
    # Measured on a live Discover in a 1660 x 1052 window.
    spots = [geometry.move_point(8, slot, 3, 1660, 1052) for slot in range(3)]
    for (x, y), seen in zip(spots, (431, 829, 1230)):
        assert abs(x - seen) < 8 and abs(y - 431) < 15
    x, y = geometry.move_point(6, 0, 1, 1660, 1052)
    assert abs(x - 1003) < 6 and abs(y - 804) < 8


def test_a_choice_counts_as_shown_only_when_the_cards_appear():
    game = standard()
    state = discover(game)
    assert state.choice and not state.choice_shown
    game.feed("DebugPrintPower", "")
    for text, shown in (("id=3 WAIT for taskList 49", False), ("id=2 BEGIN", False), ("id=3 BEGIN", True)):
        for event in game.parser.feed(f"D 12:00:00.0000000 ChoiceCardMgr.WaitThenShowChoices() - {text}"):
            state.apply(event)
        assert state.choice_shown == shown
    assert state.choice


def test_cards_shuffled_in_are_not_from_the_deck_list():
    game = Game()
    game.entity(80, 1, 0, "DECK")
    game.start().format_type = "FT_STANDARD"
    for ident in (90, 91, 92):
        game.entity(ident, 1, 0, "DECK")
        game.tag(ident, "DISPLAYED_CREATOR", 30)
    game.hand(30, 3, 1)
    game.tag(30, "COST", 1)
    assert game.state.shuffled_in(1) == {"T_3": 3}
    # One of them is drawn: it must not count against the deck list.
    game.power("SHOW_ENTITY - Updating Entity=90 CardID=T_5", "    tag=ZONE value=HAND")
    game.tag(90, "COST", 4)
    assert game.state.shuffled_in(1) == {"T_3": 2}
    assert "T_5" not in game.state.drawn_from_deck(1)
