"""A click-through overlay drawn directly on top of the Hearthstone window.

Marks mulligan decisions and Mira's acting card and target. The detailed plan
stays in the docked panel.

Two Windows-specific pieces make this work:

  -transparentcolor   tkinter paints one magic colour as fully transparent, so
                      the window is invisible except where we draw.
  WS_EX_TRANSPARENT   the window stops receiving mouse input entirely, so
                      clicks land on Hearthstone underneath. Without this the
                      overlay would eat every click on the cards it marks.

Coordinates come from geometry.py and are fractions of the game's client rect,
so they hold at any resolution.
"""

from __future__ import annotations

import ctypes
import math
import tkinter as tk

from . import geometry, theme
from .capture import find_hearthstone_window

# Any colour that never appears in what we draw. Pure magenta is conventional.
CHROMA = "#ff00ff"

GOOD = theme.GOOD
BAD = theme.BAD
SHADOW = "#00110a"

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

_user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None


def _make_click_through(hwnd: int) -> None:
    """Add the extended styles that let mouse input pass straight through."""
    get_long = getattr(_user32, "GetWindowLongPtrW", _user32.GetWindowLongW)
    set_long = getattr(_user32, "SetWindowLongPtrW", _user32.SetWindowLongW)
    style = get_long(hwnd, GWL_EXSTYLE)
    set_long(
        hwnd,
        GWL_EXSTYLE,
        style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
    )


