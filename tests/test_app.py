"""Plumbing tests: log tail, log.config, config, plan freshness, Claude calls."""

from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time
from types import SimpleNamespace

import anthropic
import pytest

from hs_assistant import app as app_mod
from hs_assistant import capture as capture_mod
from hs_assistant import claude_cli, logconfig, snapshot
from hs_assistant import config as config_mod
from hs_assistant import plan as plan_mod
from hs_assistant.advisor import Advice, Advisor, Job, friendly_error
from hs_assistant.cards import CardDB
from hs_assistant.config import Config
from hs_assistant.logreader import LogTailer


# -- fakes ------------------------------------------------------------------

class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeOverlay:
    def __init__(self):
        self.calls: list[tuple] = []
        self.auto_var = SimpleNamespace(set=lambda v: None, get=lambda: False)
        self.tiles = SimpleNamespace(prefetch=lambda ids: None)

    def __getattr__(self, name):
        if name.startswith("set_"):
            return lambda *args: self.calls.append((name, *args))
        raise AttributeError(name)

    def of(self, name):
        return [c[1:] for c in self.calls if c[0] == name]

    @property
    def plan(self):
        plans = self.of("set_plan")
        return plans[-1][0] if plans else None


class FakeAdvisor:
    def __init__(self):
        self.release = threading.Event()
        self.sent = 0

    def route(self):
        return "api"

    def rate_limited(self):
        return False

    def prepare(self, state, deck, matchup, **kwargs):
        return Job(turn=state.turn, deck_block="", prompt="", route="api")

    def send(self, job, cancel=None):
        self.sent += 1
        self.release.wait(5)
        plan = plan_mod.Plan(summary="from claude", steps=[plan_mod.Step(card="A")])
        plan.for_turn, plan.source = 99, "model says so"
        return Advice(text="from claude", turn=job.turn, latency=0.1, plan=plan)


class FakePlanner:
    def __init__(self):
        self.calls = 0

    def quick_plan(self, state, matchup=None, my_deck=None, store=None):
        self.calls += 1
        return plan_mod.Plan(summary=f"local {self.calls}", steps=[plan_mod.Step(card="B")])


# -- a synthetic game -------------------------------------------------------

def line(body, method="GameState.DebugPrintPower"):
    return f"D 12:00:00.0000000 {method}() - {body}\n"


def tag(entity, name, value):
    return line(f"TAG_CHANGE Entity={entity} tag={name} value={value}")


GAME_INFO = "D 12:00:00.0000000 GameState.DebugPrintGame() - %s\n"


def new_game(turn=1):
    return "".join([
        line("CREATE_GAME"),
        line("    GameEntity EntityID=1"),
        line("    Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=1]"),
        line("        tag=CURRENT_PLAYER value=1"),
        line("    Player EntityID=3 PlayerID=2 GameAccountId=[hi=1 lo=2]"),
        line("FULL_ENTITY - Creating ID=4 CardID=TEST_001"),
        line("    tag=ZONE value=HAND"),
        line("    tag=CONTROLLER value=1"),
        tag("GameEntity", "STEP", "MAIN_ACTION"),
        tag("GameEntity", "TURN", turn),
    ])


def append(path, text):
    with path.open("ab") as handle:
        handle.write(text.encode("utf-8") if isinstance(text, str) else text)


