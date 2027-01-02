"""Overlay behaviour and speed. Needs a display (use xvfb-run); no network."""

from __future__ import annotations

import io
import statistics
import time
import tkinter as tk
from types import SimpleNamespace

import pytest
from PIL import Image

from hs_assistant import art
from hs_assistant.plan import Plan, Step

IDS = [f"T_{i:03}" for i in range(24)]


class FakeSession:
    """Stands in for requests: answers from a script of status codes."""

    def __init__(self, *statuses: int):
        self.statuses = list(statuses)
        self.calls = 0
        self.headers: dict = {}

    def get(self, url, timeout=None):
        self.calls += 1
        status = self.statuses.pop(0) if self.statuses else 200
        buffer = io.BytesIO()
        Image.new("RGB", (256, 59), (120, 90, 40)).save(buffer, "PNG")
        return SimpleNamespace(status_code=status, content=buffer.getvalue())


def wait_for(condition, seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


@pytest.fixture
def tile_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(art, "TILE_DIR", tmp_path)
    monkeypatch.setattr(art, "RETRY_DELAYS", (0.01, 0.01, 0.01))
    return tmp_path


def fetch(cache: art.TileCache, card_id: str):
    out: list = []
    assert cache.request_image((card_id, 300, 28, "normal"))
    wait_for(lambda: out.extend(cache.drain_images()) or out)
    return out[0][1]


def test_compose_fills_the_requested_size(tile_dir):
    Image.new("RGB", (256, 59), (200, 0, 0)).save(tile_dir / "a.png")
    for size in ((444, 28), (444, 80), (100, 59)):
        assert art.compose(tile_dir / "a.png", *size).size == size


def test_network_hiccup_is_retried(tile_dir):
    cache = art.TileCache(max_workers=2)
    cache._session = session = FakeSession(503, 503, 200)
    assert fetch(cache, "X").size == (300, 28)
    assert session.calls == 3
    assert not cache.busy()


def test_missing_tile_gives_up_and_stops_polling(tile_dir):
    cache = art.TileCache(max_workers=2)
    cache._session = session = FakeSession(404)
    assert fetch(cache, "X") is None
    assert not cache.busy()
    assert not cache.request_image(("X", 300, 28, "normal"))
    assert cache.get("X") is None
    time.sleep(0.05)
    assert session.calls == 1


def test_failed_card_is_tried_again_after_the_cooldown(tile_dir, monkeypatch):
    monkeypatch.setattr(art, "COOLDOWN", 0.05)
    cache = art.TileCache(max_workers=2)
    cache._session = FakeSession(500, 500, 500, 500, 200)
    assert fetch(cache, "X") is None
    time.sleep(0.1)
    assert fetch(cache, "X") is not None


# -- the window --------------------------------------------------------------


@pytest.fixture
def ui(tile_dir):
    from hs_assistant.overlay import Overlay

    for card_id in IDS:
        Image.new("RGB", (256, 59), (60, 90, 140)).save(tile_dir / f"{card_id}.png")
    try:
        overlay = Overlay(geometry="460x1300+0+0")
    except tk.TclError:
        pytest.skip("no display")
    overlay.root.update()
    yield overlay
    overlay.root.destroy()


def deck(first_count: int = 2):
    rows = [(card_id, f"({i % 8}) Card number {i}", 2, "normal") for i, card_id in enumerate(IDS)]
    rows[0] = (*rows[0][:2], first_count, "normal")
    return [r for r in rows if r[2]], f"Test Deck  —  {sum(r[2] for r in rows)} left"


def plan(summary: str = "Do the thing", **extra) -> Plan:
    steps = [Step("play", f"Card {i}", "face", "a short note") for i in range(5)]
    return Plan(summary=summary, steps=steps, **extra)


def lookup(name: str):
    return SimpleNamespace(card_id=IDS[int(name.split()[-1])], cost=3, name=name)


def settle(ui) -> None:
    def done() -> bool:
        ui.root.update()
        return not ui.tiles.busy() and ui._poll_id is None

    wait_for(done)


def test_identical_updates_are_nearly_free(ui):
    ui.set_deck(*deck())
    ui.set_plan(plan(), lookup)
    settle(ui)
    items = ui.deck_canvas.find_all(), ui.plan_canvas.find_all()
    start = time.perf_counter()
    for _ in range(200):
        ui.set_deck(*deck())
        ui.set_plan(plan(), lookup)
        ui.root.update_idletasks()
    elapsed = time.perf_counter() - start
    assert elapsed < 0.2, f"200 identical updates took {elapsed * 1000:.0f} ms"
    assert (ui.deck_canvas.find_all(), ui.plan_canvas.find_all()) == items


def test_changed_redraw_is_fast_with_warm_art(ui):
    for first, summary in ((2, "a"), (1, "b")):
        ui.set_deck(*deck(first))
        ui.set_plan(plan(summary), lookup)
        settle(ui)
    times = []
    for i in range(40):
        start = time.perf_counter()
        ui.set_deck(*deck(2 - i % 2))
        ui.set_plan(plan("ab"[i % 2]), lookup)
        ui.root.update_idletasks()
        times.append(time.perf_counter() - start)
    assert statistics.median(times) < 0.016, f"{statistics.median(times) * 1000:.1f} ms"


def test_one_poll_timer_at_most(ui):
    before = len(ui.root.tk.call("after", "info"))
    for i in range(20):
        ui.set_deck([(f"new{i}", "(1) Unknown", 1, "normal")], "d")
        ui.tiles._session = FakeSession(404)
    pending = [ui.root.tk.call("after", "info", t)[0] for t in ui.root.tk.call("after", "info")]
    assert sum("_poll_tiles" in str(script) for script in pending) <= 1
    assert len(pending) <= before + 2
    settle(ui)


def test_unchanged_rows_are_kept(ui):
    ui.set_deck(*deck())
    settle(ui)
    before = set(ui.deck_canvas.find_all())
    ui.set_deck(*deck(1))
    kept = before & set(ui.deck_canvas.find_all())
    assert len(kept) > 0.8 * len(before)
    assert IDS[0] in ui._flash


def test_last_copy_drawn_lingers_highlighted(ui):
    ui.set_deck(*deck(1))
    ui.set_deck(*deck(0))
    assert ui._display_rows("deck")[0] == ((IDS[0], "(0) Card number 0", 0, "normal"), True)
    ui._flash = {k: (0.0, i, r) for k, (_, i, r) in ui._flash.items()}
    ui._expire_flash()
    assert len(ui._display_rows("deck")) == len(IDS) - 1


def test_long_lists_scroll_and_resize_redraws(ui):
    ui.root.geometry("460x700")
    ui.set_deck(*deck())
    settle(ui)
    assert ui.deck_canvas.yview()[1] < 1
    ui.deck_canvas.event_generate("<Button-5>", x=10, y=10)
    assert ui.deck_canvas.yview()[0] > 0
    assert ui._row_at("deck", ui.deck_canvas.canvasy(10))
    ui.root.geometry("520x700")
    settle(ui)
    assert ui._lists["deck"]["width"] == ui.deck_canvas.winfo_width()


def test_lethal_banner_and_collapsed_bar(ui):
    ui.set_plan(plan(lethal=True), lookup)
    ui.root.update()
    assert ui.banner.winfo_ismapped()
    ui._toggle_collapse()
    ui.root.update()
    assert ui.root.winfo_height() < 100
    texts = [ui.compact.itemcget(i, "text") for i in ui.compact.find_all()]
    assert "LETHAL" in texts
    ui.root.geometry("460x900")  # docking follows the game while collapsed
    wait_for(lambda: ui.root.update() or ui.root.winfo_height() < 100)
    ui._toggle_collapse()
    ui.root.update()
    assert ui.root.winfo_height() == 900
    stale = plan(lethal=True)
    stale._status = "stale"
    ui.set_plan(stale, lookup)
    ui.root.update()
    assert not ui.banner.winfo_ismapped()


def test_vitals_and_thinking(ui):
    ui.set_vitals(dict(my_hp=30, opp_hp=12, my_attack=14, mana=3, crystals=4, your_turn=True))
    ui.root.update()
    assert ui.vitals_canvas.winfo_ismapped()
    ui.set_thinking(True, "Claude is thinking")
    ui.set_thinking(True, "Claude is thinking")
    assert ui._thinking_id is not None
    ui.set_thinking(False)
    assert ui._thinking_id is None
    ui.set_vitals(None)
    ui.root.update()
    assert not ui.vitals_canvas.winfo_ismapped()


def test_close_calls_the_hook(tile_dir):
    from hs_assistant.overlay import Overlay

    called = []
    try:
        overlay = Overlay(on_close=lambda: called.append(True))
    except tk.TclError:
        pytest.skip("no display")
    overlay.close()
    assert called == [True]


def test_ingame_marks_are_not_redrawn_each_tick(monkeypatch):
    from hs_assistant import ingame

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    real = tk.Toplevel.attributes
    monkeypatch.setattr(  # -transparentcolor only exists on Windows
        tk.Toplevel, "attributes",
        lambda self, *a: None if a[:1] == ("-transparentcolor",) else real(self, *a),
    )
    monkeypatch.setattr(ingame, "find_hearthstone_window",
                        lambda: dict(left=0, top=0, width=1280, height=720))
    marks = ingame.InGameOverlay(root)
    marks.show_mulligan([True, False, True])
    drawn = marks.canvas.find_all()
    marks.show_mulligan([True, False, True])
    assert marks.canvas.find_all() == drawn
    marks.show_mulligan([True, True, True])
    assert marks.canvas.find_all() != drawn
    marks.hide()
    assert not marks.canvas.find_all()
    marks.show_mulligan([True, True, True])
    assert marks.canvas.find_all()
    root.destroy()


# -- opponent prediction -----------------------------------------------------


def texts(canvas) -> list[str]:
    return [canvas.itemcget(i, "text") for i in canvas.find_all() if canvas.type(i) == "text"]


def test_badges_have_their_own_column(ui):
    name = "A very long card name that goes on and on and on past every edge " * 2
    ui.set_opponent_cards(
        [(IDS[0], f"(5) {name}", 2, "danger", "42%"), (IDS[1], f"(1) {name}", 1, "threat"),
         ("", "PLAYED", 0, "caption")], "header")
    ui.root.update()
    canvas = ui.opp_canvas
    items = {canvas.itemcget(i, "text"): canvas.bbox(i)
             for i in canvas.find_all() if canvas.type(i) == "text"}
    badge = items["42%"]
    for label, box in items.items():
        if label.startswith("A very long"):
            assert box[2] <= badge[0]


def test_prediction_and_hand(ui):
    ui.set_matchup("vs Priest")
    ui.set_prediction([("Quest Priest", 72), ("Thief Priest", 18)])
    ui.set_opponent_hand([{"known": "", "held": 5, "kept": True}, {"coin": True}] * 7)
    ui.root.update()
    assert "Quest Priest" in texts(ui.prediction_canvas)
    assert "72%" in texts(ui.prediction_canvas)
    assert not ui.matchup.winfo_ismapped()
    assert len(ui._hand_hits) == 10
    assert ui._hand_hits[0][2].splitlines()[1] == "Held 5 turns, kept in the mulligan"
    assert all(a[1] <= b[0] for a, b in zip(ui._hand_hits, ui._hand_hits[1:]))

    ui.set_opponent_hand([{"known": "Armorsmith", "held": 2}] + [{"held": 1}] * 9)
    ui.root.update()
    assert "Armorsmith" in texts(ui.hand_canvas)  # not cut short
    assert ui._hand_hits[-1][1] <= ui.hand_canvas.winfo_width()
    ui.set_opponent_hand([{"known": "", "held": 5, "kept": True}, {"coin": True}] * 7)
    ui.root.update()

    items = ui.prediction_canvas.find_all(), ui.hand_canvas.find_all()
    start = time.perf_counter()
    for _ in range(200):
        ui.set_prediction([("Quest Priest", 72), ("Thief Priest", 18)])
        ui.set_opponent_hand([{"known": "", "held": 5, "kept": True}, {"coin": True}] * 7)
    assert time.perf_counter() - start < 0.1
    assert (ui.prediction_canvas.find_all(), ui.hand_canvas.find_all()) == items

    ui.set_prediction([], "Arena: no fixed deck")
    assert texts(ui.prediction_canvas) == ["Arena: no fixed deck"]
    ui.set_prediction([])
    ui.set_opponent_hand([])
    ui.root.update()
    assert ui.matchup.winfo_ismapped()
    assert not ui.hand_canvas.winfo_ismapped()
    assert not ui.prediction_canvas.winfo_ismapped()


@pytest.mark.parametrize("height", [1300, 1000])
def test_everything_fits(ui, height):
    ui.root.geometry(f"460x{height}")
    ui.set_vitals(dict(my_hp=30, opp_hp=30))
    ui.set_prediction([("Quest Priest", 72), ("Thief Priest", 18)])
    ui.set_opponent_hand([{"held": 1}] * 10)
    ui.set_advice("Some advice.")
    ui.set_opponent_cards(*deck())
    ui.set_deck(*deck())
    ui.set_plan(plan(lethal=True), lookup)
    settle(ui)
    assert ui.question.winfo_rooty() + ui.question.winfo_height() <= ui.root.winfo_rooty() + height
    assert ui.deck_canvas.winfo_height() >= 2 * ui.list_row_h["deck"]
    assert ui.opp_canvas.winfo_height() >= 2 * ui.list_row_h["opp"]


@pytest.mark.parametrize("source, target, ovals, lines, words", [
    ((4, 0, 2), (2, 0, 1), 5, 2, ["1"]),       # attack: two rings, arrow, number
    ((3, 1, 4), None, 3, 0, ["2", "PLAY"]),    # play with nothing to aim at
    ((0, 0, 1), None, 2, 0, []),               # end turn
])
def test_move_marks(ui, source, target, ovals, lines, words):
    from hs_assistant.ingame import InGameOverlay

    canvas = tk.Canvas(ui.root)
    marks = InGameOverlay.__new__(InGameOverlay)
    marks.canvas = canvas
    marks.draw_move(source, target, 1920, 1080)
    kinds = [canvas.type(item) for item in canvas.find_all()]
    assert (kinds.count("oval"), kinds.count("line")) == (ovals, lines)
    assert texts(canvas) == words
    canvas.destroy()


def test_with_mira_the_chat_is_gone_and_her_answers_show():
    from hs_assistant.overlay import Overlay

    try:
        ui = Overlay(geometry="460x1000+0+0", on_mira=lambda: None)
    except tk.TclError:
        pytest.skip("no display")
    try:
        assert ui.question is None
        settle(ui)
        assert not ui.win_canvas.winfo_ismapped()
        ui.set_win([(3, .5), (5, .62)])
        ui.set_opponent_hand([{"held": 1, "guesses": [("Brawl", .4)]}, {"held": 2, "guesses": [("Brawl", .5)]}])
        ui.set_plan(Plan(source="mira", more=True, reply_damage=4, steps=[Step("play", "Yeti")],
                         others=[("End turn", -.08), ("Play Bolt", 0.)], replies=[("Brawl", .5)]), lambda name: None)
        settle(ui)
        assert {"62%", "+12 since last turn"} <= set(texts(ui.win_canvas))
        assert "Mira's guess: Brawl 70%" in texts(ui.hand_canvas)
        shown = " ".join(texts(ui.plan_canvas))
        for words in ("Then look again", "End turn", "−8%", "about equal", "They may answer with Brawl 50%. You take about 4"):
            assert words in shown
        ui.set_win([])
        settle(ui)
        assert not ui.win_canvas.winfo_ismapped()
    finally:
        ui.root.destroy()


def test_a_choice_shows_every_card_and_names_one(ui):
    from hs_assistant.ingame import InGameOverlay

    marks = InGameOverlay.__new__(InGameOverlay)
    marks.canvas = tk.Canvas(ui.root)
    marks.draw_choice([.31, .6, .09], 1, 1660, 1052)
    assert texts(marks.canvas) == ["31%", "PICK  60%", "9%"]
    marks.canvas.destroy()
    ui.set_plan(Plan(source="mira", steps=[Step("pick", "Watfin")],
                     choices=[("Wyrm", "Well Rested", .31), ("Watfin", "", .6), ("Shadewing", "", .09)]), lambda name: None)
    settle(ui)
    assert {"Wyrm", "+ Well Rested", "31%", "60%"} <= set(texts(ui.plan_canvas))


def test_a_new_minion_gets_a_mark_where_it_goes(ui):
    from hs_assistant.geometry import gap_point, move_point
    from hs_assistant.ingame import InGameOverlay

    left, right = (move_point(4, slot, 2, 1920, 1080)[0] for slot in (0, 1))
    assert left < gap_point(1, 2, 1920, 1080)[0] < right < gap_point(2, 2, 1920, 1080)[0]
    marks = InGameOverlay.__new__(InGameOverlay)
    marks.canvas = tk.Canvas(ui.root)
    marks.draw_move((3, 0, 3), None, 1920, 1080, (1, 2))
    kinds = [marks.canvas.type(item) for item in marks.canvas.find_all()]
    assert kinds.count("line") == 2 and kinds.count("polygon") == 1
    marks.canvas.destroy()
