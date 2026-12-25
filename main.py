"""Entry point for the Hearthstone assistant.

    python main.py --install-logs     add our sections to log.config, then restart Hearthstone
    python main.py --unlimit-logs     remove Hearthstone's log size cap
    python main.py --check            verify the setup without launching the UI
    python main.py                    run the overlay
    python main.py --replay <file>    parse a saved Power.log and dump the state
"""

from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path

from hs_assistant import cards, logconfig
from hs_assistant.config import Config
from hs_assistant.gamestate import GameState
from hs_assistant.logreader import newest_session_dir
from hs_assistant.powerlog import PowerLogParser


def cmd_install_logs(config: Config) -> int:
    path = config.log_config_path
    existed = path.exists()
    if logconfig.install(path):
        print(f"Wrote {path}")
        if existed:
            print(f"Other sections were kept; the old file is {path.name}.bak")
        print("Restart Hearthstone — it only reads this file at startup.")
    else:
        print(f"Already configured: {path}")
    return 0


def cmd_unlimit_logs(config: Config) -> int:
    if not config.hearthstone_dir:
        print("Hearthstone install not found — set hearthstone_dir in config.json.")
        return 1
    path = logconfig.client_config_path(config.hearthstone_dir)
    try:
        changed = logconfig.unlimit_logs(config.hearthstone_dir)
    except OSError as exc:
        print(f"Could not write {path}: {exc}")
        print("Run this command once from an administrator prompt.")
        return 1
    print(f"{'Removed the log size cap in' if changed else 'Already unlimited:'} {path}")
    if changed:
        print("Restart Hearthstone for it to take effect.")
    return 0


def cmd_check(config: Config) -> int:
    ok = True

    if config.load_error:
        ok = False
        print(f"config.json         : BROKEN, defaults in use — {config.load_error}")

    print(f"Hearthstone install : {config.hearthstone_dir or 'NOT FOUND'}")
    if not config.hearthstone_dir:
        ok = False
        print('                      -> set "hearthstone_dir" in config.json')

    problems = logconfig.problems(config.log_config_path)
    print(f"log.config          : {'MISSING or incomplete' if problems else 'installed'} "
          f"({config.log_config_path})")
    if problems:
        ok = False
        for problem in problems:
            print(f"                      {problem}")
        print("                      -> run: python main.py --install-logs")
    else:
        extra = logconfig.enabled_sections(config.log_config_path) - set(logconfig.SECTIONS)
        if extra:
            print(f"                      also on (another tool's, left alone): {', '.join(sorted(extra))}")

    if config.hearthstone_dir:
        limit = logconfig.size_limit(config.hearthstone_dir)
        if limit == "-1":
            print("Log size cap        : removed (client.config)")
        else:
            shown = f"{limit} (client.config)" if limit else "Hearthstone's default"
            print(f"Log size cap        : {shown} — logging can stop mid-session")
            print("                      -> optional: python main.py --unlimit-logs")

    session = newest_session_dir(config.logs_dir)
    print(f"Newest log session  : {session.name if session else 'NONE'}")

    if session:
        # Decks.log / LoadingScreen.log appear as soon as Hearthstone reaches the
        # menu, so they are the proof that log.config was picked up. Power.log is
        # only created once the first game starts -- absence is not a failure.
        menu_logs = [n for n in ("Decks.log", "LoadingScreen.log") if (session / n).exists()]
        power = session / "Power.log"

        if power.exists():
            print(f"  Power.log   : {power.stat().st_size:,} bytes")
        elif menu_logs:
            print("  Power.log   : not yet — created when you start your first game")
        else:
            print("  Power.log   : missing")

        if menu_logs:
            for name in menu_logs:
                print(f"  {name:<12}: {(session / name).stat().st_size:,} bytes")
            print("  log.config  : confirmed active (menu logs are being written)")
        else:
            print("  log.config  : NOT picked up — fully quit Hearthstone and relaunch")
            ok = False

    try:
        card_db = cards.load()
        print(f"Card database       : {len(card_db):,} cards")
    except Exception as exc:
        print(f"Card database       : FAILED ({exc})")
        ok = False

    try:
        _check_claude(config)
    except ImportError as exc:
        print(f"Python packages     : MISSING ({exc.name}) -> pip install -r requirements.txt")
        ok = False

    print(f"Screen capture      : frames {'on' if config.capture_enabled else 'off'}, "
          f"calibration {'on' if config.capture_calibration else 'off'}")

    print("\nReady." if ok else "\nSetup incomplete — see the items above.")
    return 0 if ok else 1


