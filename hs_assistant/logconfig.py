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

# What each section must say. Anything else in the file -- extra sections,
# extra keys -- belongs to another tool and is left alone.
REQUIRED = {section: {"FilePrinting": "True"} for section in SECTIONS}
REQUIRED["Power"]["Verbose"] = "True"


def render() -> str:
    return "\n".join(_TEMPLATE.format(section=s) for s in SECTIONS)


def _read(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8-sig", errors="replace")
    except OSError:
        return ""


def _parse(text: str) -> dict[str, dict[str, str]]:
    """{section: {lowercased key: lowercased value}}."""
    sections: dict[str, dict[str, str]] = {}
    current: dict[str, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], {})
        elif current is not None and "=" in line and not line.startswith((";", "#")):
            key, _, value = line.partition("=")
            current[key.strip().lower()] = value.strip().lower()
    return sections


def _set_keys(text: str, section: str, values: dict[str, str]) -> str:
    """Set keys inside one section, preserving every other line."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    header = next((i for i, l in enumerate(lines) if l.strip() == f"[{section}]"), None)
    if header is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"[{section}]")
        header = len(lines) - 1

    for key, value in values.items():
        end = next(
            (i for i in range(header + 1, len(lines)) if lines[i].strip().startswith("[")),
            len(lines),
        )
        matches = [
            i for i in range(header + 1, end)
            if lines[i].partition("=")[0].strip().lower() == key.lower() and "=" in lines[i]
        ]
        if matches:
            for i in matches:
                lines[i] = f"{key}={value}"
        else:
            while end > header + 1 and not lines[end - 1].strip():
                end -= 1
            lines.insert(end, f"{key}={value}")
    return newline.join(lines) + newline


def enabled_sections(path: Path) -> set[str]:
    """Sections currently writing to file, per an existing log.config."""
    return {
        name for name, keys in _parse(_read(path)).items()
        if keys.get("fileprinting") == "true"
    }


def problems(path: Path) -> list[str]:
    """What stops the log feed from being complete. Empty when all is well."""
    if not path.exists():
        return ["log.config does not exist"]
    sections = _parse(_read(path))
    return [
        f"[{name}] needs {key}={value}"
        for name, wanted in REQUIRED.items()
        for key, value in wanted.items()
        if sections.get(name, {}).get(key.lower()) != value.lower()
    ]


def is_installed(path: Path) -> bool:
    """True when every section we need is on. Extra sections are fine."""
    return not problems(path)


def _backup(path: Path) -> None:
    path.with_name(path.name + ".bak").write_bytes(path.read_bytes())


def install(path: Path) -> bool:
    """Add or repair our sections. Returns True if the file changed.

    Other sections are kept -- Hearthstone Deck Tracker writes its own -- and
    the previous file is backed up first.
    """
    if is_installed(path):
        return False

    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(render(), encoding="utf-8")
        return True

    _backup(path)
    text = _read(path)
    for name, wanted in REQUIRED.items():
        if name not in _parse(text):
            text = _set_keys(text, name, {"LogLevel": "1", "FilePrinting": "True",
                                          "ConsolePrinting": "False", "ScreenPrinting": "False",
                                          "Verbose": "True"})
        else:
            text = _set_keys(text, name, wanted)
    path.write_bytes(text.encode("utf-8"))
    return True


# -- client.config: Hearthstone's log size cap --------------------------------

SIZE_KEY = "FileSizeLimit.Int"


def client_config_path(hearthstone_dir: str | Path) -> Path:
    return Path(hearthstone_dir) / "client.config"


def size_limit(hearthstone_dir: str | Path) -> str | None:
    """The configured [Log] size limit ("-1" = unlimited), or None if unset."""
    sections = _parse(_read(client_config_path(hearthstone_dir)))
    return sections.get("Log", {}).get(SIZE_KEY.lower())


def unlimit_logs(hearthstone_dir: str | Path) -> bool:
    """Remove the log size cap (what Deck Tracker does). True if changed.

    Only ever called for the explicit --unlimit-logs flag. The install folder
    may need administrator rights; OSError is left to the caller.
    """
    if size_limit(hearthstone_dir) == "-1":
        return False
    path = client_config_path(hearthstone_dir)
    if path.exists():
        _backup(path)
    path.write_bytes(_set_keys(_read(path), "Log", {SIZE_KEY: "-1"}).encode("utf-8"))
    return True
