"""Orchestrator: owns the log feeds, the state machine, and the overlay.

`tick()` is called from the tkinter event loop and must never block. Claude
calls and screen capture run on worker threads; a backlog in the log is worked
off in slices of a few milliseconds.
"""

from __future__ import annotations

import inspect
import json
import logging
import logging.handlers
import queue
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from . import cards, logconfig, mira, plan as plan_mod, snapshot
from .cards import clean_card_text
from .advisor import Advice, Advisor, Job
from .capture import ScreenCapture, find_hearthstone_window
from .config import Config, STATE_DIR
from .decks import DeckWatcher, TrackedDeck
from .gamestate import GameState
from .ingame import InGameOverlay
from .logreader import LogTailer
from .matchup import ArchetypeMatcher, Matchup
from .overlay import Overlay
from .powerlog import PowerLogParser

try:
    from . import planner
except ImportError:  # the offline planner is optional
    planner = None
try:
    from . import meta, predict
except ImportError:  # fall back to the local archetype matcher
    meta = predict = None

log = logging.getLogger("hs_assistant")
APP_LOG_PATH = STATE_DIR / "app.log"

FAST_MS = 100        # in a game
IDLE_MS = 500        # menus, between games
CATCH_UP_MS = 5      # backlog left: yield to the UI, then carry on
SLICE_SECONDS = 0.008
CHUNK_BYTES = 32 * 1024
FLUSH_AFTER = 0.3    # log quiet this long: emit the entity still being collected
SETTLE_AFTER = 0.8   # board unchanged this long before auto mode asks
COSTLY = 0.03        # chance to win a move must give away to be worth a mention


@dataclass
class _Request:
    ident: int
    game: int
    turn: int
    mulligan: bool
    local: bool
    board: tuple | None
    cancel: threading.Event


