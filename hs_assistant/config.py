"""Configuration: paths, model settings, capture settings.

Values are read from config.json in the project root if it exists, otherwise
from the defaults below. Environment variables override both.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, asdict
from pathlib import Path

try:
    import winreg
except ImportError:  # tests and tooling also run off Windows
    winreg = None

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.json"
DATA_DIR = PROJECT_ROOT / "data"
CAPTURE_DIR = PROJECT_ROOT / "captures"
STATE_DIR = PROJECT_ROOT / "state"


def _find_hearthstone_install() -> Path | None:
    """Locate the Hearthstone install directory via the uninstall registry key."""
    if winreg is None:
        return None
    for hive, key in (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Hearthstone"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Hearthstone"),
    ):
        try:
            with winreg.OpenKey(hive, key) as handle:
                location, _ = winreg.QueryValueEx(handle, "InstallLocation")
                path = Path(location)
                if path.is_dir():
                    return path
        except OSError:
            continue

    for guess in (
        Path(r"C:\Program Files (x86)\Hearthstone"),
        Path(r"C:\Program Files\Hearthstone"),
        Path(r"D:\Blizzard\Hearthstone"),
    ):
        if guess.is_dir():
            return guess
    return None


USE_CLAUDE = ("off", "ask", "auto")
CLAUDE_VIA = ("auto", "api", "claude_code")


@dataclass
class Config:
    # --- paths -------------------------------------------------------------
    hearthstone_dir: str = ""
    """Install directory. Its Logs/ subfolder is where Power.log appears."""
    hearthmagician_dir: str = ""
    """Optional path to a trusted HearthMagician checkout, including its weights."""
    mira_auto: bool = False
    mira_legend: bool = False
    mira_device: str = "auto"
    """auto (the graphics card when torch can use it), cpu or gpu."""

    # --- Claude ------------------------------------------------------------
    use_claude: str = "ask"
    """off | ask | auto. off = never call Claude (coach mode: read
    state/current.txt yourself). ask = only when you press Ask. auto = each of
    your turns. The instant local plan is shown in every mode."""
    claude_via: str = "auto"
    """auto | api | claude_code. auto = the API if a credential is found,
    otherwise the `claude` command with your own Claude Code login."""
    model: str = "claude-opus-5-6"
    effort: str = "low"
    """low | medium | high | xhigh | max. Higher = better lines, more latency."""
    max_tokens: int = 16000
    request_timeout: float = 60.0

    # --- behaviour ---------------------------------------------------------
    min_seconds_between_calls: float = 8.0
    """Rate limit so a burst of log events can't spam Claude."""

    # --- screen capture ----------------------------------------------------
    capture_enabled: bool = False
    capture_interval: float = 5.0
    """Seconds between frames while a game is in progress."""
    capture_keep_frames: int = 400
    """Ring buffer size per session; oldest frames are deleted beyond this."""
    capture_calibration: bool = False
    """Save one clean frame at the start of each of your turns, for working out
    in-game arrow coordinates."""

    vision_fallback: bool = False
    """Attach the latest frame to Claude requests. Costs a lot more tokens."""

    # --- overlay -----------------------------------------------------------
    overlay_opacity: float = 0.92
    overlay_geometry: str = "380x560+40+40"
    """Fallback position, used when docking is off or Hearthstone isn't found."""

    overlay_dock: str = "left"
    """left | right | none. Snap the overlay to that edge of the Hearthstone
    window and match its height, so it sits where you are already looking."""

    def __post_init__(self) -> None:
        self.load_error = ""
        """Set when config.json could not be read; defaults are used then."""
        if self.use_claude not in USE_CLAUDE:
            self.use_claude = "ask"
        if self.claude_via not in CLAUDE_VIA:
            self.claude_via = "auto"
        if not self.hearthstone_dir:
            found = _find_hearthstone_install()
            self.hearthstone_dir = str(found) if found else ""

    # --- derived paths -----------------------------------------------------
    @property
    def logs_dir(self) -> Path:
        return Path(self.hearthstone_dir) / "Logs"

    @property
    def log_config_path(self) -> Path:
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Blizzard" / "Hearthstone" / "log.config"

    @classmethod
    def load(cls) -> "Config":
        data: dict = {}
        error = ""
        if CONFIG_PATH.exists():
            try:
                data = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict):
                    data, error = {}, "config.json is not a JSON object"
            except (OSError, ValueError) as exc:
                error = f"config.json could not be read: {exc}"
        # Older files said use_api / auto_advise instead of use_claude.
        if "use_claude" not in data:
            if data.get("use_api") is False:
                data["use_claude"] = "off"
            elif data.get("auto_advise") is True:
                data["use_claude"] = "auto"
        cfg = cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
        cfg.load_error = error

        if os.environ.get("HS_ASSISTANT_MODEL"):
            cfg.model = os.environ["HS_ASSISTANT_MODEL"]
        if os.environ.get("HS_ASSISTANT_EFFORT"):
            cfg.effort = os.environ["HS_ASSISTANT_EFFORT"]
        if os.environ.get("HEARTHSTONE_DIR"):
            cfg.hearthstone_dir = os.environ["HEARTHSTONE_DIR"]
        return cfg

    def save(self) -> None:
        CONFIG_PATH.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