@pytest.fixture
def paths(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(snapshot, "CURRENT_PATH", state / "current.txt")
    monkeypatch.setattr(snapshot, "HISTORY_PATH", state / "session.log")
    monkeypatch.setattr(plan_mod, "PLAN_PATH", state / "plan.json")
    monkeypatch.setattr(app_mod, "APP_LOG_PATH", state / "app.log")
    monkeypatch.setattr(app_mod, "planner", None)
    monkeypatch.setattr(app_mod, "predict", None)
    monkeypatch.setattr(app_mod, "meta", None)
    session = tmp_path / "Logs" / "Hearthstone_1"
    session.mkdir(parents=True)
    return SimpleNamespace(root=tmp_path, state=state, session=session, power=session / "Power.log")


def make_app(paths, **settings):
    clock = Clock()
    cfg = Config(hearthstone_dir=str(paths.root), overlay_dock="none", **settings)
    overlay = FakeOverlay()
    assistant = app_mod.Assistant(
        cfg, overlay=overlay, card_db=CardDB([]), advisor=FakeAdvisor(), clock=clock
    )
    return assistant, overlay, clock


def test_mira_discards_a_late_answer(paths, monkeypatch):
    assistant, overlay, clock = make_app(paths)
    initial = object()
    assistant._mira_pending = (assistant._games, initial, None)
    assistant._mira_results.put(app_mod.mira.Judgement(0))
    monkeypatch.setattr(app_mod.mira, "decision", lambda state, deck: None)
    assistant._pump_mira()
    assert assistant._mira_pending is None
    assert assistant._plan is None


def test_auto_mira_follows_moves_without_repeating_or_calling_claude(paths, monkeypatch):
    assistant, overlay, clock = make_app(paths, hearthmagician_dir="model", mira_auto=True, use_claude="auto")
    append(paths.power, new_game())
    calls = []
    monkeypatch.setattr(app_mod.mira, "decision", lambda state, deck: state.turn)
    monkeypatch.setattr(assistant, "_start_mira", calls.append)
    run(assistant, clock, 5)
    assert calls == [1]
    append(paths.power, tag(2, "RESOURCES_USED", 1))
    run(assistant, clock, 4)
    assert calls == [1, 1]
    assert assistant.advisor.sent == 0
    assistant._set_auto(False)
    append(paths.power, tag(2, "RESOURCES_USED", 2))
    run(assistant, clock, 1)
    assert calls == [1, 1]


def test_advice_on_screen_is_logged(paths, caplog):
    assistant, overlay, clock = make_app(paths)
    with caplog.at_level("INFO"):
        assistant._show_plan(plan_mod.Plan(steps=[plan_mod.Step("play", "Bloatray")], source="mira", lethal=True))
    assert "Advice (mira, win)" in caplog.text and "Play Bloatray" in caplog.text


def test_late_legend_cannot_replace_next_move(paths):
    assistant, overlay, clock = make_app(paths)
    plan = plan_mod.Plan(summary="New move", source="mira")
    assistant._show_plan(plan)
    assistant._search_ticket = 2
    assistant._search_results.put((1, assistant._games, None, {"index": 0}))
    assistant._pump_search()
    assert overlay.plan is plan


def run(assistant, clock, ticks=1, step=0.5):
    for _ in range(ticks):
        clock.now += step
        assistant.tick()


# -- log tail ---------------------------------------------------------------

def test_tail_split_utf8_truncation_and_rotation(paths):
    clock = Clock()
    tail = LogTailer(paths.root / "Logs", "Power.log", clock=clock)
    data = "héllo wörld\r\n".encode("utf-8")
    paths.power.write_bytes(data[:2])  # half of the é
    assert tail.read_available() == []
    append(paths.power, data[2:])
    assert tail.read_available() == ["héllo wörld"]

    paths.power.write_bytes(b"new\n")  # truncated in place
    assert tail.read_available() == ["new"]

    second = paths.root / "Logs" / "Hearthstone_2"
    second.mkdir()
    (second / "Power.log").write_bytes(b"one\ntwo\n")
    os.utime(second, (time.time() + 10, time.time() + 10))
    assert tail.read_available() == []  # not looked for again yet
    clock.now += 1.0
    assert tail.read_available() == ["one", "two"]  # new file from the start


def test_tail_reads_in_bounded_chunks(paths):
    paths.power.write_bytes(b"".join(b"line %d\n" % i for i in range(100)))
    tail = LogTailer(paths.root / "Logs", "Power.log")
    lines = tail.read_available(64)
    assert tail.backlog > 0
    while tail.backlog:
        lines += tail.read_available(64)
    assert lines == [f"line {i}" for i in range(100)]


def test_catch_up_is_sliced_and_renders_once(paths, monkeypatch):
    monkeypatch.setattr(app_mod, "SLICE_SECONDS", 0.0)
    monkeypatch.setattr(app_mod, "CHUNK_BYTES", 256)
    paths.power.write_text(new_game() + tag("GameEntity", "TURN", 3) * 500)
    assistant, overlay, clock = make_app(paths)
    run(assistant, clock)
    assert assistant.catching_up and assistant.next_delay() == app_mod.CATCH_UP_MS
    assert not overlay.of("set_matchup")
    for _ in range(2000):
        run(assistant, clock, step=0.01)
        if not assistant.catching_up:
            break
    assert assistant.state.turn == 3
    assert len(overlay.of("set_matchup")) == 1


def test_idle_ticks_do_not_refresh(paths):
    paths.power.write_text(new_game())
    assistant, overlay, clock = make_app(paths)
    run(assistant, clock, 3)
    before = len(overlay.calls)
    run(assistant, clock, 50)
    assert len(overlay.calls) == before


def test_one_failing_step_does_not_stop_the_rest(paths):
    paths.power.write_text(new_game())
    assistant, overlay, clock = make_app(paths)
    assistant._pump_decks = lambda: 1 / 0
    run(assistant, clock, 3)
    assert assistant.state.turn == 1 and overlay.of("set_matchup")
    assert "ZeroDivisionError" in (paths.state / "app.log").read_text()
    assert sum("decks" in c[0] for c in overlay.of("set_status")) == 1


# -- log.config -------------------------------------------------------------

HDT = "\r\n".join(
    f"[{name}]\r\nLogLevel=1\r\nFilePrinting=True\r\nConsolePrinting=False\r\n"
    f"ScreenPrinting=False\r\nVerbose={'True' if name == 'Power' else 'False'}\r\n"
    for name in ("Achievements", "Arena", "Decks", "FullScreenFX", "LoadingScreen", "Power")
)


def test_hdt_config_counts_as_installed_and_is_not_touched(tmp_path):
    path = tmp_path / "log.config"
    path.write_bytes(HDT.encode())
    assert logconfig.is_installed(path)
    assert logconfig.install(path) is False
    assert path.read_bytes() == HDT.encode()


def test_install_repairs_only_our_sections(tmp_path):
    path = tmp_path / "log.config"
    broken = HDT.replace("Verbose=True", "Verbose=False").split("[LoadingScreen]")[0]
    broken += "[Zone]\r\nFilePrinting=True\r\nCustom=7\r\n"
    path.write_bytes(broken.encode())
    assert not logconfig.is_installed(path)
    assert logconfig.install(path) is True
    text = path.read_bytes().decode()
    assert logconfig.is_installed(path)
    for kept in ("[Achievements]", "[Arena]", "[Zone]", "Custom=7", "[FullScreenFX]"):
        assert kept in text
    assert (tmp_path / "log.config.bak").read_bytes() == broken.encode()


def test_size_limit_is_only_changed_on_request(tmp_path):
    client = tmp_path / "client.config"
    client.write_text("[Config]\nA=1\n")
    assert logconfig.size_limit(tmp_path) is None
    assert logconfig.unlimit_logs(tmp_path) is True
    assert logconfig.size_limit(tmp_path) == "-1" and "A=1" in client.read_text()
    assert logconfig.unlimit_logs(tmp_path) is False


# -- config -----------------------------------------------------------------

@pytest.mark.parametrize("data,expected", [
    ({"use_api": False, "auto_advise": True}, "off"),
    ({"use_api": True, "auto_advise": True}, "auto"),
    ({"auto_advise": False}, "ask"),
    ({}, "ask"),
    ({"use_claude": "ask", "auto_advise": True}, "ask"),
])
def test_old_config_files_load(tmp_path, monkeypatch, data, expected):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"model": "claude-opus-5", "capture_keep_frames": 3, **data}),
                    encoding="utf-8-sig")
    monkeypatch.setattr(config_mod, "CONFIG_PATH", path)
    monkeypatch.delenv("HS_ASSISTANT_MODEL", raising=False)
    cfg = Config.load()
    assert (cfg.use_claude, cfg.model, cfg.capture_keep_frames) == (expected, "claude-opus-5", 3)