class InGameOverlay:
    """Draws marks over the game window. Owns no state beyond what is shown."""

    def __init__(self, parent: tk.Misc):
        self.window = tk.Toplevel(parent)
        self.window.withdraw()
        self.window.overrideredirect(True)
        self.window.attributes("-topmost", True)
        try:
            self.window.attributes("-transparentcolor", CHROMA)
        except tk.TclError:  # not Windows: an opaque sheet would hide the game
            self.window.destroy()
            raise
        self.window.configure(bg=CHROMA)

        self.canvas = tk.Canvas(
            self.window, bg=CHROMA, highlightthickness=0, bd=0
        )
        self.canvas.pack(fill="both", expand=True)

        self._region: dict | None = None
        self._visible = False
        self._styled = False
        self._shown: tuple | None = None
        """What is on the canvas now; redrawing it every tick would flicker."""
        self.window.withdraw()

    # -- window plumbing ---------------------------------------------------

    def _ensure_styles(self) -> None:
        """Apply click-through once the window actually has a handle."""
        if _user32 is None:
            return
        if self._styled:
            return
        self.window.update_idletasks()
        hwnd = _user32.GetParent(self.window.winfo_id()) or self.window.winfo_id()
        _make_click_through(hwnd)
        self._styled = True

    def _follow_game(self) -> bool:
        """Match the game's client rect. False if Hearthstone isn't up."""
        region = find_hearthstone_window()
        if region is None:
            return False
        if region != self._region:
            self._region = region
            self.window.geometry(
                f"{region['width']}x{region['height']}+{region['left']}+{region['top']}"
            )
        return True

    def hide(self) -> None:
        if self._visible:
            self.window.withdraw()
            self._visible = False
        if self._shown is not None:
            self.canvas.delete("all")
            self._shown = None

    def _begin(self, *what) -> bool:
        """Clear for a new picture. False if exactly this is already showing."""
        shown = (*what, self._region["width"], self._region["height"])
        if self._visible and shown == self._shown:
            return False
        self._ensure_styles()
        self.canvas.delete("all")
        self._shown = shown
        return True

    def _reveal(self) -> None:
        if not self._visible:
            self.window.deiconify()
            self.window.attributes("-topmost", True)
            self._visible = True

    # -- drawing -----------------------------------------------------------

    def _ring(self, cx: int, cy: int, radius: int, colour: str, label: str) -> None:
        """A thick ring with a glyph, readable over any card art."""
        # A dark halo first so the ring stays visible on light art.
        self.canvas.create_oval(
            cx - radius - 3, cy - radius - 3, cx + radius + 3, cy + radius + 3,
            outline=SHADOW, width=7,
        )
        self.canvas.create_oval(
            cx - radius, cy - radius, cx + radius, cy + radius,
            outline=colour, width=5,
        )
        # The glyph gets its own drop shadow: card art behind it can be bright.
        font = ("Segoe UI Black", max(14, radius))
        self.canvas.create_text(cx + 3, cy + 3, text=label, fill=SHADOW, font=font)
        self.canvas.create_text(cx, cy, text=label, fill=colour, font=font)

    def show_move(self, source, target=None, place=None):
        """Outline the acting entity and point to its legal target, or the gap it goes in."""
        game = _user32.FindWindowW(None, "Hearthstone")
        if not game or _user32.GetForegroundWindow() != game or not self._follow_game():
            self.hide()
            return
        width, height = self._region["width"], self._region["height"]
        start = geometry.move_point(*source, width, height)
        end = geometry.move_point(*target, width, height) if target else None
        if not start or (target and not end):
            self.hide()
            return
        if not self._begin("move", source, target, place):
            return
        self.draw_move(source, target, width, height, place)
        self._reveal()

    def show_choice(self, shares, best):
        """Name the card to take, with how much each offered card is preferred."""
        game = _user32.FindWindowW(None, "Hearthstone")
        if not game or _user32.GetForegroundWindow() != game or not self._follow_game():
            self.hide()
            return
        if not self._begin("choice", tuple(shares), best):
            return
        self.draw_choice(shares, best, self._region["width"], self._region["height"])
        self._reveal()

    def draw_choice(self, shares, best, width, height):
        """A frame around the best card, and a tag on top of every card."""
        unit = geometry.render_rect(width, height).height
        size = geometry.choice_pitch(len(shares)) / geometry.CHOICE_PITCH * unit
        half_w, half_h = geometry.CHOICE_HALF_W * size, geometry.CHOICE_HALF_H * size
        gold, stroke = "#ffcb48", max(4, round(.008 * unit))
        for slot, share in enumerate(shares):
            x, y = geometry.move_point(8, slot, len(shares), width, height)
            top, pick = y - half_h, slot == best
            if pick:
                # Gold: the game already gives every card you can take a green glow.
                box = x - half_w, top, x + half_w, y + half_h
                self.canvas.create_rectangle(*box, outline=SHADOW, width=stroke + 8)
                self.canvas.create_rectangle(*box, outline=gold, width=stroke)
            text = f"PICK  {share:.0%}" if pick else f"{share:.0%}"
            tag_w, tag_h = (.100 if pick else .045) * size, (.026 if pick else .020) * size
            self.canvas.create_rectangle(x - tag_w, top - tag_h, x + tag_w, top + tag_h,
                                         fill=gold if pick else theme.BG_PANEL,
                                         outline=SHADOW if pick else theme.FG_DIM, width=3 if pick else 2)
            self.canvas.create_text(x, top, text=text, fill=SHADOW if pick else theme.FG,
                                    font=("Segoe UI", -round((.034 if pick else .026) * size), "bold"))

    def draw_move(self, source, target, width, height, place=None):
        """The picture itself, for a client area of this size."""
        start = geometry.move_point(*source, width, height)
        end = geometry.move_point(*target, width, height) if target else None
        scale = geometry.render_rect(width, height).height / 1080
        stroke = max(4, round(6 * scale))
        radius = round({3: 29, 6: 52, 7: 52}.get(source[0], 62) * scale)
        aim = round(60 * scale)
        mint, gold = "#49ffba", "#ffcb48"

        def ring(point, size, color):
            x, y = point
            box = x-size, y-size, x+size, y+size
            self.canvas.create_oval(*box, outline=SHADOW, width=stroke+4)
            self.canvas.create_oval(*box, outline=color, width=stroke)

        if end:
            dx, dy = end[0]-start[0], end[1]-start[1]
            length = math.hypot(dx, dy)
            if length > radius + aim:
                ax, ay = dx/length, dy/length
                line = (start[0]+radius*ax, start[1]+radius*ay,
                        end[0]-aim*ax, end[1]-aim*ay)
                for color, weight in ((SHADOW, stroke+5), (gold, stroke)):
                    self.canvas.create_line(*line, fill=color, width=weight, arrow=tk.LAST,
                                            arrowshape=(5*stroke, 6*stroke, 2*stroke))
            ring(end, aim, gold)
        if place:
            x, y = geometry.gap_point(*place, width, height)
            half, head = round(70*scale), round(16*scale)
            self.canvas.create_line(x, y-half, x, y+half, fill=SHADOW, width=stroke+6, capstyle="round")
            self.canvas.create_line(x, y-half, x, y+half, fill=mint, width=stroke, capstyle="round")
            self.canvas.create_polygon(x-head, y+half+head, x+head, y+half+head, x, y+half-head//2,
                                       fill=mint, outline=SHADOW, width=2)
        ring(start, radius, mint)
        if source[0] in (3, 4):
            x, y = start
            y -= radius
            badge = max(12, round(15*scale))
            self.canvas.create_oval(x-badge, y-badge, x+badge, y+badge, fill=mint, outline=SHADOW, width=2)
            self.canvas.create_text(x, y, text=str(source[1]+1), fill=SHADOW,
                                    font=("Segoe UI", -badge-3, "bold"))
            if source[0] == 3 and not end:
                # Nothing to aim at. A word, because an arrow from the middle
                # of the hand would end on your own hero and read as a target.
                y -= badge + round(28*scale)
                half_w, half_h = round(52*scale), round(20*scale)
                self.canvas.create_rectangle(x-half_w, y-half_h, x+half_w, y+half_h,
                                             fill=gold, outline=SHADOW, width=3)
                self.canvas.create_text(x, y, text="PLAY", fill=SHADOW,
                                        font=("Segoe UI", -round(28*scale), "bold"))

    def show_mulligan(self, verdicts: list[bool]) -> None:
        """Mark each offered card: True = keep (green ✓), False = toss (red ✕).

        `verdicts` is in the same left-to-right order as the mulligan hand.
        """
        if not verdicts or not self._follow_game():
            self.hide()
            return

        if not self._begin("mulligan", tuple(verdicts)):
            return

        width = self._region["width"]
        height = self._region["height"]
        spots = geometry.mulligan_card_centres(len(verdicts), width, height)
        radius = geometry.mulligan_mark_radius(width, height)

        for (cx, cy), keep in zip(spots, verdicts):
            self._ring(
                cx, cy, radius,
                GOOD if keep else BAD,
                "✓" if keep else "✕",
            )
        self._reveal()

    def show_hand_marks(self, marks: dict[int, tuple[str, str]]) -> None:
        """Mark cards in hand by index: {0: ("play", "1"), 3: ("hold", "")}.

        Index is left-to-right, matching the order the log reports the hand in.
        """
        if not marks or not self._follow_game():
            self.hide()
            return

        if not self._begin("hand", tuple(sorted(marks.items()))):
            return

        width = self._region["width"]
        height = self._region["height"]
        count = max(marks) + 1
        spots = geometry.hand_card_centres(count, width, height)
        radius = geometry.hand_mark_radius(width, height)

        for index, (kind, label) in sorted(marks.items()):
            if index >= len(spots):
                continue
            cx, cy = spots[index]
            colour = {"play": GOOD, "hold": BAD}.get(kind, GOOD)
            self._ring(cx, cy, radius, colour, label or ("✓" if kind == "play" else "✕"))
        self._reveal()

    def show_hand_grid(self, count: int) -> None:
        """Numbered rings at the computed hand positions, for calibration."""
        self.show_hand_marks({i: ("play", str(i + 1)) for i in range(count)})

    def show_debug_grid(self) -> None:
        """Draw the calibration reference: card centres for 3 and 4 cards.

        Used to check the geometry constants against a real screen without
        needing a live mulligan.
        """
        if not self._follow_game():
            return
        if not self._begin("debug"):
            return

        width = self._region["width"]
        height = self._region["height"]
        radius = geometry.mulligan_mark_radius(width, height)

        for count, colour in ((3, GOOD), (4, BAD)):
            for index, (cx, cy) in enumerate(
                geometry.mulligan_card_centres(count, width, height), start=1
            ):
                self._ring(cx, cy, radius, colour, str(index))
        self._reveal()
