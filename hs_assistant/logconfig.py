"""Install log.config so Hearthstone writes the logs we need.

Hearthstone only emits Power.log / Zone.log / Decks.log when a log.config file
exists at %LOCALAPPDATA%\\Blizzard\\Hearthstone\\log.config. This is the
mechanism Blizzard added for deck trackers.

Hearthstone reads this file once at startup, so the game must be restarted
after installing it.
"""

from __future__ import annotations

from pathlib import Path

# Power  -> full game state (entities, zones, tags). The core feed.
# Decks  -> the deckstring of the deck you queued with.
# LoadingScreen -> game mode / scene transitions, so we know when a match starts.
#
# Zone is deliberately NOT enabled. It duplicates information Power already
# carries, and it is *larger* than Power.log -- Hearthstone stops writing logs
# once they hit a size cap (silently, without rotating or restarting), so an
# unnecessary section costs you the whole feed part-way through a session.
SECTIONS = ("Power", "Decks", "LoadingScreen")

_TEMPLATE = """[{section}]
LogLevel=1
FilePrinting=True
ConsolePrinting=False
ScreenPrinting=False
Verbose=True
"""


def render() -> str:
    return "\n".join(_TEMPLATE.format(section=s) for s in SECTIONS)


def enabled_sections(path: Path) -> set[str]:
    """Sections currently writing to file, per an existing log.config."""
    if not path.exists():
        return set()
    current: str | None = None
    enabled: set[str] = set()
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
        elif current and line.lower().replace(" ", "") == "fileprinting=true":
            enabled.add(current)
    return enabled


def is_installed(path: Path) -> bool:
    """True only for an exact match of the sections we want.

    Extra sections are treated as "not installed" rather than ignored: every
    enabled section eats into Hearthstone's log size budget, and when that runs
    out the game stops logging entirely -- so a stray Zone section costs you
    the Power.log feed mid-session.
    """
    return enabled_sections(path) == set(SECTIONS)


def install(path: Path) -> bool:
    """Write log.config. Returns True if the file changed.

    An existing file is backed up rather than silently overwritten -- another
    deck tracker may have put settings there.
    """
    if is_installed(path):
        return False

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_suffix(".config.bak")
        backup.write_bytes(path.read_bytes())

    path.write_text(render(), encoding="utf-8")
    return True