class Assistant:
    def __init__(
        self,
        config: Config,
        *,
        overlay=None,
        card_db=None,
        advisor=None,
        capture=None,
        meta_store=None,
        predictor=None,
        clock=time.monotonic,
    ):
        self.config = config
        self.clock = clock
        self.card_db = card_db or cards.load()
        _setup_logging()

        self.state = GameState(self.card_db)
        self.parser = PowerLogParser()
        self.deck_watcher = DeckWatcher(self.card_db)
        self.matcher = ArchetypeMatcher()
        if meta_store is None and meta is not None:
            meta_store = meta.MetaStore()
        self.meta_store = meta_store
        if predictor is None and predict is not None and meta_store is not None:
            predictor = predict.Predictor(self.card_db, meta_store)
        self.predictor = predictor
        self._meta_wanted: set[tuple[str, str]] = set()
        self._planned_meta = None
        self._want_meta("standard")
        self.advisor = advisor or Advisor(config)
        self.capture = capture or ScreenCapture(config.capture_interval, config.capture_keep_frames)

        self.power_log = LogTailer(config.logs_dir, "Power.log", from_start=bool(config.hearthmagician_dir), clock=clock)
        self.decks_log = LogTailer(config.logs_dir, "Decks.log", from_start=True, clock=clock)

        self.matchup = Matchup()
        self._started_wall = time.time()
        self._game_started_wall = 0.0

        # log feed
        self._lines: deque[str] = deque()
        self._last_line_at = 0.0
        self._applied = 0            # events applied, if state has no version
        self._games = 0              # CREATE_GAME seen
        self._seen_game = 0
        self._ended_game = 0
        self._rendered: tuple | None = None
        self.catching_up = False

        # panels, only redrawn when their content changes
        self._shown: dict[str, object] = {}

        # plan and advice
        self._plan: plan_mod.Plan | None = None
        self._plan_stamp: int | None = None
        self._turn_key: tuple | None = None
        self._board: tuple | None = None
        self._board_changed_at = 0.0
        self._results: queue.Queue[tuple[int, Advice]] = queue.Queue()
        self._request: _Request | None = None
        self._request_count = 0
        self._advised_turn = -1
        self._snapshot_signature: tuple | None = None

        self._last_dock = float("-inf")
        self._docked_geometry = ""
        self._next_stall_check = 0.0
        self._next_marks = 0.0
        self._marks_shown = False
        self._calib_turn = -1
        self._calib_mulligan = False
        self._mulligan_seen_at: float | None = None
        self._log_stall_warned = False
        self._logged_errors: dict[str, float] = {}

        self.ingame = None
        self._mira_policy = None
        self._mira_pending = None
        self._mira_results = queue.SimpleQueue()
        self._mira_shown = None
        self._mira_checked = None
        self._mira_broken = False
        self._mira_searched = None
        """(request, answer) of the last finished search, to hold the next move against."""
        self._their_cards: list = []
        self._win_history: list[tuple[int, float]] = []
        self._costly: list[tuple[float, int, plan_mod.Step, str]] = []
        self._judged_moves = 0
        self._rates: dict[str, float] | None = None
        self._legend = None
        self._search_results = queue.SimpleQueue()
        self._search_ticket = 0
        if overlay is None:
            kwargs = {}
            if config.hearthmagician_dir:
                kwargs["on_mira"] = self.request_mira
            if "on_close" in inspect.signature(Overlay.__init__).parameters:
                kwargs["on_close"] = self._cancel_request
            overlay = Overlay(
                geometry=config.overlay_geometry,
                opacity=config.overlay_opacity,
                on_ask=self.request_advice,
                on_toggle_auto=self._set_auto,
                **kwargs,
            )
            try:
                self.ingame = InGameOverlay(overlay.root)
            except Exception:
                self.ingame = None  # never let a cosmetic overlay break the tracker
        self.overlay = overlay
        self.overlay.auto_var.set(config.mira_auto if config.hearthmagician_dir else config.use_claude == "auto")
        self.overlay.describe_card = self._describe_card

    def _describe_card(self, card_id: str) -> str:
        """Tooltip body for a hovered row: name, stats, then rules text."""
        card = self.card_db.by_card_id(card_id)
        if card is None:
            return ""

        if card.card_type == "MINION" and card.attack is not None:
            stats = f"{card.attack}/{card.health}  ·  {card.card_type.title()}"
        else:
            stats = card.card_type.title()

        parts = [card.short(), stats]
        if card.text:
            parts.append("")
            parts.append(clean_card_text(card.text))
        return "\n".join(parts)

    # -- lifecycle ---------------------------------------------------------

    def run(self) -> None:
        self._check_prerequisites()
        self.overlay.set_deck([], "")
        self.overlay.set_advice(
            "Waiting for a game.\n\nQueue up in Hearthstone and your deck will "
            "load automatically.",
            "dim",
        )
        self.overlay.after(FAST_MS, self._tick)
        try:
            self.overlay.run()
        finally:
            self.shutdown()  # also on Ctrl+C, so no search process is left over

    def shutdown(self) -> None:
        if self._legend is not None:
            self._legend.close()
        self._cancel_request()
        if self.ingame is not None:
            try:
                self.ingame.hide()
            except Exception:
                pass  # the Tk root is usually gone by now
        self.power_log.close()
        self.decks_log.close()
        self.capture.close()

    def _check_prerequisites(self) -> None:
        if self.config.use_claude == "off":
            self.overlay.set_matchup("COACH MODE — writing state/current.txt")
        if self.config.load_error:
            self.overlay.set_status("config.json is broken — using defaults", "warn")
            log.warning(self.config.load_error)
            return
        if not self.config.hearthstone_dir:
            self.overlay.set_status("Hearthstone install not found — set it in config.json", "bad")
            return
        if not logconfig.is_installed(self.config.log_config_path):
            self.overlay.set_status("log.config missing — run with --install-logs, then restart HS", "bad")
            return
        if not self.config.logs_dir.is_dir():
            self.overlay.set_status("Logs folder not found — launch Hearthstone once", "warn")
            return
        self.overlay.set_status("Watching logs", "good")

    def _set_auto(self, enabled: bool) -> None:
        if self.config.hearthmagician_dir:
            self.config.mira_auto = enabled
            self._mira_checked = None
            self.overlay.set_status("Auto Mira on" if enabled else "Auto Mira off", "dim")
            return
        if self.config.use_claude == "off":
            self.overlay.auto_var.set(False)
            self.overlay.set_status("Claude is off (use_claude in config.json)", "warn")
            return
        self.config.use_claude = "auto" if enabled else "ask"

    # -- main loop ---------------------------------------------------------

    def _tick(self) -> None:
        try:
            self.tick()
        finally:
            self.overlay.after(self.next_delay(), self._tick)

    def next_delay(self) -> int:
        if self.catching_up:
            return CATCH_UP_MS
        if self.state.in_game and not self.state.game_over:
            return FAST_MS
        return IDLE_MS

    def tick(self) -> None:
        """One pass. Every step is isolated so a failure skips only itself."""
        self._step("decks", self._pump_decks)
        self._step("log", self._pump_power)
        if self.catching_up:
            return  # no panels, plan or advice from a half-read game
        self._step("refresh", self._pump_refresh)
        self._step("plan file", self._pump_plan_file)
        self._step("advice", self._pump_results)
        self._step("Mira", self._pump_mira)
        self._step("Legend", self._pump_search)
        self._step("Auto Mira", self._auto_mira)
        self._step("auto advice", self._maybe_auto_advise)
        self._step("game marks", self._pump_mulligan_marks)
        self._step("capture", self._pump_capture)
        self._step("calibration", self._maybe_calibration_shot)
        self._step("docking", self._pump_dock)
        self._step("log stall", self._check_log_stalled)

    def _step(self, name: str, action) -> None:
        try:
            action()
        except Exception as exc:  # keep the overlay alive through any hiccup
            now = self.clock()
            signature = f"{name}: {type(exc).__name__}: {exc}"
            if now - self._logged_errors.get(signature, float("-inf")) < 60:
                return  # the same failure every 100 ms would flood the log
            self._logged_errors[signature] = now
            log.error("tick step %r failed", name, exc_info=True)
            try:
                self.overlay.set_status(f"Error in {name} — see state/app.log", "bad")
            except Exception:
                log.error("could not show the error", exc_info=True)

    def _pump_decks(self) -> None:
        lines = self.decks_log.read_available()
        if not lines:
            return
        deck = self.deck_watcher.feed_all(lines)
        if deck is not None:
            self._show_deck(deck)
            self.overlay.set_status(f"Loaded deck: {deck.name}", "good")

    def _pump_power(self) -> None:
        """Apply log lines for at most a few milliseconds."""
        deadline = time.perf_counter() + SLICE_SECONDS
        read_any = False
        while True:
            if not self._lines:
                generation = self.power_log.generation
                lines = self.power_log.read_available(CHUNK_BYTES)
                if self.power_log.generation != generation:
                    self.parser = PowerLogParser()  # drop the old file's half entity
                if not lines:
                    break
                self._lines.extend(lines)
            read_any = True
            for _ in range(min(100, len(self._lines))):
                self._apply(self.parser.feed, self._lines.popleft())
            if time.perf_counter() >= deadline:
                break

        self.catching_up = bool(self._lines) or self.power_log.backlog > 0
        if read_any:
            self._last_line_at = self.clock()
        elif self.clock() - self._last_line_at >= FLUSH_AFTER:
            # Flushing mid-write would lose the entity's remaining tag lines,
            # so only do it once the log has gone quiet.
            self._apply(lambda _: self.parser.flush(), "")

    def _apply(self, produce, line: str) -> None:
        try:
            for event in produce(line):
                if event.kind == "create_game":
                    self._games += 1
                elif event.kind == "sent" and self._mira_searched:
                    self._review_move(event)
                self.state.apply(event)
                self._applied += 1
        except Exception:
            log.error("could not apply a log line", exc_info=True)

    def _review_move(self, event) -> None:
        """Hold the move just made against the search, before the board changes."""
        (request, found), self._mira_searched = self._mira_searched, None
        if request != mira.decision(self.state, self.deck_watcher.deck):
            return
        played = request.find(event.entity_id, event.target, event.sub)
        wins = {int(k): v for k, v in (found.get("moves") or {}).items()}
        best = found["index"]
        if played is None or best not in wins or not (played in wins or request.same(played, best)):
            return  # the search never looked at it, so there is nothing honest to say
        self._judged_moves += 1
        loss = 0 if request.same(played, best) else wins[best] - wins[played]
        if loss >= COSTLY:
            self._costly.append((loss, (self.state.turn + 1) // 2, request.steps[played], request.label(best)))

    def _review(self) -> plan_mod.Plan | None:
        """The moves that cost the most, once the match is over."""
        if not self._judged_moves:
            return None
        worst = sorted(self._costly, key=lambda row: -row[0])[:4]
        count = f"{self._judged_moves} move{'s' if self._judged_moves != 1 else ''} checked"
        if not worst:
            return plan_mod.Plan(summary=f"No costly move found ({count})", source="review")
        return plan_mod.Plan(
            summary=f"Your costliest moves ({count})", source="review",
            steps=[replace(played, note=f"Turn {turn}, about {loss:.0%} worse than: {best}")
                   for loss, turn, played, best in sorted(worst, key=lambda row: row[1])])

    # -- refresh (only when the game state changed) ------------------------

    def _pump_refresh(self) -> None:
        version = getattr(self.state, "version", None)
        stamp = (
            self._applied if version is None else version,
            self._games,
            id(self.deck_watcher.deck),
            self._meta_version(),  # downloaded meta data became available
        )
        if stamp == self._rendered:
            return
        self._rendered = stamp

        if self._games != self._seen_game:
            self._seen_game = self._games
            self._step("game start", self._on_game_start)
        self._step("meta", self._refresh_meta)
        self._step("vitals", self._refresh_vitals)
        self._step("matchup", self._refresh_matchup)
        self._step("deck panel", self._refresh_deck_panel)
        self._step("local plan", self._refresh_plan)
        self._step("snapshot", self._maybe_snapshot)
        if self.state.game_over and self._ended_game != self._seen_game:
            self._ended_game = self._seen_game
            self._step("game end", self._on_game_end)

    def _live(self) -> bool:
        return (
            self.state.in_game
            and not self.state.game_over
            and self.state.local_player_id is not None
        )

    def _set_if_changed(self, key: str, value, show) -> bool:
        if key in self._shown and self._shown[key] == value:
            return False
        show()
        self._shown[key] = value
        return True

    def _meta_version(self) -> int:
        return getattr(self.meta_store, "version", 0)

    def _want_meta(self, kind: str, hero_class: str = "") -> None:
        """Ask the store once per game for data; it downloads in the background."""
        if self.meta_store is None or (kind, hero_class) in self._meta_wanted:
            return
        self._meta_wanted.add((kind, hero_class))
        if hero_class:
            self.meta_store.ensure(kind, hero_class)
        else:
            self.meta_store.ensure(kind)

    def _refresh_meta(self) -> None:
        kind = getattr(self.state, "game_kind", "")
        if kind not in ("standard", "wild", "arena") or not self.state.in_game:
            return
        self._want_meta(kind)
        if kind != "arena":
            return
        for player in (self.state.local_player_id, self.state.opponent_player_id):
            hero_class = self.state.hero_class(player) if player is not None else ""
            if hero_class:
                self._want_meta("arena", hero_class)

    def _refresh_vitals(self) -> None:
        show = getattr(self.overlay, "set_vitals", None)
        if show is None:
            return
        read = getattr(self.state, "vitals", None)
        vitals = read() if read is not None and self._live() else None
        self._set_if_changed("vitals", vitals, lambda: show(vitals))

    def _maybe_snapshot(self) -> None:
        """Keep state/current.txt in step with the game.

        Written whenever anything material changes -- not just when advice is
        requested -- so an external reader always has the live position.
        """
        if not self.state.in_game or self.state.local_player_id is None:
            return
        current = snapshot.signature(self.state)
        if current == self._snapshot_signature:
            return
        snapshot.write(self.state, self.deck_watcher.deck, self.matchup)
        self._snapshot_signature = current

    def _refresh_matchup(self) -> None:
        opponent = self.state.opponent_player_id
        if opponent is None:
            return
        if self.predictor is not None:
            self.matchup = self.predictor.update(self.state, my_deck=self.deck_watcher.deck)
        else:
            self.matchup = self.matcher.identify(
                self.state.hero_class(opponent),
                self.state.opponent_revealed_cards(),
            )
        their_health, their_armor = self.state.hero_health(opponent)
        armor = f" +{their_armor}" if their_armor else ""
        label = self.matchup.describe()
        if self.state.in_game:
            label = f"vs {label}  —  {their_health}{armor} hp"
        self._set_if_changed("matchup", label, lambda: self.overlay.set_matchup(label))
        if self.predictor is None or predict is None:
            self._refresh_opponent_panel()
        else:
            self._refresh_prediction()

    def _refresh_prediction(self) -> None:
        rows, header = predict.opponent_rows(self.state, self.matchup, self.card_db)
        self._set_if_changed(
            "opponent", (rows, header), lambda: self.overlay.set_opponent_cards(rows, header)
        )
        show_hand = getattr(self.overlay, "set_opponent_hand", None)
        if show_hand is not None:
            slots = self._with_guesses(predict.hand_slots(self.state))
            self._set_if_changed("opponent hand", slots, lambda: show_hand(slots))
        show_guesses = getattr(self.overlay, "set_prediction", None)
        if show_guesses is not None:
            guesses = list(getattr(self.matchup, "guesses", []))
            note = getattr(self.matchup, "note", "")
            rate = self._deck_rates().get(guesses[0][0]) if guesses else None
            if rate:
                note = " · ".join(filter(None, (note, f"This deck wins {rate:.0f}% of its ladder games")))
            self._set_if_changed(
                "prediction", (guesses, note), lambda: show_guesses(guesses, note)
            )

    def _deck_rates(self) -> dict[str, float]:
        if self._mira_policy is None:
            return {}
        if self._rates is None:
            try:
                self._rates = self._mira_policy.win_rates()
            except Exception:
                log.warning("no deck win rates", exc_info=True)
                self._rates = {}
        return self._rates

    def _with_guesses(self, slots: list[dict]) -> list[dict]:
        """Adds what Mira thinks the face-down cards are."""
        if len(slots) != len(self._their_cards):
            return slots  # the guesses are for an earlier hand
        for slot, likely in zip(slots, self._their_cards):
            if not (slot["known"] or slot["coin"]):
                slot["guesses"] = [(self._name(card), chance) for card, chance in likely[:3] if self._name(card)]
        return slots

    def _name(self, card_id: str) -> str:
        card = self.card_db.by_card_id(card_id)
        return card.name if card else ""

    def _refresh_opponent_panel(self) -> None:
        """Show what they're still holding, then what they've already spent.

        Unseen cards come first deliberately -- that's the actionable half.
        """
        rows: list[tuple[str, str, int, str]] = []
        threats = set(self.matchup.threats)

        def row(name: str, style: str) -> None:
            card = self.card_db.by_name(name)
            if card is None:
                return
            rows.append((card.card_id, card.short(), 1, style))

        if self.matchup.unseen:
            rows.append(("", "STILL TO COME", 0, "caption"))
            for name in sorted(
                self.matchup.unseen,
                key=lambda n: (n not in threats, self.card_db.by_name(n).cost if self.card_db.by_name(n) else 99),
            ):
                row(name, "threat" if name in threats else "normal")

        played = self.state.opponent_revealed_cards()
        if played:
            rows.append(("", f"PLAYED ({len(played)})", 0, "caption"))
            seen: set[str] = set()
            for card in reversed(played):  # most recent first
                if card.name not in seen:
                    seen.add(card.name)
                    rows.append((card.card_id, card.short(), 1, "played"))

        header = self.matchup.describe() if self.matchup.archetype else ""
        self._set_if_changed(
            "opponent", (rows, header), lambda: self.overlay.set_opponent_cards(rows, header)
        )

    def _refresh_deck_panel(self) -> None:
        deck = self.deck_watcher.deck
        if deck is None:
            return
        drawn = self.state.drawn_from_deck(self.state.local_player_id)
        self._show_deck(deck, drawn)

    def _show_deck(self, deck: TrackedDeck, drawn: list[str] | None = None) -> None:
        rows = deck.remaining(drawn or [])
        total = sum(count for _, count in rows)
        header = f"{deck.name}  —  {total} left"
        shown = [(card.card_id, card.short(), count, "normal") for card, count in rows]
        self._set_if_changed("deck", (shown, header), lambda: self.overlay.set_deck(shown, header))
        # Warm the art cache for the whole list, not just the visible rows.
        self._set_if_changed(
            "deck art", id(deck), lambda: self.overlay.tiles.prefetch(list(deck.counts))
        )

    # -- game events -------------------------------------------------------

    def _on_game_start(self) -> None:
        self._game_started_wall = time.time()
        self._cancel_request()
        self._calib_turn = -1
        self._calib_mulligan = False
        self._mulligan_seen_at = None
        self._advised_turn = -1
        self._turn_key = None
        self._board = None
        self._snapshot_signature = None
        self._meta_wanted = set()  # the store itself limits downloads per day
        self.matchup = Matchup()
        self.matcher.reload()
        self._show_plan(None)
        self._mira_searched = None
        self._their_cards, self._win_history, self._costly = [], [], []
        self._judged_moves = 0
        self._show_win()
        if self.config.capture_enabled and not self.state.game_over:
            self.capture.start_session("game")
        self.overlay.set_status("Game started", "good")
        self.overlay.set_advice("", "dim")

    def _on_game_end(self) -> None:
        self._cancel_request()
        self._show_plan(self._review())
        result = self.state.result or "ended"
        level = {"WON": "good", "LOST": "bad"}.get(result, "dim")
        self.overlay.set_status(f"Game {result.lower()}", level)

    # -- plan --------------------------------------------------------------

    def _board_key(self) -> tuple:
        """Changes whenever the player (or the game) alters the position."""
        state = self.state
        me, them = state.local_player_id, state.opponent_player_id
        vitals = getattr(state, "vitals", None)
        return (
            state.turn,
            state.in_mulligan,
            state.is_local_turn(),
            state.mana(me),
            state.hero_health(me),
            state.hero_health(them),
            state.hero_power(me)[2],
            tuple(c.card_id if c else "" for c in state.hand(me)),
            tuple(m.describe() for m in state.board(me)),
            tuple(m.describe() for m in state.board(them)),
            vitals().get("weapon", "") if vitals is not None else "",
        )

    def _refresh_plan(self) -> None:
        """Turn bookkeeping, then the instant local plan on your move."""
        if not self._live():
            return
        state = self.state
        local, mulligan = state.is_local_turn(), state.in_mulligan

        request = self._request
        if request is not None and self._moved_on(request):
            self._cancel_request()
            self.overlay.set_status("Turn moved on — Claude request dropped", "dim")

        turn_key = (state.turn, local, mulligan)
        if turn_key != self._turn_key:
            self._turn_key = turn_key
            if not local and not mulligan and self._plan and self._plan.source in ("local", "mira"):
                self._show_plan(None)
                self.overlay.set_status("Watching opponent", "dim")
            if self._plan is not None:
                only_mulligan = self._plan.steps and all(
                    s.action in plan_mod.MULLIGAN_ACTIONS for s in self._plan.steps
                )
                # Status (fresh / draft / stale) depends on the turn.
                self._show_plan(None if only_mulligan and not mulligan else self._plan)

        board = self._board_key()
        moved = board != self._board
        if moved:
            self._board = board
            self._board_changed_at = self.clock()
        # New meta data may improve our own plan, but never replaces Claude's.
        better_data = self._meta_version() != self._planned_meta and (
            self._plan is None or self._plan.source == "local"
        )
        if self._plan and self._plan.source == "mira":
            if self._mira_shown != self._mira_now():
                self._show_plan(None)
                moved = True
        if not (moved or better_data) or planner is None or not (local or mulligan):
            return
        self._planned_meta = self._meta_version()
        quick = planner.quick_plan(
            state, matchup=self.matchup, my_deck=self.deck_watcher.deck, store=self.meta_store
        )
        if quick is None:
            # Nothing to offer: still never leave advice for an older board up.
            if self._plan is not None and not self._plan.provisional:
                self._show_plan(None)
            return
        quick.for_turn = state.turn
        quick.source = "local"
        quick.provisional = False
        if self._plan and self._plan.source == "mira" and not quick.lethal:
            return  # still the answer for this very position
        if quick.lethal:
            self._mark_first(quick)
        self._show_plan(quick)

    def _mark_first(self, plan: plan_mod.Plan) -> None:
        """Point at the first move of a winning line on the game itself, as Mira's moves are."""
        start = getattr(plan, "_first", None)
        request = mira.decision(self.state, self.deck_watcher.deck) if start else None
        source, target = start or (0, 0)
        index = request.find(source, target, -1) if request else None
        if index is not None:
            plan._move = request.plan(index)._move

    def _show_plan(self, plan: plan_mod.Plan | None) -> None:
        if plan is None and self._plan is None:
            return
        self._plan = plan
        if plan is not None:
            # Tag freshness so the panel can show a draft as a draft.
            plan._status = plan.status_for(self.state.turn, self.state.is_local_turn())
        self.overlay.set_plan(plan, self.card_db.by_name)
        if plan is not None:
            # What was on screen: lets a doubtful move be looked up after the match.
            log.info("Advice (%s%s) on turn %d: %s", plan.source, ", win" if plan.lethal else "", self.state.turn,
                     "; ".join(s.label() for s in plan.steps) or plan.summary)
            found = (self.card_db.by_name(s.card) for s in plan.steps)
            self.overlay.tiles.prefetch([c.card_id for c in found if c])
        self._next_marks = 0.0

    def _pump_plan_file(self) -> None:
        """Show state/plan.json when something else writes it (coach mode).

        A file left over from an earlier run, game or turn is ignored.
        """
        try:
            stat = plan_mod.PLAN_PATH.stat()
        except OSError:
            return
        if stat.st_mtime_ns == self._plan_stamp:
            return
        self._plan_stamp = stat.st_mtime_ns

        newest_allowed = max(self._started_wall, self._game_started_wall) - 2.0
        if stat.st_mtime < newest_allowed or not (self.state.in_game and not self.state.game_over):
            return
        loaded = plan_mod.load()
        if loaded is None:
            self._plan_stamp = None  # half written by the other side: retry
            return
        turn = self.state.turn
        next_turn_draft = loaded.provisional and loaded.for_turn == turn + 1
        if loaded.for_turn and loaded.for_turn != turn and not next_turn_draft:
            return
        self._show_plan(loaded)

    def _pump_mulligan_marks(self) -> None:
        """Draw the current Mira move or mulligan verdicts on the game.

        Verdicts come from the plan's keep/toss steps, matched to the offered
        cards by name. A card with no verdict gets no ring rather than a
        guessed one -- a confident mark on the wrong card is worse than none.
        """
        if self.ingame is None:
            return

        move = getattr(self._plan, "_move", None)
        if (move and self._live() and self.state.is_local_turn() and (self.state.options or self.state.choice_shown)
                and not self.state.in_mulligan and not self._log_stall_warned):
            if self.clock() >= self._next_marks:
                self._next_marks = self.clock() + .15
                if self._plan.choices:
                    self.ingame.show_choice([share for _, _, share in self._plan.choices], move[0][1])
                else:
                    self.ingame.show_move(*move)
                self._marks_shown = True
            return
        if not self.state.mulligan_open or self.state.game_over:
            if self._marks_shown:
                self.ingame.hide()
                self._marks_shown = False
            return

        if self._plan is None or self.clock() < self._next_marks:
            return
        self._next_marks = self.clock() + 1.0  # follows the window if it moves

        offered = [c.name if c else "" for c in self.state.mulligan_hand()]
        verdicts = getattr(self._plan, "_verdicts", None)
        if verdicts is not None:  # one per card, so two copies can differ
            if len(verdicts) == len(offered):
                self.ingame.show_mulligan(verdicts)
                self._marks_shown = True
            return

        verdicts_by_name = {
            step.card: (step.action == "keep")
            for step in self._plan.steps
            if step.action in plan_mod.MULLIGAN_ACTIONS
        }
        marks = [verdicts_by_name.get(name) for name in offered]
        if not marks or any(m is None for m in marks):
            return  # plan doesn't cover this hand -- probably stale

        self.ingame.show_mulligan([bool(m) for m in marks])
        self._marks_shown = True

    # -- advice ------------------------------------------------------------

    def _mira_now(self):
        """What Mira can be asked at this moment: the opening hand or a move."""
        ask = mira.mulligan if self.state.in_mulligan else mira.decision
        return ask(self.state, self.deck_watcher.deck)

    def _auto_mira(self):
        if not (self.config.hearthmagician_dir and self.config.mira_auto and self._live()) or self._mira_broken:
            return
        if self._mira_pending or self._request or self.catching_up:
            return
        if self._mira_checked == self._rendered or self.clock() - self._board_changed_at < FLUSH_AFTER:
            return
        self._mira_checked = self._rendered
        if self._plan and self._plan.source != "local":
            return
        request = self._mira_now()
        if request:
            self._start_mira(request)

    def request_mira(self) -> None:
        if self._mira_pending is not None or self._request is not None:
            self.overlay.set_status("Waiting for advice", "dim")
            return
        request = None if self.catching_up else self._mira_now()
        if request is None:
            self.overlay.set_status("Mira needs legal moves on your Standard turn", "warn")
            return
        self._start_mira(request)

    def _start_mira(self, request):
        self._search_ticket += 1
        self._mira_broken = False
        self._mira_pending = (self._games, request, self._plan)
        self.overlay.set_status("Mira is thinking" if self._mira_policy else "Loading Mira locally…", "dim")

        def score():
            try:
                if self._mira_policy is None:
                    self._mira_policy = mira.Policy(Path(self.config.hearthmagician_dir),
                                                     self.config.mira_device)
                self._mira_results.put(self._mira_policy.judge(request))
            except Exception:
                log.exception("Mira inference failed")
                self._mira_results.put(None)

        threading.Thread(target=score, daemon=True).start()

    def _pump_mira(self):
        if self._mira_pending is None or self._mira_results.empty():
            return
        judged = self._mira_results.get()
        game, request, previous = self._mira_pending
        self._mira_pending = None
        replaced = self._plan is not previous and self._plan is not None and self._plan.source != "local"
        winning = self._plan is not None and self._plan.lethal and not self.state.choice
        if judged is None:
            # Without a model, every further move would try to load it again.
            self._mira_broken = self._mira_policy is None
            self.overlay.set_status("Mira unavailable — see state/app.log", "warn")
        elif game != self._games or replaced or self._request or request != self._mira_now():
            self.overlay.set_status("Position changed — ask Mira again", "dim")
        else:
            self._mira_shown = request
            log.info("Mira verified current legal move on turn %d among %d candidates",
                     self.state.turn, len(request.steps))
            if not winning:  # a proven win stays up; the search may still show a surer way to it
                self._show_plan(request.advice(judged))
            where = "GPU" if self._mira_policy.device == "cuda" else "CPU"
            self.overlay.set_status(f"Mira · local {where}", "good")
            self._their_cards = judged.hand
            if judged.win is not None:
                self._win_history.append((self.state.turn, judged.win))
                self._show_win()
            self._step("prediction", self._refresh_matchup)
            request.prefer = judged.index
            if request.blocked and not self.state.choice and len(request.steps) > 1:
                log.info("No whole-turn search on turn %d: %s", self.state.turn, request.blocked)
            if request.search and self.config.mira_legend:
                if self._legend is None:
                    self._legend = mira.Legend(self._mira_policy.search_server, self._search_results.put)
                self._legend.submit(self._search_ticket, self._games, request)
                self.overlay.set_status(f"Mira · local {where} · thinking further", "good")

    def _show_win(self) -> None:
        show = getattr(self.overlay, "set_win", None)
        if show is not None:
            show(list(self._win_history))

    def _pump_search(self):
        if self._search_results.empty():
            return
        ticket, game, request, found = self._search_results.get()
        if found is None:
            if ticket == self._search_ticket and self._plan and self._plan.source == "mira":
                self.overlay.set_status("Legend failed — showing Mira's move", "warn")
            return
        if (ticket != self._search_ticket or game != self._games or self._request
                or not self._plan or request != self._mira_now()
                or not (self._plan.source == "mira" or self._plan.lethal and found["mode"] == "lethal")):
            return
        self._mira_searched = request, found
        plan = request.line(found)
        plan.replies = [(name, share) for card, share in plan.replies if (name := self._name(card))]
        self._show_plan(plan)
        self.overlay.set_status("Legend · whole turn checked", "good")
        log.info("Legend %s verified on turn %d", found["mode"], self.state.turn)

    def request_advice(self, question: str) -> None:
        if self._request is not None:
            self.overlay.set_status("Already waiting on Claude", "warn")
            return
        if not self.state.in_game or self.state.local_player_id is None:
            self.overlay.set_status("No game state yet", "warn")
            return
        if self.state.game_over:
            self.overlay.set_status("The game is over", "warn")
            return
        if self.catching_up:
            self.overlay.set_status("Still reading the log — ask again in a second", "warn")
            return

        route = None if self.config.use_claude == "off" else self.advisor.route()
        if route is None:
            path = snapshot.write(self.state, self.deck_watcher.deck, self.matchup)
            self._snapshot_signature = snapshot.signature(self.state)
            if self.config.use_claude == "off":
                why = "COACH MODE — Claude is off."
            else:
                why = "No way to reach Claude. Run: python main.py --check"
            self.overlay.set_advice(
                f"{why}\n\nTurn {self.state.turn} state written to:\n{path}\n\n"
                "Ask Claude Code to read that file and call the play.",
                "dim",
            )
            self.overlay.set_status(f"Snapshot written (turn {self.state.turn})", "accent")
            return

        frame = None
        if self.config.vision_fallback and route == "api":
            frame = self.capture.capture_now("advice")

        job = self.advisor.prepare(
            self.state,
            self.deck_watcher.deck,
            self.matchup,
            question=question,
            frame_path=frame,
            route=route,
        )
        self._request_count += 1
        self._request = _Request(
            ident=self._request_count,
            game=self._games,
            turn=self.state.turn,
            mulligan=self.state.in_mulligan,
            local=self.state.is_local_turn(),
            board=self._board_key(),
            cancel=threading.Event(),
        )
        self.overlay.set_status("Asking Claude...", "accent")
        self._set_thinking(True)
        threading.Thread(
            target=self._worker, args=(self._request, job), name="claude", daemon=True
        ).start()

    def _worker(self, request: _Request, job: Job) -> None:
        try:
            if job.frame_path is not None:
                self.capture.wait(job.frame_path)
            advice = self.advisor.send(job, request.cancel)
        except Exception as exc:  # send() should not raise; never leave it pending
            log.error("Claude worker failed", exc_info=True)
            advice = Advice(text="", turn=job.turn, latency=0, error=f"Claude request failed: {exc}")
        self._results.put((request.ident, advice))

    def _moved_on(self, request: _Request) -> bool:
        state = self.state
        return (
            request.game != self._games
            or state.game_over
            or not state.in_game
            or request.turn != state.turn
            or request.mulligan != state.in_mulligan
            or request.local != state.is_local_turn()
        )

    def _cancel_request(self) -> None:
        if self._request is None:
            return
        self._request.cancel.set()
        self._request = None
        self._set_thinking(False)

    def _set_thinking(self, on: bool) -> None:
        show = getattr(self.overlay, "set_thinking", None)
        if show is None:
            return
        try:
            show(on, "Claude is thinking…" if on else "")
        except Exception:
            log.warning("set_thinking failed", exc_info=True)  # window closing

    def _pump_results(self) -> None:
        while True:
            try:
                ident, advice = self._results.get_nowait()
            except queue.Empty:
                return

            request = self._request
            if request is None or request.ident != ident:
                continue  # cancelled: the turn or the game moved on
            self._request = None
            self._set_thinking(False)
            if self._moved_on(request):
                self.overlay.set_status("Late Claude answer discarded", "dim")
                continue
            if not advice.ok:
                self.overlay.set_advice(advice.error, "bad")
                self.overlay.set_status("Claude request failed", "bad")
                continue

            cached = f", {advice.cached_tokens} cached" if advice.cached_tokens else ""
            self.overlay.set_usage(f"{advice.input_tokens} in{cached} / {advice.output_tokens} out")
            if request.board != self._board_key():
                # You have played something since asking: this line is for an
                # older board, so it must not sit in the plan panel.
                self.overlay.set_advice(
                    f"Claude answered for the board before your last move:\n{advice.text}", "dim"
                )
                self.overlay.set_status("Board changed — press Ask for a new line", "warn")
                continue

            self.overlay.set_advice(advice.text)
            self.overlay.set_status(f"Advice for turn {advice.turn} ({advice.latency:.1f}s)", "good")
            plan = advice.plan
            if plan is not None:
                # What the app knows beats what the model says.
                plan.for_turn = request.turn
                plan.provisional = not (request.local or request.mulligan)
                plan.source = "claude"
                self._show_plan(plan)
                self._save_plan(plan)

    def _save_plan(self, plan: plan_mod.Plan) -> None:
        data = asdict(plan)
        try:
            snapshot.atomic_write(plan_mod.PLAN_PATH, json.dumps(data, indent=2))
            self._plan_stamp = plan_mod.PLAN_PATH.stat().st_mtime_ns  # already shown
        except OSError:
            log.warning("could not write plan.json", exc_info=True)

    def _maybe_auto_advise(self) -> None:
        if self.config.hearthmagician_dir and self.config.mira_auto:
            return
        if self.config.use_claude != "auto" or not self._live():
            return
        if self._request is not None or not self.state.is_local_turn():
            return
        if self.state.turn <= self._advised_turn or self.state.in_mulligan:
            return
        # Let the draw and start-of-turn triggers land first.
        if self.clock() - self._board_changed_at < SETTLE_AFTER or self.advisor.rate_limited():
            return
        self._advised_turn = self.state.turn
        self.request_advice("")

    # -- window, capture, health -------------------------------------------

    def _check_log_stalled(self) -> None:
        """Warn when Hearthstone has stopped writing Power.log.

        The game caps total log size and then goes quiet -- no rotation, no
        restart, no error. Without this check the overlay just silently freezes
        on a stale position, which is worse than showing nothing.
        """
        now = self.clock()
        if now < self._next_stall_check:
            return
        self._next_stall_check = now + 1.0
        session = self.power_log.session_dir
        if session is None or not self.state.in_game or self.state.game_over:
            self._log_stall_warned = False
            return
        try:
            stat = (session / "Power.log").stat()
        except OSError:
            return
        age = time.time() - stat.st_mtime
        if age <= 90:
            self._log_stall_warned = False
        elif not self._log_stall_warned:
            self._log_stall_warned = True
            self.overlay.set_status(
                f"Power.log stopped {int(age)}s ago ({stat.st_size / 1_000_000:.1f} MB) "
                "— restart Hearthstone (see --check)",
                "bad",
            )

    def _pump_capture(self) -> None:
        if self.config.capture_enabled and self.state.in_game and not self.state.game_over:
            self.capture.tick()

    def _maybe_calibration_shot(self) -> None:
        """Grab one clean frame the moment each of your turns begins.

        Taken before you touch anything, so cards are at rest -- which is what
        the coordinate mapping for in-game arrows has to be measured from. The
        hand size is in the filename because card spacing depends on it.
        """
        if not (self.config.capture_calibration and self._live()):
            return

        # The mulligan is the simplest layout to map -- 3 or 4 cards, evenly
        # spaced and centred -- so it gets its own frame.
        #
        # The log enters the mulligan step while the client is still on the
        # "Finding Opponent" screen, so capturing immediately catches the queue
        # animation instead of the cards. Wait for the deal to finish.
        if self.state.in_mulligan:
            if self._calib_mulligan:
                return
            if self._mulligan_seen_at is None:
                self._mulligan_seen_at = self.clock()
                return
            if self.clock() - self._mulligan_seen_at < 4.0:
                return
            self._calib_mulligan = True
            offered = len(self.state.mulligan_hand())
            self.capture.capture_calibration(f"mulligan_cards{offered}")
            return
        self._mulligan_seen_at = None

        if not self.state.is_local_turn() or self.state.turn == self._calib_turn:
            return
        self._calib_turn = self.state.turn

        hand = self.state.hand_size(self.state.local_player_id)
        board = len(self.state.board(self.state.local_player_id))
        path = self.capture.capture_calibration(
            f"t{self.state.turn:02d}_hand{hand}_board{board}"
        )
        if path is not None:
            self.overlay.set_status(f"Calibration frame: {path.name}", "accent")

    def _pump_dock(self) -> None:
        """Keep the overlay glued to the Hearthstone window.

        Docking beside the game rather than on top of it means nothing is ever
        occluded -- the failure mode of a true in-game overlay is covering the
        card you were told to click.
        """
        if self.config.overlay_dock not in ("left", "right"):
            return
        now = self.clock()
        if now - self._last_dock < 1.5:
            return
        self._last_dock = now

        region = find_hearthstone_window()
        if region is None:
            return

        width = self.overlay.root.winfo_width() or 460
        screen_w = self.overlay.root.winfo_screenwidth()

        if self.config.overlay_dock == "left":
            x = region["left"] - width
            if x < 0:  # no room on the left, fall back to the right edge
                x = min(region["left"] + region["width"], screen_w - width)
        else:
            x = region["left"] + region["width"]
            if x + width > screen_w:
                x = max(0, region["left"] - width)

        y = max(0, region["top"])
        height = max(400, region["height"])
        geometry = f"{width}x{height}+{x}+{y}"
        if geometry != self._docked_geometry:
            self._docked_geometry = geometry
            self.overlay.root.geometry(geometry)


def _setup_logging() -> None:
    """Tracebacks go to state/app.log, one rotation."""
    log.setLevel(logging.INFO)
    path = str(APP_LOG_PATH.resolve())
    for handler in list(log.handlers):
        if getattr(handler, "baseFilename", None) == path:
            return
        log.removeHandler(handler)
        handler.close()
    APP_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        APP_LOG_PATH, maxBytes=1_000_000, backupCount=1, encoding="utf-8", delay=True
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    log.addHandler(handler)