def _check_claude(config: Config) -> None:
    """Which way to Claude is available. Nothing is sent and nothing billed."""
    from hs_assistant import claude_cli
    from hs_assistant.advisor import Advisor

    advisor = Advisor(config)
    command = claude_cli.find_claude()
    print(f"API credential      : {'found' if advisor.has_api_credential() else 'none'}")
    print(f"Claude Code command : {command or 'not found'}")
    if config.use_claude == "off":
        print("Claude              : off — coach mode (the local plan still works)")
        return
    route = advisor.route()
    name = {
        "api": "Anthropic API",
        "claude_code": "Claude Code (uses your Claude usage limits)",
        None: "UNAVAILABLE — set ANTHROPIC_API_KEY, run `ant auth login`, or install Claude Code",
    }[route]
    when = "every turn" if config.use_claude == "auto" else "when you press Ask"
    print(f"Claude              : {name}" + (f"; {when}" if route else ""))
    print(f"Model               : {config.model} (effort={config.effort})")


def cmd_replay(config: Config, path: Path) -> int:
    if not path.exists():
        print(f"No such file: {path}")
        return 1

    card_db = cards.load()
    state = GameState(card_db)
    parser = PowerLogParser()

    lines = 0
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            lines += 1
            for event in parser.feed(line.rstrip("\n")):
                state.apply(event)
    for event in parser.flush():
        state.apply(event)

    me, them = state.local_player_id, state.opponent_player_id
    print(f"Parsed {lines:,} lines, {len(state.entities):,} entities.")
    print(f"In game: {state.in_game}   Turn: {state.turn}   Result: {state.result or 'n/a'}")
    print(f"You are player {me}; opponent is player {them}.")

    if me is None:
        print("\nCould not identify the local player — the log may predate log.config.")
        return 1

    print(f"\nYour class : {state.hero_class(me) or 'unknown'}")
    print(f"Your health: {state.hero_health(me)}   mana: {state.mana(me)}")
    print(f"Your hand  : {[c.name if c else '?' for c in state.hand(me)]}")
    print(f"Your board : {[m.describe() for m in state.board(me)]}")
    print(f"\nOpp class  : {state.hero_class(them) or 'unknown'}")
    print(f"Opp health : {state.hero_health(them)}")
    print(f"Opp board  : {[m.describe() for m in state.board(them)]}")
    revealed = [c.name for c in state.opponent_revealed_cards()]
    print(f"Opp seen   : {revealed}")
    return 0


def cmd_import_decks(path: Path) -> int:
    if not path.exists():
        print(f"No such file: {path}")
        return 1

    from hs_assistant import importer

    card_db = cards.load()
    definitions, warnings = importer.build(path.read_text(encoding="utf-8"), card_db)
    if not definitions:
        for warning in warnings:
            print(f"  ! {warning}")
        return 1

    target = importer.write(definitions)
    print(f"Wrote {len(definitions)} archetypes to {target}\n")
    for entry in definitions:
        print(f"{entry['class']:<13} {entry['name']}")
        print(f"  signature ({len(entry['signature'])}): {', '.join(entry['signature'][:6])}")
        if entry["threats"]:
            print(f"  play around  : {', '.join(entry['threats'])}")
    for warning in warnings:
        print(f"\n  ! {warning}")
    return 0