def test_defaults():
    cfg = Config(hearthstone_dir="x")
    assert (cfg.model, cfg.effort, cfg.use_claude) == ("claude-opus-5-6", "low", "ask")
    assert not cfg.capture_enabled and not cfg.capture_calibration


def test_history_is_rotated_once(paths, monkeypatch):
    monkeypatch.setattr(snapshot, "MAX_HISTORY_BYTES", 50)
    monkeypatch.setattr(snapshot, "render", lambda *a: "x" * 60)
    for _ in range(3):
        snapshot.write(None, None, None)
    assert sorted(p.name for p in paths.state.iterdir()) == [
        "current.txt", "session.log", "session.log.1"]


# -- plans ------------------------------------------------------------------

def write_plan(summary, **fields):
    plan_mod.Plan(summary=summary, steps=[plan_mod.Step(card="A")], **fields).write()


def test_leftover_plan_is_ignored(paths):
    write_plan("old session")
    os.utime(plan_mod.PLAN_PATH, (time.time() - 600,) * 2)
    paths.power.write_text(new_game())
    assistant, overlay, clock = make_app(paths)
    run(assistant, clock, 3)
    assert overlay.plan is None


def test_plan_file_for_this_turn_shows_and_goes_stale(paths):
    paths.power.write_text(new_game(turn=3))
    assistant, overlay, clock = make_app(paths)
    run(assistant, clock, 2)
    write_plan("wrong turn", for_turn=1)
    run(assistant, clock)
    assert overlay.plan is None
    time.sleep(0.01)
    write_plan("coach", for_turn=3)
    run(assistant, clock)
    assert overlay.plan.summary == "coach" and overlay.plan._status == "fresh"
    append(paths.power, tag("GameEntity", "TURN", 4))
    run(assistant, clock, 3)
    assert overlay.plan._status == "stale"


