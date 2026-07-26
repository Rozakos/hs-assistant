"""Orchestrator: owns the log feeds, the state machine, and the overlay.

`tick()` is called from the tkinter event loop and must never block. Claude
calls run on a worker thread and post their results back through a queue.
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import cards, logconfig, plan as plan_mod, snapshot
from .cards import clean_card_text
from .advisor import Advice, Advisor
from .capture import ScreenCapture, find_hearthstone_window
from .config import Config
from .decks import DeckWatcher, TrackedDeck
from .gamestate import GameState
from .ingame import InGameOverlay
from .logreader import LogTailer, newest_session_dir
from .matchup import ArchetypeMatcher, Matchup
from .overlay import Overlay
from .powerlog import PowerLogParser

TICK_MS = 300


@dataclass
class _Request:
    question: str
    frame: Path | None


class Assistant:
    def __init__(self, config: Config):
        self.config = config
        self.card_db = cards.load()

        self.state = GameState(self.card_db)
        self.parser = PowerLogParser()
        self.deck_watcher = DeckWatcher(self.card_db)
        self.matcher = ArchetypeMatcher()
        self.advisor = Advisor(config)
        self.capture = ScreenCapture(config.capture_interval, config.capture_keep_frames)

        self.power_log = LogTailer(config.logs_dir, "Power.log")
        self.decks_log = LogTailer(config.logs_dir, "Decks.log", from_start=True)

        self.matchup = Matchup()
        self.auto_advise = config.auto_advise
        self._results: queue.Queue[Advice] = queue.Queue()
        self._pending = False
        self._advised_turn = -1
        self._session_started = False
        self._snapshot_signature: tuple | None = None
        self._plan_stamp: int | None = None
        self._last_dock = 0.0
        self._docked_geometry = ""
        self._calib_turn = -1
        self._calib_mulligan = False
        self._mulligan_seen_at: float | None = None
        self._log_stall_warned = False

        self.overlay = Overlay(
            geometry=config.overlay_geometry,
            opacity=config.overlay_opacity,
            on_ask=self.request_advice,
            on_toggle_auto=self._set_auto,
        )
        self.overlay.auto_var.set(self.auto_advise)
        self.overlay.describe_card = self._describe_card

        # Marks drawn on the cards themselves. Only the mulligan is mapped so
        # far; the in-game hand fans along an arc and is not calibrated yet.
        try:
            self.ingame = InGameOverlay(self.overlay.root)
        except Exception:
            self.ingame = None  # never let a cosmetic overlay break the tracker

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
        self.overlay.after(TICK_MS, self._tick)
        self.overlay.run()
        self.shutdown()

    def shutdown(self) -> None:
        if self.ingame is not None:
            self.ingame.hide()
        self.power_log.close()
        self.decks_log.close()
        self.capture.close()

    def _check_prerequisites(self) -> None:
        if not self.config.use_api:
            self.overlay.set_matchup("COACH MODE — writing state/current.txt")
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
        self.auto_advise = enabled

    # -- main loop ---------------------------------------------------------

    def _tick(self) -> None:
        try:
            self._pump_decks()
            self._pump_power()
            self._check_log_stalled()
            self._pump_capture()
            self._maybe_calibration_shot()
            self._pump_dock()
            self._pump_plan()
            self._pump_mulligan_marks()
            self._pump_results()
            self._maybe_auto_advise()
        except Exception as exc:  # keep the overlay alive through any hiccup
            self.overlay.set_status(f"Tick error: {exc}", "bad")
        finally:
            self.overlay.after(TICK_MS, self._tick)

    def _pump_decks(self) -> None:
        lines = self.decks_log.read_available()
        if not lines:
            return
        deck = self.deck_watcher.feed_all(lines)
        if deck is not None:
            self._show_deck(deck)
            self.overlay.set_status(f"Loaded deck: {deck.name}", "good")

    def _pump_power(self) -> None:
        lines = self.power_log.read_available()
        if not lines:
            return

        was_in_game = self.state.in_game
        for line in lines:
            for event in self.parser.feed(line):
                self.state.apply(event)
        for event in self.parser.flush():
            self.state.apply(event)

        if self.state.in_game and not was_in_game:
            self._on_game_start()

        self._refresh_matchup()
        self._refresh_deck_panel()
        self._maybe_snapshot()

        if self.state.game_over and self._session_started:
            self._on_game_end()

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
        self._snapshot_signature = current
        snapshot.write(self.state, self.deck_watcher.deck, self.matchup)

    def _check_log_stalled(self) -> None:
        """Warn when Hearthstone has stopped writing Power.log.

        The game caps total log size and then goes quiet -- no rotation, no
        restart, no error. Without this check the overlay just silently freezes
        on a stale position, which is worse than showing nothing.
        """
        session = newest_session_dir(self.config.logs_dir)
        if session is None:
            return
        power = session / "Power.log"
        try:
            age = time.time() - power.stat().st_mtime
            size_mb = power.stat().st_size / 1_000_000
        except OSError:
            return

        stalled = age > 90 and self.state.in_game and not self.state.game_over
        if stalled and not self._log_stall_warned:
            self._log_stall_warned = True
            self.overlay.set_status(
                f"Power.log stopped {int(age)}s ago ({size_mb:.1f} MB) — restart Hearthstone",
                "bad",
            )
        elif not stalled:
            self._log_stall_warned = False

    def _pump_capture(self) -> None:
        if self.config.capture_enabled and self.state.in_game and not self.state.game_over:
            self.capture.tick()

    def _maybe_calibration_shot(self) -> None:
        """Grab one clean frame the moment each of your turns begins.

        Taken before you touch anything, so cards are at rest -- which is what
        the coordinate mapping for in-game arrows has to be measured from. The
        hand size is in the filename because card spacing depends on it.
        """
        if not (self.config.capture_calibration and self.state.in_game):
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
                self._mulligan_seen_at = time.monotonic()
                return
            if time.monotonic() - self._mulligan_seen_at < 4.0:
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
        now = time.monotonic()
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

    def _pump_mulligan_marks(self) -> None:
        """Draw keep/toss rings on the cards themselves during the mulligan.

        Verdicts come from the plan's keep/toss steps, matched to the offered
        cards by name. A card with no verdict gets no ring rather than a
        guessed one -- a confident mark on the wrong card is worse than none.
        """
        if self.ingame is None:
            return

        if not self.state.in_mulligan:
            self.ingame.hide()
            return

        plan = plan_mod.load()
        if plan is None:
            return

        verdicts_by_name = {
            step.card: (step.action == "keep")
            for step in plan.steps
            if step.action in plan_mod.MULLIGAN_ACTIONS
        }
        if not verdicts_by_name:
            return

        offered = [c.name if c else "" for c in self.state.mulligan_hand()]
        marks = [verdicts_by_name.get(name) for name in offered]
        if any(m is None for m in marks):
            return  # plan doesn't cover this hand -- probably stale

        self.ingame.show_mulligan([bool(m) for m in marks])

    def _pump_plan(self) -> None:
        """Re-render the step list when state/plan.json changes on disk.

        Watching the file rather than only accepting plans in-process means
        coach mode works: anything that writes the file drives the UI.
        """
        try:
            stamp = plan_mod.PLAN_PATH.stat().st_mtime_ns
        except OSError:
            return
        if stamp == self._plan_stamp:
            return
        self._plan_stamp = stamp

        loaded = plan_mod.load()
        if loaded is not None:
            # Tag freshness so the panel can show a draft as a draft.
            loaded._status = loaded.status_for(self.state.turn, self.state.is_local_turn())
            self.overlay.set_plan(loaded, self.card_db.by_name)
            self.overlay.tiles.prefetch(
                [c.card_id for c in (self.card_db.by_name(s.card) for s in loaded.steps) if c]
            )

    def _pump_results(self) -> None:
        while True:
            try:
                advice = self._results.get_nowait()
            except queue.Empty:
                return

            self._pending = False
            if not advice.ok:
                self.overlay.set_advice(advice.error, "bad")
                self.overlay.set_status("Claude request failed", "bad")
                continue

            self.overlay.set_advice(advice.text)
            self.overlay.set_status(f"Advice for turn {advice.turn} ({advice.latency:.1f}s)", "good")
            cached = f", {advice.cached_tokens} cached" if advice.cached_tokens else ""
            self.overlay.set_usage(f"{advice.input_tokens} in{cached} / {advice.output_tokens} out")

    def _maybe_auto_advise(self) -> None:
        if not (self.auto_advise and self.state.in_game and not self.state.game_over):
            return
        if self._pending or self.state.local_player_id is None:
            return
        if not self.state.is_local_turn() or self.state.turn <= self._advised_turn:
            return
        if self.advisor.rate_limited():
            return
        self._advised_turn = self.state.turn
        self.request_advice("")

    # -- game events -------------------------------------------------------

    def _on_game_start(self) -> None:
        self._session_started = True
        self._calib_mulligan = False
        self._mulligan_seen_at: float | None = None
        self._advised_turn = -1
        self.matchup = Matchup()
        self.matcher.reload()
        if self.config.capture_enabled:
            self.capture.start_session("game")
        self.overlay.set_status("Game started", "good")
        self.overlay.set_advice("Game started. Waiting for the board to develop.", "dim")

    def _on_game_end(self) -> None:
        self._session_started = False
        result = self.state.result or "ended"
        level = {"WON": "good", "LOST": "bad"}.get(result, "dim")
        self.overlay.set_status(f"Game {result.lower()}", level)

    def _refresh_matchup(self) -> None:
        opponent = self.state.opponent_player_id
        if opponent is None:
            return
        self.matchup = self.matcher.identify(
            self.state.hero_class(opponent),
            self.state.opponent_revealed_cards(),
        )
        their_health, their_armor = self.state.hero_health(opponent)
        armor = f" +{their_armor}" if their_armor else ""
        label = self.matchup.describe()
        if self.state.in_game:
            label = f"vs {label}  —  {their_health}{armor} hp"
        self.overlay.set_matchup(label)
        self._refresh_opponent_panel()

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
        self.overlay.set_opponent_cards(rows, header)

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
        self.overlay.set_deck(
            [(card.card_id, card.short(), count, "normal") for card, count in rows], header
        )
        # Warm the art cache for the whole list, not just the visible rows.
        self.overlay.tiles.prefetch(list(deck.counts))

    # -- advice ------------------------------------------------------------

    def request_advice(self, question: str) -> None:
        if self._pending:
            self.overlay.set_status("Already waiting on Claude", "warn")
            return
        if not self.state.in_game or self.state.local_player_id is None:
            self.overlay.set_status("No game state yet", "warn")
            return

        if not self.config.use_api:
            path = snapshot.write(self.state, self.deck_watcher.deck, self.matchup)
            self._snapshot_signature = snapshot.signature(self.state)
            self.overlay.set_advice(
                f"COACH MODE — no API call made.\n\n"
                f"Turn {self.state.turn} state written to:\n{path}\n\n"
                "Ask Claude Code to read that file and call the play.",
                "dim",
            )
            self.overlay.set_status(f"Snapshot written (turn {self.state.turn})", "accent")
            return

        frame = None
        if self.config.vision_fallback:
            frame = self.capture.capture_now("advice")

        self._pending = True
        self.overlay.set_status("Asking Claude...", "accent")
        threading.Thread(
            target=self._worker,
            args=(_Request(question=question, frame=frame),),
            daemon=True,
        ).start()

    def _worker(self, request: _Request) -> None:
        advice = self.advisor.ask(
            self.state,
            self.deck_watcher.deck,
            self.matchup,
            question=request.question,
            frame_path=request.frame,
        )
        self._results.put(advice)