def cmd_calibrate(seconds: float, what: str = "mulligan") -> int:
    """Draw the computed mulligan spots over the live game so they can be checked.

    Green rings are the 3-card layout, red the 4-card one. Compare them against
    an actual mulligan and adjust the constants in geometry.py.
    """
    import tkinter as tk

    from hs_assistant.capture import find_hearthstone_window
    from hs_assistant.geometry import render_rect
    from hs_assistant.ingame import InGameOverlay

    region = find_hearthstone_window()
    if region is None:
        print("Hearthstone window not found — is the game running?")
        return 1

    rect = render_rect(region["width"], region["height"])
    print(f"client rect : {region['width']}x{region['height']} at "
          f"({region['left']},{region['top']})")
    print(f"render area : {rect.width}x{rect.height} at (+{rect.left},+{rect.top})")
    if rect.left or rect.top:
        print(f"              (pillarbox/letterbox bars detected)")

    root = tk.Tk()
    root.withdraw()
    overlay = InGameOverlay(root)
    overlay.show_debug_grid()

    print(f"\nRings drawn for {seconds:.0f}s. Green = 3-card layout, red = 4-card.")
    root.after(int(seconds * 1000), root.destroy)
    root.mainloop()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Hearthstone assistant")
    parser.add_argument("--install-logs", action="store_true", help="write log.config and exit")
    parser.add_argument(
        "--unlimit-logs",
        action="store_true",
        help="remove Hearthstone's log size cap (edits client.config) and exit",
    )
    parser.add_argument("--check", action="store_true", help="verify setup and exit")
    parser.add_argument("--replay", type=Path, help="parse a saved Power.log and print the state")
    parser.add_argument("--refresh-cards", action="store_true", help="force a card database download")
    parser.add_argument(
        "--import-decks",
        type=Path,
        metavar="FILE",
        help="build data/archetypes.json from a file of pasted decklists",
    )
    parser.add_argument("--effort", help="override effort: low|medium|high|xhigh|max")
    parser.add_argument("--model", help="override the Claude model id")
    parser.add_argument(
        "--no-api",
        action="store_true",
        help="coach mode: write state/current.txt instead of calling Claude (no API key needed)",
    )
    parser.add_argument(
        "--calibrate",
        nargs="?",
        const="mulligan",
        metavar="mulligan|hand",
        help="draw the computed card marks over the live game to check them",
    )
    parser.add_argument(
        "--calibrate-seconds", type=float, default=20.0,
        help="how long the calibration overlay stays up (default 20)",
    )
    args = parser.parse_args()

    config = Config.load()
    if args.no_api:
        config.use_claude = "off"
    if args.effort:
        config.effort = args.effort
    if args.model:
        config.model = args.model

    if args.refresh_cards:
        db = cards.load(force_refresh=True)
        print(f"Refreshed card database: {len(db):,} cards")
        return 0
    if args.calibrate is not None:
        return cmd_calibrate(args.calibrate_seconds, args.calibrate)
    if args.import_decks:
        return cmd_import_decks(args.import_decks)
    if args.install_logs or args.unlimit_logs:
        status = cmd_install_logs(config) if args.install_logs else 0
        if args.unlimit_logs:
            status = cmd_unlimit_logs(config) or status
        return status
    if args.check:
        return cmd_check(config)
    if args.replay:
        return cmd_replay(config, args.replay)

    # Importing the app pulls in tkinter, so keep it out of the CLI paths.
    from hs_assistant.app import Assistant

    if not logconfig.is_installed(config.log_config_path):
        print("log.config is not installed. Run:  python main.py --install-logs")
        print("Then restart Hearthstone and try again.\n")

    if config.use_claude == "off":
        from hs_assistant.config import STATE_DIR

        print("COACH MODE — no API calls will be made.")
        print(f"Live game state is written to: {STATE_DIR / 'current.txt'}\n")

    Assistant(config).run()
    return 0


def _launch() -> int:
    if sys.stderr is None:  # pythonw: no console, so keep output in a file
        from hs_assistant.config import STATE_DIR

        STATE_DIR.mkdir(parents=True, exist_ok=True)
        sys.stdout = sys.stderr = (STATE_DIR / "console.log").open(
            "w", encoding="utf-8", buffering=1
        )
        try:
            return main()
        except Exception as exc:
            traceback.print_exc()
            _error_box(f"{type(exc).__name__}: {exc}\n\nDetails: {STATE_DIR / 'console.log'}")
            return 1
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # odd console code pages
    return main()


def _error_box(text: str) -> None:
    import tkinter
    from tkinter import messagebox

    root = tkinter.Tk()
    root.withdraw()
    messagebox.showerror("HS Assistant could not start", text)
    root.destroy()


if __name__ == "__main__":
    sys.exit(_launch())