def test_local_plan_follows_the_board(paths, monkeypatch):
    planner = FakePlanner()
    monkeypatch.setattr(app_mod, "planner", planner)
    paths.power.write_text(new_game())
    assistant, overlay, clock = make_app(paths)
    run(assistant, clock, 3)
    assert overlay.plan.source == "local" and overlay.plan.for_turn == 1
    calls = planner.calls
    run(assistant, clock, 20)
    assert planner.calls == calls
    append(paths.power, tag("4", "ZONE", "PLAY"))
    run(assistant, clock, 3)
    assert planner.calls == calls + 1


# -- Claude requests --------------------------------------------------------

def ask_and_answer(assistant, clock, between=None):
    assistant.request_advice("")
    if between:
        between()
    assistant.advisor.release.set()
    deadline = time.time() + 5
    while assistant._results.empty() and time.time() < deadline:
        time.sleep(0.005)
    run(assistant, clock, 3)


def test_claude_answer_replaces_the_local_plan(paths, monkeypatch):
    monkeypatch.setattr(app_mod, "planner", FakePlanner())
    paths.power.write_text(new_game())
    assistant, overlay, clock = make_app(paths)
    run(assistant, clock, 3)
    ask_and_answer(assistant, clock)
    assert (overlay.plan.source, overlay.plan.for_turn, overlay.plan.provisional) == ("claude", 1, False)
    assert json.loads(plan_mod.PLAN_PATH.read_text())["source"] == "claude"
    assert overlay.of("set_thinking")[0][0] is True and overlay.of("set_thinking")[-1][0] is False


@pytest.mark.parametrize("change", [
    tag("GameEntity", "TURN", 2),   # the turn moved on
    tag("4", "ZONE", "PLAY"),       # same turn, a card was played
])
def test_late_claude_answer_never_covers_a_newer_board(paths, monkeypatch, change):
    monkeypatch.setattr(app_mod, "planner", FakePlanner())
    paths.power.write_text(new_game())
    assistant, overlay, clock = make_app(paths)
    run(assistant, clock, 3)

    def move():
        append(paths.power, change)
        run(assistant, clock, 3)

    ask_and_answer(assistant, clock, between=move)
    assert overlay.plan.source == "local"
    assert not plan_mod.PLAN_PATH.exists()
    assert assistant._request is None


def test_game_end_stops_asking(paths):
    paths.power.write_text(new_game())
    assistant, overlay, clock = make_app(paths, use_claude="auto")
    run(assistant, clock, 5, step=1.0)
    assert assistant._request is not None
    cancel = assistant._request.cancel
    append(paths.power, tag("2", "PLAYSTATE", "WON"))
    run(assistant, clock, 5, step=1.0)
    assistant.advisor.release.set()
    assert cancel.is_set() and assistant._request is None and assistant.advisor.sent == 1


def test_coach_mode_writes_the_state(paths):
    paths.power.write_text(new_game())
    assistant, overlay, clock = make_app(paths, use_claude="off")
    run(assistant, clock, 3)
    assistant.request_advice("")
    assert assistant._request is None and "COACH MODE" in overlay.of("set_advice")[-1][0]
    assert snapshot.CURRENT_PATH.exists()


