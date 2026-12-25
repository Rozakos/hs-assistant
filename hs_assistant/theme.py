"""Colours, fonts and spacing for the overlay. One place, so it stays coherent."""

from __future__ import annotations

import tkinter as tk
from tkinter import font as tkfont
from types import SimpleNamespace

# Surfaces, darkest to lightest.
BG_HEADER = "#0a0d13"
BG = "#11151d"
BG_PANEL = "#181e29"
BG_ROW = "#1f2634"
LINE = "#2d3648"

# Text. All of these keep at least 4.5:1 against BG_PANEL.
FG = "#eef1f7"
FG_DIM = "#9aa4ba"
FG_FAINT = "#8590a8"
INK = "#0a0d13"
"""Text on top of a bright badge."""

ACCENT = "#62b6ff"
GOOD = "#5fe39a"
WARN = "#ffc95c"
BAD = "#ff7575"
LETHAL_BG = "#d92f3d"
DANGER_BG = "#7a121e"
CARD_BACK = "#3a2c22"
CARD_BACK_EDGE = "#9a7b4f"
CREATED_BG = "#3b2763"
CREATED_EDGE = "#a98bff"
COIN = "#f2c14e"
MANA = "#2f7fe0"
MANA_SPENT = "#2a3550"
ARMOR = "#c3cbdb"

LEVELS = {"dim": FG_DIM, "good": GOOD, "warn": WARN, "bad": BAD, "accent": ACCENT}

PAD = 8
"""Horizontal margin between the window edge and the panels."""

_SANS = ("Segoe UI", "Noto Sans", "DejaVu Sans", "Liberation Sans", "Helvetica")
_SEMI = ("Segoe UI Semibold",)


def fonts(root: tk.Misc) -> SimpleNamespace:
    """Named fonts for this Tk root. Segoe UI on Windows, a close match elsewhere."""
    families = set(tkfont.families(root))
    sans = next((f for f in _SANS if f in families), "TkDefaultFont")
    semi = next((f for f in _SEMI if f in families), None)

    def regular(size: int) -> tkfont.Font:
        return tkfont.Font(root=root, family=sans, size=size)

    def bold(size: int) -> tkfont.Font:
        if semi:
            return tkfont.Font(root=root, family=semi, size=size)
        return tkfont.Font(root=root, family=sans, size=size, weight="bold")

    return SimpleNamespace(
        small=regular(9),
        small_bold=bold(9),
        body=regular(10),
        body_bold=bold(10),
        card=bold(10),
        title=bold(10),
        note=regular(10),
        step=bold(13),
        summary=bold(15),
        hp=bold(22),
        banner=bold(17),
    )