def test_mulligan_marks_come_from_the_plan_in_memory(paths, monkeypatch):
    class Keep(FakePlanner):
        def quick_plan(self, state, **kwargs):
            return plan_mod.Plan(steps=[plan_mod.Step(action="keep", card="")])

    monkeypatch.setattr(app_mod, "planner", Keep())
    paths.power.write_text(new_game() + tag("GameEntity", "STEP", "BEGIN_MULLIGAN"))
    assistant, overlay, clock = make_app(paths)
    shown = []
    assistant.ingame = SimpleNamespace(show_mulligan=shown.append, hide=lambda: None)
    run(assistant, clock, 3)
    assert shown and shown[0] == [True] and not plan_mod.PLAN_PATH.exists()


def test_prediction_wiring(paths, monkeypatch):
    ensured = []
    store = SimpleNamespace(version=0, ensure=lambda *a: ensured.append(a))
    matchup = app_mod.Matchup()
    matchup.guesses, matchup.note = [("Deck", 60)], "early"
    predictor = SimpleNamespace(update=lambda state, my_deck=None: matchup)
    monkeypatch.setattr(app_mod, "predict", SimpleNamespace(
        opponent_rows=lambda s, m, db: ([("id", "x", 1, "normal", "?")], "head"),
        hand_slots=lambda s: [{"age": 1}],
    ))
    paths.power.write_text(new_game() + GAME_INFO % "GameType=GT_ARENA")
    overlay, clock = FakeOverlay(), Clock()
    assistant = app_mod.Assistant(
        Config(hearthstone_dir=str(paths.root), overlay_dock="none"),
        overlay=overlay, card_db=CardDB([]), advisor=FakeAdvisor(),
        meta_store=store, predictor=predictor, clock=clock,
    )
    assistant.state.hero_class = lambda p: "MAGE" if p == 1 else "PRIEST"
    run(assistant, clock, 3)
    assert ensured[0] == ("standard",)
    assert {("arena",), ("arena", "MAGE"), ("arena", "PRIEST")} <= set(ensured)
    assert overlay.of("set_opponent_hand") == [([{"age": 1}],)]
    assert overlay.of("set_prediction") == [([("Deck", 60)], "early")]
    assert overlay.of("set_opponent_cards")[-1][1] == "head"


# -- Claude Code and the API ------------------------------------------------

def test_cli_arguments():
    args = claude_cli.build_args("claude", "claude-opus-5-6", "low", "sys.txt")
    pairs = dict(zip(args, args[1:]))
    assert "--print" in args and "--safe-mode" in args and "--strict-mcp-config" in args
    assert "--bare" not in args  # bare mode would ignore the user's login
    assert pairs["--tools"] == "" and pairs["--max-turns"] == "1"
    assert pairs["--output-format"] == "json" and pairs["--setting-sources"] == "user"
    assert pairs["--system-prompt-file"] == "sys.txt"


PLAN = {"summary": "go {face}", "steps": [], "watch_for": [], "mana_spent": 0}


@pytest.mark.parametrize("result", [
    json.dumps(PLAN),
    f"```json\n{json.dumps(PLAN)}\n```",
    f"Here {{you}} go:\n{json.dumps(PLAN)}\nGood luck.",
])
def test_cli_output_parsing(result):
    envelope = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                           "result": result, "usage": {"input_tokens": 5, "output_tokens": 7}})
    reply = claude_cli.parse_output("warning: something\n" + envelope + "\n")
    assert reply.plan == PLAN and (reply.input_tokens, reply.output_tokens) == (5, 7)


@pytest.mark.parametrize("stdout,stderr,expected", [
    (json.dumps({"type": "result", "subtype": "success", "is_error": True,
                 "result": "Not logged in · Please run /login"}), "", "not signed in"),
    ("", "error: unknown option '--safe-mode'", "claude update"),
    (json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": False}), "", "max_turns"),
])
def test_cli_errors(stdout, stderr, expected):
    with pytest.raises(claude_cli.ClaudeCLIError, match=expected):
        claude_cli.parse_output(stdout, stderr, 1)


FAKE_CLAUDE = """#!{python}
import json, os, sys, time
prompt = sys.stdin.read()
if prompt == "slow":
    time.sleep(30)
seen = {{"cwd": os.listdir("."), "key": os.environ.get("ANTHROPIC_API_KEY"), "prompt": prompt}}
print(json.dumps({{"type": "result", "subtype": "success", "result": json.dumps(seen)}}))
"""


@pytest.mark.skipif(os.name == "nt", reason="uses a shebang script")
def test_cli_process(tmp_path, monkeypatch):
    exe = tmp_path / "claude"
    exe.write_text(FAKE_CLAUDE.format(python=sys.executable))
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    reply = claude_cli.run("héllo", "sys", model="m", effort="low", exe=str(exe))
    assert json.loads(reply.text) == {"cwd": [], "key": None, "prompt": "héllo"}
    with pytest.raises(claude_cli.ClaudeCLIError, match="within"):
        claude_cli.run("slow", "sys", model="m", effort="low", timeout=0.5, exe=str(exe))
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(claude_cli.ClaudeCLIError, match="Cancelled"):
        claude_cli.run("slow", "sys", model="m", effort="low", cancel=cancel, exe=str(exe))


def stub_advisor(*responses):
    advisor = Advisor(Config(hearthstone_dir="x", max_tokens=2000))
    seen = []
    queue_ = list(responses)

    def create(**kwargs):
        seen.append(kwargs)
        return queue_.pop(0)

    advisor._client = SimpleNamespace(messages=SimpleNamespace(create=create))
    return advisor, seen


def response(stop_reason, text=""):
    return SimpleNamespace(
        stop_reason=stop_reason,
        content=[SimpleNamespace(type="text", text=text)],
        usage=SimpleNamespace(input_tokens=1, output_tokens=2, cache_read_input_tokens=None),
    )


JOB = Job(turn=1, deck_block="deck", prompt="state", route="api")


def test_api_request_shape():
    advisor, seen = stub_advisor(response("end_turn", json.dumps(PLAN)))
    advice = advisor.send(JOB)
    assert advice.ok and advice.plan.summary == PLAN["summary"]
    kwargs = seen[0]
    assert kwargs["model"] == "claude-opus-5-6" and kwargs["max_tokens"] == 16000
    assert "thinking" not in kwargs and kwargs["output_config"]["effort"] == "low"
    assert kwargs["output_config"]["format"]["schema"] == plan_mod.PLAN_SCHEMA
    assert "cache_control" not in kwargs["system"][0] and "cache_control" in kwargs["system"][1]


@pytest.mark.parametrize("reasons,calls,ok", [
    (["refusal"], 1, False),
    (["max_tokens"], 1, False),
    (["schema_enforcement_failed", "end_turn"], 2, True),
    (["schema_enforcement_failed", "schema_enforcement_failed"], 2, False),
])
def test_api_stop_reasons(reasons, calls, ok):
    advisor, seen = stub_advisor(*[response(r, json.dumps(PLAN)) for r in reasons])
    advice = advisor.send(JOB)
    assert len(seen) == calls and advice.ok is ok and (advice.plan is not None) is ok


def test_errors_are_short_and_friendly():
    error = anthropic.APIConnectionError(request=None)
    assert "Can't reach Claude" in friendly_error(error)
    assert "too long" in friendly_error(anthropic.APITimeoutError(request=None))
    assert "boom" in friendly_error(RuntimeError("boom"))


def test_route(monkeypatch):
    advisor = Advisor(Config(hearthstone_dir="x"))
    advisor._api_credential = False
    monkeypatch.setattr(claude_cli, "find_claude", lambda: "claude")
    assert advisor.route() == "claude_code"
    advisor._api_credential = True
    assert advisor.route() == "api"
    advisor.config.claude_via = "claude_code"
    assert advisor.route() == "claude_code"


# -- capture ----------------------------------------------------------------

def test_capture_runs_on_one_worker_and_drops_when_busy(tmp_path, monkeypatch):
    gate, threads = threading.Event(), []

    class Sct:
        def grab(self, region):
            threads.append(threading.current_thread().name)
            gate.wait(5)
            return SimpleNamespace(rgb=bytes(12), size=(2, 2))

        def close(self):
            pass

    monkeypatch.setattr(capture_mod.mss, "MSS", Sct)
    monkeypatch.setattr(capture_mod, "CAPTURE_DIR", tmp_path)
    monkeypatch.setattr(capture_mod, "find_hearthstone_window", lambda: {"left": 0})
    shots = capture_mod.ScreenCapture(interval=0.0)
    started = time.monotonic()
    first = shots.tick()
    while not threads and time.monotonic() - started < 2:
        time.sleep(0.005)
    assert shots.tick() is None and shots.dropped == 1
    assert time.monotonic() - started < 1  # the caller never waits for the encode
    gate.set()
    wanted = shots.capture_now("advice")
    assert shots.wait(wanted) and first.exists()
    shots.close()
    assert set(threads) == {"capture"} and not shots._waiting


def test_legend_failure_keeps_miras_move(paths):
    assistant, overlay, clock = make_app(paths)
    move = plan_mod.Plan(steps=[plan_mod.Step("end_turn")], source="mira")
    assistant._show_plan(move)
    assistant._search_results.put((0, assistant._games, None, None))
    assistant._pump_search()
    assert overlay.plan is move


def test_auto_mira_stops_when_the_model_cannot_load(paths, monkeypatch):
    assistant, overlay, clock = make_app(paths, hearthmagician_dir="missing", mira_auto=True)
    append(paths.power, new_game())
    calls = []

    def broken(*_):
        calls.append(1)
        raise ValueError("no model")

    monkeypatch.setattr(app_mod.mira, "Policy", broken)
    monkeypatch.setattr(app_mod.mira, "decision", lambda state, deck: state.turn)
    run(assistant, clock, 5)
    deadline = time.monotonic() + 5
    while assistant._mira_pending and time.monotonic() < deadline:
        run(assistant, clock, 1)
    append(paths.power, tag(2, "RESOURCES_USED", 1))
    run(assistant, clock, 5)
    assert len(calls) == 1


class FakeRequest:
    """A position with three moves; the search likes number 1."""
    steps = [plan_mod.Step("play", f"move {i}") for i in range(3)]
    search = {"x": 1}
    blocked = ""

    def advice(self, judged):
        return plan_mod.Plan(steps=[plan_mod.Step("play", f"move {judged.index}")], source="mira")

    def line(self, found):
        return plan_mod.Plan(steps=[plan_mod.Step("play", f"searched {found['index']}")], source="mira",
                             replies=[("NOT_A_CARD", .5)])

    def find(self, source, target, sub):
        return {30: 0, 31: 1, 32: 2}.get(source)

    def same(self, a, b):
        return a == b

    def label(self, index):
        return f"move {index}"


def judged_position(paths, monkeypatch, moves):
    """An app that has judged and searched the position on screen."""
    assistant, overlay, clock = make_app(paths, hearthmagician_dir="model", mira_legend=True)
    append(paths.power, new_game())
    run(assistant, clock, 3)
    request = FakeRequest()
    monkeypatch.setattr(app_mod.mira, "decision", lambda state, deck: request)
    monkeypatch.setattr(app_mod.mira, "mulligan", lambda state, deck: request)
    submitted = []
    assistant._legend = SimpleNamespace(submit=lambda *job: submitted.append(job), close=lambda: None)
    assistant._mira_policy = SimpleNamespace(device="cuda", win_rates=dict)
    assistant._mira_pending = (assistant._games, request, assistant._plan)
    assistant._mira_results.put(app_mod.mira.Judgement(0, .42, [[("X", .9)]]))
    assistant._pump_mira()
    assert overlay.plan.steps[0].card == "move 0"
    assert overlay.of("set_win")[-1] == ([(assistant.state.turn, .42)],)
    assistant._search_results.put((*submitted[0], {"index": 1, "mode": "search", "moves": moves}))
    assistant._pump_search()
    assert overlay.plan.steps[0].card == "searched 1" and overlay.plan.replies == []
    return assistant, overlay


@pytest.mark.parametrize("played, moves, summary, notes", [
    (30, {0: .40, 1: .52}, "Your costliest moves (1 move checked)", ["Turn 1, about 12% worse than: move 1"]),
    (30, {0: .51, 1: .52}, "No costly move found (1 move checked)", []),
    (31, {0: .40, 1: .52}, "No costly move found (1 move checked)", []),
    (32, {0: .40, 1: .52}, None, None),  # the search never looked at it
])
def test_the_match_review_names_moves_that_cost_something(paths, monkeypatch, played, moves, summary, notes):
    assistant, overlay = judged_position(paths, monkeypatch, moves)
    assistant._apply(lambda event: [event], app_mod_event(played))
    assistant._on_game_end()
    plan = overlay.plan
    assert (plan and plan.summary) == summary
    if plan:
        assert plan.source == "review" and [step.note for step in plan.steps] == notes


def app_mod_event(entity):
    from hs_assistant.powerlog import Event
    return Event(kind="sent", entity_id=entity)


def test_guesses_go_only_on_the_hand_they_were_made_for(paths):
    assistant, overlay, clock = make_app(paths)
    assistant._name = lambda card: {"A": "Brawl"}.get(card, "")
    slots = [dict(known="", coin=False), dict(known="Execute", coin=False)]
    assistant._their_cards = [[("A", .4), ("B", .3)], [("A", .4)]]
    assert assistant._with_guesses(slots)[0]["guesses"] == [("Brawl", .4)]
    assert "guesses" not in slots[1]
    assert "guesses" not in assistant._with_guesses([dict(known="", coin=False)])[0]


def test_a_choice_is_marked_though_no_move_is_offered(paths, monkeypatch):
    assistant, overlay, clock = make_app(paths)
    drawn = []
    assistant.ingame = SimpleNamespace(show_choice=lambda *what: drawn.append(what), hide=lambda: drawn.append("hide"))
    append(paths.power, new_game())
    run(assistant, clock, 2)
    plan = plan_mod.Plan(steps=[plan_mod.Step("pick", "Watfin")], source="mira",
                         choices=[("Wyrm", "", .3), ("Watfin", "", .7)])
    plan._move = (8, 1, 2), None
    assistant._plan = plan
    assert not assistant.state.options
    monkeypatch.setattr(assistant, "_live", lambda: True)
    assistant._pump_mulligan_marks()
    assert ([.3, .7], 1) not in drawn  # announced, not on screen yet
    assistant.state.choice_shown = True
    clock.now += 1
    assistant._pump_mulligan_marks()
    assert drawn[-1] == ([.3, .7], 1)


@pytest.mark.parametrize("mode, shown", [("lethal", "searched 1"), ("search", "Bear")])
def test_a_found_win_stays_up_while_mira_looks_for_a_surer_one(paths, monkeypatch, mode, shown):
    assistant, overlay, clock = make_app(paths, hearthmagician_dir="model", mira_legend=True)
    append(paths.power, new_game())
    run(assistant, clock, 3)
    request = FakeRequest()
    request.plan = lambda index: SimpleNamespace(_move=((4, index, 3), (2, 0, 1)))
    monkeypatch.setattr(app_mod.mira, "decision", lambda state, deck: request)
    win = plan_mod.Plan(steps=[plan_mod.Step("attack", "Bear", "face")], source="local", lethal=True)
    win._first = 31, 66
    assistant._mark_first(win)
    assert win._move == ((4, 1, 3), (2, 0, 1))  # drawn on the game like one of Mira's
    assistant._show_plan(win)
    started = []
    monkeypatch.setattr(assistant, "_start_mira", started.append)
    assistant.config.mira_auto, assistant._mira_checked = True, None
    clock.now += 60 if hasattr(clock, "now") else 0
    assistant._auto_mira()
    assert started == [request]
    submitted = []
    assistant._legend = SimpleNamespace(submit=lambda *job: submitted.append(job), close=lambda: None)
    assistant._mira_policy = SimpleNamespace(device="cuda", win_rates=dict)
    assistant._mira_pending = (assistant._games, request, win)
    assistant._mira_results.put(app_mod.mira.Judgement(0, .9, []))
    assistant._pump_mira()
    assert overlay.plan is win
    assistant._search_results.put((*submitted[0], {"index": 1, "mode": mode, "moves": {}}))
    assistant._pump_search()
    assert overlay.plan.steps[0].card == shown


def test_mira_answers_a_real_mulligan_request_without_an_error(paths, monkeypatch):
    assistant, overlay, clock = make_app(paths, hearthmagician_dir="model", mira_legend=True)
    append(paths.power, new_game())
    run(assistant, clock, 3)
    hand = app_mod.mira.Mulligan({"State": {"Turn": 1}}, [(3, "A", "Yeti"), (4, "B", "Bolt")], [0, 1], "MAGE")
    monkeypatch.setattr(app_mod.mira, "decision", lambda state, deck: None)
    monkeypatch.setattr(app_mod.mira, "mulligan", lambda state, deck: hand)
    monkeypatch.setattr(assistant, "_mira_now", lambda: hand)
    assistant._mira_policy = SimpleNamespace(device="cuda", win_rates=dict)
    assistant._mira_pending = (assistant._games, hand, assistant._plan)
    assistant._mira_results.put(app_mod.mira.Judgement(0, .44, keep=[.9, .1]))
    assistant._pump_mira()
    assert [step.action for step in overlay.plan.steps] == ["keep", "toss"]
