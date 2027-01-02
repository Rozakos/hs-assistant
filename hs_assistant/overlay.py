"""Frameless, always-on-top overlay.

tkinter rather than Qt so there is nothing extra to install. The window is
draggable by its header, stays above the game, and hosts the tick loop.

It is glanced at with the turn timer running, so two things rule here: an update
that changes nothing must cost nothing, and nothing slow runs on the UI thread.
"""

from __future__ import annotations

import ctypes
from functools import lru_cache
import time
import tkinter as tk
from collections import OrderedDict
from collections.abc import Callable
from tkinter import font as tkfont

from PIL import ImageTk

from . import theme as T
from .art import TileCache

Row = tuple
"""(card_id, label, count, style[, badge]) -- style is one of:
normal | played (faded, already seen) | threat (red) |
danger (board clear or burst they can afford next turn) | caption (section label).
badge is a short string such as "42%", drawn in its own right-hand column."""

HAND_LIMIT = 10

PHOTO_LIMIT = 200
POLL_MS = 40
FLASH_SECONDS = 5.0
TOOLTIP_DELAY_MS = 350
ASK_HINT = "Ask about this turn…"
NO_DECK = "No deck yet. Queue for a game and it shows up here."
NO_OPPONENT = "Their likely cards appear here once they have played a few."
NO_PLAN = "No plan yet. It appears here on your turn."

_CLASS_NAMES = {"DEMONHUNTER": "Demon Hunter", "DEATHKNIGHT": "Death Knight"}
_VERBS = {"play": "Play", "equip": "Equip", "hero_power": "Hero Power"}


def _class_name(value: str) -> str:
    value = (value or "").strip()
    return _CLASS_NAMES.get(value, value.title() if value.isupper() else value)


def _ellipsize(text: str, font: tkfont.Font, width: int) -> str:
    text = " ".join(text.split())
    if font.measure(text) <= width:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if font.measure(text[:mid].rstrip() + "…") <= width:
            low = mid
        else:
            high = mid - 1
    return text[:low].rstrip() + "…"


def _wrap(text: str, font: tkfont.Font, width: int, lines: int) -> list[str]:
    """Greedy word wrap into at most `lines` lines; the last one is ellipsized."""
    words = text.split()
    out: list[str] = []
    while words and len(out) < lines - 1:
        take = 1
        while take < len(words) and font.measure(" ".join(words[: take + 1])) <= width:
            take += 1
        out.append(_ellipsize(" ".join(words[:take]), font, width))
        words = words[take:]
    if words:
        out.append(_ellipsize(" ".join(words), font, width))
    return out


def _no_activate(window: tk.Toplevel) -> None:
    """Windows: a popup must never take keyboard focus from the game."""
    user32 = getattr(getattr(ctypes, "windll", None), "user32", None)
    if user32 is None:
        return
    window.update_idletasks()
    hwnd = user32.GetParent(window.winfo_id()) or window.winfo_id()
    style = user32.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
    user32.SetWindowLongW(hwnd, -20, style | 0x08000000 | 0x00000080)  # NOACTIVATE, TOOLWINDOW


def _scroll(canvas: tk.Canvas, event: tk.Event) -> None:
    top, bottom = canvas.yview()
    if top <= 0 and bottom >= 1:
        return
    up = event.num == 4 or getattr(event, "delta", 0) > 0
    canvas.yview_scroll(-2 if up else 2, "units")
    _thumb(canvas)


def _thumb(canvas: tk.Canvas) -> None:
    """A thin scroll position marker, only when something is out of sight."""
    canvas.delete("thumb")
    top, bottom = canvas.yview()
    if top <= 0 and bottom >= 0.999:
        return
    height, width = canvas.winfo_height(), canvas.winfo_width()
    y0 = canvas.canvasy(0)
    canvas.create_rectangle(
        width - 4, y0 + top * height, width, y0 + bottom * height,
        fill=T.ACCENT, outline="", tags="thumb",
    )


def _fit_scroll(canvas: tk.Canvas, width: int, content: int, view: int) -> None:
    canvas.configure(scrollregion=(0, 0, width, max(content, view)))
    if content <= view:
        canvas.yview_moveto(0)


class _Drawn:
    """One list row already on a canvas, so it can be kept or moved."""

    __slots__ = ("tag", "y", "image", "art", "refs")

    def __init__(self, tag: str, y: int):
        self.tag, self.y = tag, y
        self.image = 0
        self.art: tuple | None = None
        self.refs: list = []


class Overlay:
    def __init__(
        self,
        geometry: str = "380x560+40+40",
        opacity: float = 0.92,
        on_ask: Callable[[str], None] | None = None,
        on_toggle_auto: Callable[[bool], None] | None = None,
        on_close: Callable[[], None] | None = None,
        on_mira: Callable[[], None] | None = None,
    ):
        self.on_ask = on_ask
        self.on_mira = on_mira
        self.on_toggle_auto = on_toggle_auto
        self.on_close = on_close

        self.root = tk.Tk()
        self.root.title("HS Assistant")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", opacity)
        self.root.geometry(geometry)
        self.root.configure(bg=T.BG)
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        self.fonts = T.fonts(self.root)
        # Plans often share steps when Mira refines an earlier recommendation.
        self._step_width = lru_cache(maxsize=512)(self.fonts.step.measure)
        self._note_width = lru_cache(maxsize=256)(self.fonts.note.measure)
        line = self.fonts.card.metrics("linespace")
        self.row_h = max(30, line + 12)
        self.list_row_h = {"deck": max(23, line + 6), "opp": max(26, line + 9)}

        self._drag_origin = (0, 0)
        self._window_origin = (0, 0)
        self._collapsed = False
        self._restore_geometry = geometry

        self.tiles = TileCache()
        self._photos: OrderedDict[tuple, ImageTk.PhotoImage] = OrderedDict()
        self._art_waiting: dict[tuple, dict[tuple, list]] = {}
        self._poll_id: str | None = None

        self._deck_rows: list[Row] = []
        self._deck_header = ""
        self._opp_rows: list[Row] = []
        self._opp_header = ""
        self._lists: dict[str, dict] = {}
        self._flash: dict[str, tuple[float, int, Row]] = {}
        self._flash_id: str | None = None
        self._tag_counter = 0

        self._plan: tuple | None = None
        self._plan_key: tuple | None = None
        self._plan_hits: list[tuple[int, int, str]] = []
        self._plan_refs: list = []
        self._prediction: tuple = ((), "")
        self._hand: tuple = ()
        self._hand_hits: list[tuple[int, int, str]] = []
        self._hand_refs: list = []
        self._win: list[tuple[int, float]] = []
        self._vitals_key: tuple | None = None
        self._vitals: dict | None = None
        self._last: dict[str, object] = {}
        self._thinking_id: str | None = None
        self._thinking_frame = 0
        self._thinking_text = ""

        self._tooltip: tk.Toplevel | None = None
        self._tooltip_label: tk.Label | None = None
        self._tooltip_for = ""
        self._tooltip_after: str | None = None
        self.describe_card = None  # set by the app: card_id -> text

        self._build()

        # An overrideredirect window ignores the position given before it is
        # realized, so re-apply the geometry once the widgets exist.
        self.root.update_idletasks()
        self.root.geometry(geometry)
        self.root.bind("<Configure>", self._on_root_configure, add="+")

    # -- construction ------------------------------------------------------

    def _build(self) -> None:
        f = self.fonts
        header = tk.Frame(self.root, bg=T.BG_HEADER, height=max(32, f.title.metrics("linespace") + 14))
        header.pack(fill="x")
        header.pack_propagate(False)
        self._header = header
        title = tk.Label(header, text="HS ASSISTANT", bg=T.BG_HEADER, fg=T.ACCENT, font=f.title)
        title.pack(side="left", padx=10)

        self._collapse_button = None
        for text, command in (("✕", self.close), ("–", self._toggle_collapse)):
            button = tk.Button(
                header, text=text, command=command, bg=T.BG_HEADER, fg=T.FG_DIM,
                activebackground=T.BG_ROW, activeforeground=T.FG, relief="flat", bd=0,
                highlightthickness=0, font=f.body_bold, width=3, cursor="hand2", takefocus=0,
            )
            button.pack(side="right", fill="y")
            self._collapse_button = button

        self.thinking = tk.Canvas(header, bg=T.BG_HEADER, highlightthickness=0, width=200, height=20)
        self._dots = [
            self.thinking.create_oval(4 + i * 10, 7, 10 + i * 10, 13, fill=T.LINE, outline="", state="hidden")
            for i in range(3)
        ]
        self._thinking_label = self.thinking.create_text(
            38, 10, anchor="w", text="", fill=T.FG_DIM, font=f.small
        )
        self.thinking.pack(side="left", fill="x", expand=True)

        for widget in (header, title, self.thinking):
            widget.bind("<Button-1>", self._drag_start)
            widget.bind("<B1-Motion>", self._drag_move)

        self.compact = tk.Canvas(self.root, bg=T.BG_PANEL, highlightthickness=0,
                                 height=f.step.metrics("linespace") + 16)

        body = self.body = tk.Frame(self.root, bg=T.BG)
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)

        def place(widget: tk.Widget, row: int, **grid) -> None:
            grid.setdefault("sticky", "nsew")
            grid.setdefault("padx", T.PAD)
            widget.grid(row=row, column=0, **grid)

        def canvas(row: int, **options) -> tk.Canvas:
            made = tk.Canvas(body, bg=T.BG_PANEL, highlightthickness=0, bd=0, height=1,
                             width=1, **options)
            place(made, row)
            return made

        small = f.small.metrics("linespace")
        self.vitals_canvas = canvas(0)
        self.vitals_canvas.configure(height=self._vitals_height())
        self.vitals_canvas.grid_configure(pady=(T.PAD, 0))
        self.vitals_canvas.grid_remove()

        self.win_canvas = canvas(1)
        self.win_canvas.configure(height=2 * f.small.metrics("linespace") + 22)
        self.win_canvas.grid_configure(pady=(2, 0))
        self.win_canvas.grid_remove()

        self.banner = canvas(2)
        self.banner.configure(height=f.banner.metrics("linespace") + 14, bg=T.LETHAL_BG)
        self.banner.grid_configure(pady=(T.PAD, 0))
        self.banner.grid_remove()

        self.status = tk.Label(body, text="Starting...", bg=T.BG, fg=T.FG_DIM, font=f.small,
                               anchor="w", justify="left", pady=2)
        place(self.status, 3, pady=(4, 0))
        self.matchup = tk.Label(body, text="No game in progress", bg=T.BG, fg=T.FG,
                                font=f.body_bold, anchor="w", justify="left")
        place(self.matchup, 4)

        # The plan sits directly under the matchup: it is what you read while
        # the turn timer runs, so it must never be pushed below the fold by the
        # expanding deck lists.
        plan_bar = self._section("THIS TURN")
        place(plan_bar, 5)
        self.plan_source = tk.Label(plan_bar, text="", bg=T.BG, fg=T.FG_DIM, font=f.small_bold)
        self.plan_source.pack(side="right")
        self.plan_canvas = canvas(6, yscrollincrement=16)
        self.plan_canvas.configure(height=self.row_h)

        place(self._section("OPPONENT"), 7)
        self.prediction_canvas = canvas(8)
        self.prediction_canvas.grid_remove()
        self.hand_canvas = canvas(9)
        self.hand_canvas.grid_configure(pady=(2, 2))
        self.hand_canvas.grid_remove()
        self.opp_canvas = canvas(10, yscrollincrement=self.list_row_h["opp"])
        place(self._section("YOUR DECK"), 11)
        self.deck_canvas = canvas(12, yscrollincrement=self.list_row_h["deck"])
        for row, name in ((10, "opp"), (12, "deck")):
            body.rowconfigure(row, weight=1, minsize=self.list_row_h[name] * 2)

        self.advice = tk.Text(
            body, height=4, width=1, bg=T.BG_PANEL, fg=T.FG, font=f.body, relief="flat",
            wrap="word", padx=10, pady=6, bd=0, highlightthickness=0, takefocus=0,
            spacing3=small // 6, cursor="arrow",
        )
        self.advice.configure(state="disabled")
        for tag, colour in T.LEVELS.items():
            self.advice.tag_configure(tag, foreground=colour)
        place(self.advice, 13, pady=(T.PAD, 0))
        self.advice.grid_remove()

        # Mira is not a language model: with it on there is nothing to type to.
        self.question = None
        if not self.on_mira:
            self._build_chat(body, place)

        footer = tk.Frame(body, bg=T.BG)
        place(footer, 15, pady=(T.PAD if self.on_mira else 0, T.PAD))
        self.auto_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            footer, text="Auto Mira" if self.on_mira else "Auto-advise each turn", variable=self.auto_var,
            command=self._toggle_auto, bg=T.BG, fg=T.FG_DIM, selectcolor=T.BG_ROW,
            activebackground=T.BG, activeforeground=T.FG, relief="flat", bd=0,
            highlightthickness=0, font=f.small, cursor="hand2", takefocus=0,
        ).pack(side="left")
        self.usage = tk.Label(footer, text="", bg=T.BG, fg=T.FG_DIM, font=f.small)
        self.usage.pack(side="right")
        if self.on_mira:
            tk.Button(
                footer, text="Ask Mira", command=self.on_mira, bg=T.BG_ROW, fg=T.ACCENT,
                activebackground=T.ACCENT, relief="flat", bd=0, highlightthickness=0,
                font=f.small_bold, padx=12, pady=4, cursor="hand2", takefocus=0,
            ).pack(side="right")

        for name, target in (("deck", self.deck_canvas), ("opp", self.opp_canvas),
                             ("plan", self.plan_canvas), ("hand", self.hand_canvas)):
            target.bind("<Motion>", lambda e, n=name: self._on_hover(e, n))
            target.bind("<Leave>", lambda _e: self._hide_tooltip())
            for sequence in () if name == "hand" else ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                target.bind(sequence, self._on_wheel)
        for name, target in (("deck", self.deck_canvas), ("opp", self.opp_canvas)):
            target.bind("<Configure>", lambda _e, n=name: self._draw_list(n))
        for target in (self.plan_canvas, self.vitals_canvas, self.win_canvas, self.banner, self.compact,
                       self.prediction_canvas, self.hand_canvas):
            target.bind("<Configure>", self._on_canvas_configure, add="+")
        body.bind("<Configure>", self._on_body_configure)
        self._draw_compact()

    def _build_chat(self, body: tk.Frame, place) -> None:
        f = self.fonts
        entry_row = tk.Frame(body, bg=T.BG)
        place(entry_row, 14, pady=(T.PAD, 4))
        self.question = tk.Entry(
            entry_row, bg=T.BG_ROW, fg=T.FG, insertbackground=T.FG, relief="flat", font=f.body,
            highlightthickness=1, highlightbackground=T.LINE, highlightcolor=T.ACCENT,
        )
        tk.Button(
            entry_row, text="Ask", command=self._ask, bg=T.ACCENT, fg=T.INK,
            activebackground=T.ACCENT, relief="flat", bd=0, highlightthickness=0,
            font=f.body_bold, width=6, cursor="hand2", takefocus=0,
        ).pack(side="right", fill="y")
        self.question.pack(side="left", fill="x", expand=True, ipady=4, padx=(0, 6))
        self.question.bind("<Return>", lambda _event: self._ask())
        self._hint = tk.Label(self.question, text=ASK_HINT, bg=T.BG_ROW, fg=T.FG_FAINT,
                              font=f.body, cursor="xterm", bd=0, padx=0, pady=0)
        self._hint.bind("<Button-1>", lambda _event: self.question.focus_set())
        self.question.bind("<FocusIn>", lambda _event: self._hint.place_forget())
        self.question.bind("<FocusOut>", lambda _event: self._show_hint())
        self._show_hint()

    def _section(self, label: str) -> tk.Frame:
        frame = tk.Frame(self.body, bg=T.BG)
        tk.Label(frame, text=label, bg=T.BG, fg=T.FG_DIM, font=self.fonts.small_bold,
                 anchor="w", padx=2).pack(side="left", pady=(6, 1))
        return frame

    # -- interaction -------------------------------------------------------

    def _drag_start(self, event: tk.Event) -> None:
        self._drag_origin = (event.x_root, event.y_root)
        self._window_origin = (self.root.winfo_x(), self.root.winfo_y())

    def _drag_move(self, event: tk.Event) -> None:
        dx = event.x_root - self._drag_origin[0]
        dy = event.y_root - self._drag_origin[1]
        self.root.geometry(f"+{self._window_origin[0] + dx}+{self._window_origin[1] + dy}")

    def close(self) -> None:
        try:
            if self.on_close is not None:
                self.on_close()
        finally:
            self.root.destroy()

    def _compact_height(self) -> int:
        return int(self._header.cget("height")) + int(self.compact.cget("height"))

    def _toggle_collapse(self) -> None:
        self._collapsed = not self._collapsed
        self._hide_tooltip()
        if self._collapsed:
            self._restore_geometry = self.root.geometry()
            width = self.root.winfo_width()
            self.body.pack_forget()
            self.compact.pack(fill="x")
            self.root.geometry(f"{width}x{self._compact_height()}")
            self._draw_compact()
        else:
            size = self._restore_geometry.split("+")[0]
            self.compact.pack_forget()
            self.body.pack(fill="both", expand=True)
            # Where the bar is now, not where it was when collapsed.
            self.root.geometry(f"{size}+{self.root.winfo_x()}+{self.root.winfo_y()}")
        self._collapse_button.configure(text="+" if self._collapsed else "–")

    def _on_root_configure(self, event: tk.Event) -> None:
        # Docking resizes the window to the game's height; stay a bar if collapsed.
        if event.widget is self.root and self._collapsed and event.height > self._compact_height() + 2:
            self._restore_geometry = f"{event.width}x{event.height}+{event.x}+{event.y}"
            self.root.geometry(f"{event.width}x{self._compact_height()}")

    def _on_body_configure(self, event: tk.Event) -> None:
        wrap = max(100, event.width - 2 * T.PAD - 6)
        if wrap != self._last.get("wrap"):
            self._last["wrap"] = wrap
            self.status.configure(wraplength=wrap)
            self.matchup.configure(wraplength=wrap)
        if event.height != self._last.get("body_h"):
            self._last["body_h"] = event.height
            self.advice.configure(height=2 if event.height < 1150 else 3)
            self._size_plan()

    def _on_canvas_configure(self, event: tk.Event) -> None:
        key = f"w{event.widget}"
        if self._last.get(key) == event.width:
            return
        self._last[key] = event.width
        if event.widget is self.plan_canvas and self._plan is not None:
            self._plan_key = None
            self.set_plan(*self._plan)
        elif event.widget is self.vitals_canvas and self._vitals is not None:
            self._draw_vitals(self._vitals)
        elif event.widget is self.win_canvas:
            self._draw_win()
        elif event.widget is self.banner:
            self._draw_banner()
        elif event.widget is self.compact:
            self._draw_compact()
        elif event.widget is self.prediction_canvas:
            self._draw_prediction()
        elif event.widget is self.hand_canvas:
            self._draw_hand()

    def _on_wheel(self, event: tk.Event) -> None:
        self._hide_tooltip()
        _scroll(event.widget, event)

    def _show_hint(self) -> None:
        if not self.question.get():
            self._hint.place(x=6, rely=0.5, anchor="w")

    def _toggle_auto(self) -> None:
        if self.on_toggle_auto is not None:
            self.on_toggle_auto(self.auto_var.get())

    def _ask(self) -> None:
        text = self.question.get().strip()
        self.question.delete(0, "end")
        if self.on_ask is not None:
            self.on_ask(text)

    # -- simple updates ----------------------------------------------------

    def _changed(self, name: str, value: object) -> bool:
        if self._last.get(name) == value:
            return False
        self._last[name] = value
        return True

    def set_status(self, text: str, level: str = "dim") -> None:
        if self._changed("status", (text, level)):
            self.status.configure(text=text, fg=T.LEVELS.get(level, T.FG_DIM))

    def set_matchup(self, text: str) -> None:
        if self._changed("matchup", text):
            self.matchup.configure(text=text)

    def set_usage(self, text: str) -> None:
        if self._changed("usage", text):
            self.usage.configure(text=text)

    def set_advice(self, text: str, level: str = "") -> None:
        if not self._changed("advice", (text, level)):
            return
        self.advice.configure(state="normal")
        self.advice.delete("1.0", "end")
        self.advice.insert("end", text, level or "")
        self.advice.configure(state="disabled")
        if text:
            self.advice.grid()
        else:
            self.advice.grid_remove()
        self._size_plan()

    def set_thinking(self, on: bool, text: str = "") -> None:
        """Three blinking dots in the header. No timer runs while it is off."""
        if on:
            label = text or "Claude is thinking"
            if label != self._thinking_text:
                self._thinking_text = label
                width = max(60, self.thinking.winfo_width() - 40)
                self.thinking.itemconfigure(
                    self._thinking_label, text=_ellipsize(label, self.fonts.small, width)
                )
            if self._thinking_id is None:
                for dot in self._dots:
                    self.thinking.itemconfigure(dot, state="normal")
                self._animate()
        elif self._thinking_id is not None:
            self.root.after_cancel(self._thinking_id)
            self._thinking_id = None
            self._thinking_text = ""
            self.thinking.itemconfigure(self._thinking_label, text="")
            for dot in self._dots:
                self.thinking.itemconfigure(dot, state="hidden")

    def _animate(self) -> None:
        self._thinking_frame = (self._thinking_frame + 1) % 3
        for index, dot in enumerate(self._dots):
            self.thinking.itemconfigure(
                dot, fill=T.ACCENT if index == self._thinking_frame else T.LINE
            )
        self._thinking_id = self.root.after(300, self._animate)

    # -- vitals ------------------------------------------------------------

    def _vitals_height(self) -> int:
        f = self.fonts
        return f.hp.metrics("linespace") + 3 * f.small.metrics("linespace") + 22

    def set_vitals(self, vitals: dict | None) -> None:
        key = tuple(sorted(vitals.items())) if vitals else None
        if key == self._vitals_key:
            return
        self._vitals_key = key
        self._vitals = dict(vitals) if vitals else None
        if vitals is None:
            self.vitals_canvas.grid_remove()
            return
        self.vitals_canvas.grid()
        self._draw_vitals(self._vitals)

    def _draw_vitals(self, v: dict) -> None:
        canvas, f = self.vitals_canvas, self.fonts
        canvas.delete("all")
        width = self._width(canvas)
        line = f.small.metrics("linespace")
        big = f.hp.metrics("linespace")
        y_name, y_hp = 4 + line // 2, 4 + line + big // 2
        y_counts = 4 + line + big + line // 2
        y_damage = y_counts + line + 8
        mine = (v.get("my_hp") or 0) + (v.get("my_armor") or 0)
        theirs = (v.get("opp_hp") or 0) + (v.get("opp_armor") or 0)

        for prefix, who, x, anchor in (("my", "YOU", 10, "w"), ("opp", "OPPONENT", width - 10, "e")):
            cls = _class_name(v.get(f"{prefix}_class", ""))
            canvas.create_text(
                x, y_name, anchor=anchor, fill=T.FG_DIM, font=f.small_bold,
                text=_ellipsize(f"{who} · {cls}" if cls else who, f.small_bold, width // 2 - 40),
            )
            hp = str(v.get(f"{prefix}_hp", "?"))
            armor = v.get(f"{prefix}_armor") or 0
            armor_text = f"+{armor}" if armor else ""
            hp_w = f.hp.measure(hp)
            armor_w = f.body_bold.measure(armor_text) + 12 if armor else 0
            left = x if anchor == "w" else x - hp_w - (armor_w + 6 if armor else 0)
            total = mine if prefix == "my" else theirs
            canvas.create_text(left, y_hp, anchor="w", text=hp, font=f.hp,
                               fill=T.BAD if total <= 10 else T.FG)
            if armor:
                ax = left + hp_w + 6
                canvas.create_rectangle(ax, y_hp - 10, ax + armor_w, y_hp + 10,
                                        fill=T.ARMOR, outline="")
                canvas.create_text(ax + armor_w // 2, y_hp, text=armor_text, fill=T.INK,
                                   font=f.body_bold)
            counts = f"Hand {v.get(f'{prefix}_hand', 0)}  ·  Deck {v.get(f'{prefix}_deck', 0)}"
            canvas.create_text(x, y_counts, anchor=anchor, text=counts, fill=T.FG_DIM, font=f.small)

        # Centre: whose turn, mana crystals, mana in figures.
        mid = width // 2
        if v.get("in_mulligan"):
            turn, colour = "MULLIGAN", T.WARN
        elif v.get("your_turn"):
            turn, colour = "YOUR TURN", T.GOOD
        else:
            turn, colour = "THEIR TURN", T.FG_DIM
        chip = f.small_bold.measure(turn) // 2 + 10
        canvas.create_rectangle(mid - chip, y_name - line // 2 - 1, mid + chip, y_name + line // 2 + 1,
                                fill=colour if v.get("your_turn") else T.BG_ROW, outline="")
        canvas.create_text(mid, y_name, text=turn, font=f.small_bold,
                           fill=T.INK if v.get("your_turn") else colour)
        mana, crystals = v.get("mana") or 0, v.get("crystals") or 0
        slots = min(12, max(mana, crystals))
        if slots:
            pitch = min(14, max(8, (width - 230) // slots))
            x = mid - pitch * (slots - 1) // 2
            r = pitch // 2 - 1
            for i in range(slots):
                cx = x + i * pitch
                canvas.create_polygon(
                    cx, y_hp - r - 3, cx + r, y_hp, cx, y_hp + r + 3, cx - r, y_hp,
                    fill=T.MANA if i < mana else T.MANA_SPENT,
                    outline=T.ACCENT if i < mana else T.LINE,
                )
        turn_no = v.get("turn") or 0
        info = f"{mana}/{crystals} mana" + (f"  ·  turn {turn_no}" if turn_no else "")
        canvas.create_text(mid, y_counts, text=info, fill=T.FG_DIM, font=f.small)

        # Damage on board against the health it would have to get through.
        canvas.create_line(10, y_damage - line // 2 - 4, width - 10, y_damage - line // 2 - 4, fill=T.LINE)
        my_attack, opp_attack = v.get("my_attack") or 0, v.get("opp_attack") or 0
        canvas.create_text(
            10, y_damage, anchor="w", font=f.small_bold,
            text=f"Your damage {my_attack} of {theirs}",
            fill=T.GOOD if my_attack and my_attack >= theirs else T.FG_DIM,
        )
        canvas.create_text(
            width - 10, y_damage, anchor="e", font=f.small_bold,
            text=f"Their board {opp_attack} of {mine}",
            fill=T.BAD if opp_attack and opp_attack >= mine else T.FG_DIM,
        )
        secrets = v.get("opp_secrets") or 0
        extra = []
        if secrets:
            extra.append(f"{secrets} secret{'s' if secrets > 1 else ''}")
        if v.get("weapon"):
            extra.append(str(v["weapon"]))
        room = width - 20 - 2 * f.small_bold.measure("Their board 99 of 99")
        if extra and room > 60:
            canvas.create_text(mid, y_damage, fill=T.WARN, font=f.small,
                               text=_ellipsize(" · ".join(extra), f.small, room))

    # -- chance to win -----------------------------------------------------

    def set_win(self, history: list[tuple[int, float]]) -> None:
        """(turn, chance) for every position judged this match, oldest first."""
        if history == self._win:
            return
        self._win = history
        if history:
            self.win_canvas.grid()
            self._draw_win()
        else:
            self.win_canvas.grid_remove()
        self._draw_compact()
        self._size_plan()

    def _win_text(self) -> str:
        return f"{max(1, min(99, round(self._win[-1][1] * 100)))}%" if self._win else ""

    def _draw_win(self) -> None:
        """The chance now, how it moved since your last turn, and the match so far."""
        canvas, f = self.win_canvas, self.fonts
        canvas.delete("all")
        if not self._win:
            return
        width, height = self._width(canvas), int(canvas.cget("height"))
        small = f.small.metrics("linespace")
        turn, chance = self._win[-1]
        colour = T.GOOD if chance >= .55 else T.BAD if chance < .4 else T.WARN
        text = self._win_text()
        canvas.create_text(10, height // 2, anchor="w", text=text, fill=colour, font=f.hp)
        left = 10 + max(f.hp.measure("99%"), f.hp.measure(text)) + 12
        canvas.create_text(left, 6 + small // 2, anchor="w", text="Chance to win", fill=T.FG, font=f.small_bold)
        earlier = [c for t, c in self._win if t < turn]
        if earlier:
            change = round(chance * 100) - round(earlier[-1] * 100)
            words = f"{'+' if change > 0 else '−'}{abs(change)} since last turn" if change else "same as last turn"
        else:
            words = "Mira's estimate"
        canvas.create_text(left, 10 + small + small // 2, anchor="w", text=words, font=f.small,
                           fill=T.GOOD if earlier and change > 0 else T.BAD if earlier and change < 0 else T.FG_DIM)

        # The match so far. The dashed line is an even game.
        x0, x1, y0, y1 = left + f.small.measure("−99 since last turn") + 16, width - 14, 8, height - 8
        if x1 - x0 < 50:
            return
        points = [c for _, c in self._win][-60:]
        low, high = min(.3, *points), max(.7, *points)

        def level(c: float) -> float:
            return y1 - (c - low) / (high - low) * (y1 - y0)

        middle = level(.5)
        canvas.create_line(x0, middle, x1, middle, fill=T.LINE, dash=(3, 3))
        step = (x1 - x0) / max(1, len(points) - 1)
        spots = [(x0 + i * step if len(points) > 1 else x1, level(c)) for i, c in enumerate(points)]
        if len(spots) > 1:
            canvas.create_line(*[v for spot in spots for v in spot], fill=T.FG_DIM, width=2)
        x, y = spots[-1]
        canvas.create_oval(x - 4, y - 4, x + 4, y + 4, fill=colour, outline=T.BG_PANEL)

    # -- card art ----------------------------------------------------------

    def _width(self, canvas: tk.Canvas) -> int:
        width = canvas.winfo_width()
        if width <= 1:  # not mapped yet
            width = self.root.winfo_width() - 2 * T.PAD
        return max(width, 200)

    def _art(self, canvas: tk.Canvas, item: int, key: tuple, refs: list) -> None:
        """Put the picture for `key` on an image item, now or when it is ready."""
        photo = self._photos.get(key)
        if photo is not None:
            self._photos.move_to_end(key)
            canvas.itemconfigure(item, image=photo)
            refs.append(photo)  # an evicted image must outlive its canvas item
            return
        if self.tiles.request_image(key):
            self._art_waiting.setdefault(key, {})[(canvas, item)] = refs
            if self._poll_id is None:
                self._poll_id = self.root.after(POLL_MS, self._poll_tiles)

    def _poll_tiles(self) -> None:
        self._poll_id = None
        for key, image in self.tiles.drain_images():
            waiting = self._art_waiting.pop(key, {})
            if image is None:
                continue
            photo = self._photos[key] = ImageTk.PhotoImage(image, master=self.root)
            while len(self._photos) > PHOTO_LIMIT:
                self._photos.popitem(last=False)
            for (canvas, item), refs in waiting.items():
                canvas.itemconfigure(item, image=photo)  # no-op if the item is gone
                refs.append(photo)
        self.tiles.drain()
        if self.tiles.busy():
            self._poll_id = self.root.after(POLL_MS, self._poll_tiles)

    # -- card lists --------------------------------------------------------

    def set_deck(self, rows: list[Row], header: str = "") -> None:
        """rows are (card_id, label, count, style)."""
        if header == self._deck_header and rows == self._deck_rows and "deck" in self._lists:
            return
        self._note_draws(rows, header)
        self._deck_rows = list(rows)
        self._deck_header = header
        self._draw_list("deck")

    def set_opponent_cards(self, rows: list[Row], header: str = "") -> None:
        rows = [tuple(row) for row in rows]
        if header == self._opp_header and rows == self._opp_rows and "opp" in self._lists:
            return
        self._opp_rows = list(rows)
        self._opp_header = header
        self._draw_list("opp")

    def _note_draws(self, rows: list[Row], header: str) -> None:
        """Remember cards whose count just dropped so they can be highlighted."""
        old = {r[0]: (i, r) for i, r in enumerate(self._deck_rows) if r[0]}
        new = {r[0]: r for r in rows if r[0]}
        same_deck = header.split("  —  ")[0] == self._deck_header.split("  —  ")[0]
        dropped = {
            card_id: (index, row)
            for card_id, (index, row) in old.items()
            if (new[card_id][2] if card_id in new else 0) < row[2]
        }
        # A different deck or a big jump is a reload, not a draw.
        if not same_deck or len(dropped) > 4 or set(new) - set(old):
            self._flash.clear()
            return
        until = time.monotonic() + FLASH_SECONDS
        for card_id, (index, row) in dropped.items():
            self._flash[card_id] = (until, index, row)
        if dropped and self._flash_id is None:
            self._flash_id = self.root.after(int(FLASH_SECONDS * 1000) + 50, self._expire_flash)

    def _expire_flash(self) -> None:
        self._flash_id = None
        now = time.monotonic()
        self._flash = {k: v for k, v in self._flash.items() if v[0] > now}
        self._draw_list("deck")
        if self._flash:
            wait = min(v[0] for v in self._flash.values()) - now
            self._flash_id = self.root.after(int(wait * 1000) + 50, self._expire_flash)

    def _display_rows(self, name: str) -> list[tuple[Row, bool]]:
        if name == "opp":
            return [(row, False) for row in self._opp_rows]
        rows = [(row, row[0] in self._flash) for row in self._deck_rows]
        present = {row[0] for row in self._deck_rows}
        # The last copy stays on screen, at zero, while it is highlighted.
        for card_id, (_, index, row) in sorted(self._flash.items(), key=lambda kv: kv[1][1]):
            if card_id not in present:
                rows.insert(min(index, len(rows)), ((card_id, row[1], 0, row[3]), True))
        return rows

    def _draw_list(self, name: str) -> None:
        canvas = self.deck_canvas if name == "deck" else self.opp_canvas
        header = self._deck_header if name == "deck" else self._opp_header
        empty = NO_DECK if name == "deck" else NO_OPPONENT
        rows = self._display_rows(name)
        f = self.fonts
        if name == "opp":
            guesses = self._prediction[0]
            if guesses and header.startswith(guesses[0][0]):
                header = ""  # the prediction above already says it, bigger
            # An empty list leaves its share of the height to the deck.
            self.body.rowconfigure(10, weight=1 if rows else 0)
        width = self._width(canvas)

        state = self._lists.get(name)
        if state is None or state["width"] != width:
            canvas.delete("all")
            state = self._lists[name] = {"width": width, "drawn": {}, "hits": [], "top": None}
        old: dict = state["drawn"]
        drawn: dict = {}
        hits: list[tuple[int, int, str]] = []
        y = 0

        head = (header, not rows)
        head_h = f.body_bold.metrics("linespace") + 8 if header else 0
        if state["top"] != head:
            canvas.delete("top")
            state["top"] = head
            if header:
                canvas.create_text(
                    8, head_h // 2, anchor="w", fill=T.ACCENT, font=f.body_bold, tags="top",
                    text=_ellipsize(header, f.body_bold, width - 16),
                )
            if not rows:
                canvas.create_text(8, head_h + 8, anchor="nw", text=empty, fill=T.FG_DIM,
                                   font=f.body, width=width - 16, tags="top")
        y += head_h

        badges = [str(row[4]) for row, _ in rows if len(row) > 4 and row[4]]
        badge_w = max(map(f.body_bold.measure, [*badges, "100%"])) + 10 if badges else 0

        for row, flash in rows:
            card_id, style = row[0], row[3]
            height = f.small_bold.metrics("linespace") + 6 if style == "caption" else self.list_row_h[name]
            key = (row, flash, badge_w)
            item = old.pop(key, None)
            if item is None:
                self._tag_counter += 1
                item = _Drawn(f"r{self._tag_counter}", y)
                self._draw_row(canvas, item, row, flash, width, height, badge_w)
            else:
                if item.y != y:
                    canvas.move(item.tag, 0, y - item.y)
                    item.y = y
                if item.art is not None and not item.refs:  # art failed earlier: try again
                    self._art(canvas, item.image, item.art, item.refs)
            drawn[key] = item
            if style != "caption":
                hits.append((y, y + height, card_id))
            y += height

        for item in old.values():
            canvas.delete(item.tag)
        state["drawn"], state["hits"] = drawn, hits
        _fit_scroll(canvas, width, y, canvas.winfo_height())
        _thumb(canvas)

    def _draw_row(self, canvas: tk.Canvas, item: _Drawn, row: Row, flash: bool,
                  width: int, height: int, badge_w: int = 0) -> None:
        card_id, label, count, style = row[:4]
        badge = str(row[4]) if len(row) > 4 and row[4] else ""
        f, y, tag = self.fonts, item.y, item.tag
        if style == "caption":
            mid = y + height // 2 + 1
            canvas.create_text(8, mid, anchor="w", text=label, fill=T.FG_DIM,
                               font=f.small_bold, tags=tag)
            canvas.create_line(f.small_bold.measure(label) + 16, mid, width - 8, mid,
                               fill=T.LINE, tags=tag)
            return

        played, threat, danger = style == "played", style == "threat", style == "danger"
        inner = height - 2
        half = inner // 2 - 1
        fill = T.BG if played else T.DANGER_BG if danger else T.BG_ROW
        canvas.create_rectangle(0, y, width, y + inner, fill=fill, outline="", tags=tag)
        item.image = canvas.create_image(0, y, anchor="nw", tags=tag)
        if card_id:
            item.art = (card_id, width, inner, style if played or threat or danger else "normal")
            self._art(canvas, item.image, item.art, item.refs)

        # Labels arrive as "(3) Fireball": the cost goes in a mana gem.
        cost, name = "", label
        if label.startswith("(") and ") " in label:
            cost, name = label[1:].split(") ", 1)
        cy = y + inner // 2
        x = 8
        if cost:
            self._gem(canvas, 18, cy, cost, tag, faded=played, r=min(11, half))
            x = 34
        right = width - 8
        if badge_w:
            canvas.create_rectangle(width - badge_w - 4, y, width, y + inner,
                                    fill=T.DANGER_BG if danger else T.INK, outline="", tags=tag)
            canvas.create_text(width - 8, cy, anchor="e", text=badge, tags=tag, font=f.body_bold,
                               fill="#ffffff" if danger else T.BAD if threat else
                               T.FG_FAINT if played else T.FG)
            right = width - badge_w - 8
        if count != 1:
            text = f"×{count}"
            box = f.body_bold.measure(text) + 10
            canvas.create_rectangle(right - box, cy - half, right, cy + half,
                                    fill=T.INK, outline="", tags=tag)
            canvas.create_text(right - box // 2, cy, text=text,
                               fill=T.WARN if count else T.FG_DIM, font=f.body_bold, tags=tag)
            right -= box
        if danger:
            canvas.create_polygon(x + 7, cy - half + 1, x + 15, cy + half - 2, x - 1, cy + half - 2,
                                  fill=T.WARN, outline="", tags=tag)
            canvas.create_text(x + 7, cy + 2, text="!", fill=T.INK, font=f.small_bold, tags=tag)
            x += 22
        colour = (T.FG_FAINT if played or not count else T.BAD if threat
                  else "#ffffff" if danger else T.FG)
        font = f.small if played else f.card
        canvas.create_text(x, cy, anchor="w", fill=colour, font=font,
                           text=_ellipsize(name, font, right - x - 6), tags=tag)
        if threat:
            canvas.create_rectangle(0, y, 4, y + inner, fill=T.BAD, outline="", tags=tag)
        if danger:
            canvas.create_rectangle(1, y, width - 1, y + inner - 1, outline=T.BAD, width=2, tags=tag)
        if flash:
            canvas.create_rectangle(1, y, width - 1, y + inner - 1, outline=T.WARN, width=2, tags=tag)

    def _gem(self, canvas: tk.Canvas, cx: int, cy: int, cost, tag: str, faded: bool = False,
             r: int = 11) -> None:
        canvas.create_polygon(
            cx, cy - r - 1, cx + r, cy - r // 2, cx + r, cy + r // 2, cx, cy + r + 1,
            cx - r, cy + r // 2, cx - r, cy - r // 2,
            fill=T.MANA_SPENT if faded else T.MANA, outline=T.LINE if faded else T.ACCENT, tags=tag,
        )
        canvas.create_text(cx, cy, text=str(cost), fill=T.FG_DIM if faded else "#ffffff",
                           font=self.fonts.small_bold, tags=tag)

    # -- opponent prediction and hand ----------------------------------------

    def set_prediction(self, guesses: list[tuple[str, int]], note: str = "") -> None:
        """The likely opponent decks, best first. With none, only the note shows."""
        key = (tuple((str(n), int(p)) for n, p in guesses[:3]), note)
        if key == self._prediction:
            return
        self._prediction = key
        # The prediction says what the matchup line would, only better.
        if key[0] or note:
            self.matchup.grid_remove()
            self.prediction_canvas.grid()
            self._draw_prediction()
        else:
            self.matchup.grid()
            self.prediction_canvas.grid_remove()
        if "opp" in self._lists:
            self._draw_list("opp")
        self._size_plan()

    def _draw_prediction(self) -> None:
        canvas, f = self.prediction_canvas, self.fonts
        canvas.delete("all")
        guesses, note = self._prediction
        width = self._width(canvas)
        small = f.small.metrics("linespace")
        y = 4
        if guesses:
            name, percent = guesses[0]
            line = f.summary.metrics("linespace")
            figure = f"{percent}%"
            canvas.create_text(width - 10, y + line // 2, anchor="e", text=figure,
                               fill=T.ACCENT, font=f.summary)
            canvas.create_text(10, y + line // 2, anchor="w", fill=T.FG, font=f.summary,
                               text=_ellipsize(name, f.summary, width - 34 - f.summary.measure(figure)))
            y += line + 2
            canvas.create_rectangle(10, y, width - 10, y + 5, fill=T.BG_ROW, outline="")
            filled = (width - 20) * max(0, min(percent, 100)) // 100
            canvas.create_rectangle(10, y, 10 + filled, y + 5, fill=T.ACCENT, outline="")
            y += 8
            if guesses[1:]:
                room = (width - 30) // 2
                for index, (name, percent) in enumerate(guesses[1:]):
                    figure = f" {percent}%"
                    text = _ellipsize(name, f.small, room - f.small.measure(figure)) + figure
                    canvas.create_text(10 + index * (room + 10), y + small // 2, anchor="w",
                                       text=text, fill=T.FG_DIM, font=f.small)
                y += small
        if note:
            for part in _wrap(note, f.small, width - 20, 2):
                canvas.create_text(10, y + small // 2, anchor="w", text=part, font=f.small,
                                   fill=T.WARN if guesses else T.FG_DIM)
                y += small
        canvas.configure(height=y + 4)

    def set_opponent_hand(self, slots: list[dict]) -> None:
        """Their hand as small card backs, left to right."""
        key = tuple(
            (str(s.get("known") or ""), int(s.get("held") or 0), bool(s.get("kept")),
             str(s.get("created_by") or ""), bool(s.get("coin")),
             tuple((name, round(chance, 2)) for name, chance in s.get("guesses") or ()))
            for s in slots[:HAND_LIMIT]
        )
        if key == self._hand:
            return
        self._hand = key
        if key:
            self.hand_canvas.grid()
            self._draw_hand()
        else:
            self.hand_canvas.grid_remove()
            self._hand_hits = []
        self._size_plan()

    @staticmethod
    def _describe_slot(known: str, held: int, kept: bool, created_by: str, coin: bool, guesses: tuple) -> str:
        name = "The Coin" if coin else known or "Unknown card"
        how = f"Held {held} turn{'s' if held != 1 else ''}" if held else "New this turn"
        if kept:
            how += ", kept in the mulligan"
        lines = [name, how]
        if created_by:
            lines.append(f"Created by {created_by}")
        if guesses:
            lines.append("Mira's guess: " + ", ".join(f"{name} {chance:.0%}" for name, chance in guesses))
        return "\n".join(lines)

    def _likely_cards(self) -> list[tuple[str, float]]:
        """The cards most likely to be somewhere in their hand."""
        absent: dict[str, float] = {}
        for slot in self._hand:
            for name, chance in slot[5]:
                absent[name] = absent.get(name, 1.) * (1 - chance)
        found = sorted(((1 - left, name) for name, left in absent.items()), reverse=True)
        return [(name, chance) for chance, name in found if chance >= .15][:3]

    def _draw_hand(self) -> None:
        canvas, f = self.hand_canvas, self.fonts
        canvas.delete("all")
        self._hand_hits = []
        self._hand_refs = []
        if not self._hand:
            return
        width = self._width(canvas)
        small = f.small.metrics("linespace")
        top = small + 6
        card_h = 2 * small + 24
        # Ten always fit; cards we know take the spare room so their name can be read.
        pitch = (width - 8) // HAND_LIMIT
        named = sum(1 for slot in self._hand if slot[0] and not slot[4])
        if named:
            plain = min(pitch, 36)
            wide = max(pitch, min(84, (width - 8 - plain * (len(self._hand) - named)) // named))
        else:
            plain = wide = pitch
        likely = self._likely_cards()
        canvas.configure(height=top + card_h + 4 + (small + 4 if likely else 0))
        if likely:
            text = "Mira's guess: " + ", ".join(f"{name} {chance:.0%}" for name, chance in likely)
            canvas.create_text(8, top + card_h + 4 + small // 2, anchor="w", font=f.small, fill=T.FG_DIM,
                               text=_ellipsize(text, f.small, width - 16))
        canvas.create_text(8, 3 + small // 2, anchor="w", font=f.small_bold, fill=T.FG_DIM,
                           text=f"THEIR HAND  {len(self._hand)}")
        canvas.create_text(width - 8, 3 + small // 2, anchor="e", font=f.small, fill=T.FG_FAINT,
                           text="number = turns held   ✓ = kept")
        lookup = self._plan[1] if self._plan else None

        left = 4
        for slot in self._hand:
            known, held, kept, created_by, coin, _ = slot
            step = wide if known and not coin else plain
            x, card_w = left + 2, step - 4
            left += step
            mid = x + card_w // 2
            if coin:
                fill, edge = T.CARD_BACK, T.COIN
            elif created_by:
                fill, edge = T.CREATED_BG, T.CREATED_EDGE
            elif known:
                fill, edge = T.BG_ROW, T.ACCENT
            else:
                fill, edge = T.CARD_BACK, T.CARD_BACK_EDGE
            canvas.create_rectangle(x, top, x + card_w, top + card_h, fill=fill, outline="")
            face = top + card_h - small - 4  # bottom of the picture area
            if coin:
                cy = (top + face) // 2 + 2
                r = min(card_w // 2 - 3, 13)
                canvas.create_oval(mid - r, cy - r, mid + r, cy + r, fill=T.COIN, outline="")
                canvas.create_text(mid, cy, text="C", fill=T.INK, font=f.body_bold)
            elif known:
                card = lookup(known) if lookup else None
                art_h = face - top - small - 2
                if card is not None:
                    item = canvas.create_image(x + 1, top + 1, anchor="nw")
                    self._art(canvas, item, (card.card_id, card_w - 1, art_h, "hand"), self._hand_refs)
                    canvas.create_text(mid, face - small // 2, fill=T.FG, font=f.small,
                                       text=_ellipsize(known, f.small, card_w - 2))
                else:
                    y = top + 4
                    for part in _wrap(known, f.small, card_w - 2, 2):
                        canvas.create_text(mid, y + small // 2, text=part, fill=T.FG, font=f.small)
                        y += small
            else:
                cy = (top + face) // 2 + 2
                canvas.create_polygon(mid, cy - 11, mid + 8, cy, mid, cy + 11, mid - 8, cy,
                                      fill="", outline=edge, width=2)
            canvas.create_rectangle(x, top + card_h - small - 3, x + card_w, top + card_h,
                                    fill=T.INK, outline="")
            canvas.create_text(mid - (6 if kept else 0), top + card_h - small // 2 - 1,
                               text=str(held), fill=T.FG, font=f.small_bold)
            if kept:
                canvas.create_text(mid + 9, top + card_h - small // 2 - 1, text="✓",
                                   fill=T.GOOD, font=f.body_bold)
            canvas.create_rectangle(x, top, x + card_w, top + card_h, outline=edge,
                                    width=2 if kept or known or coin else 1)
            self._hand_hits.append((x, x + card_w, self._describe_slot(*slot)))

    # -- the plan ----------------------------------------------------------

    def set_plan(self, plan, card_lookup) -> None:
        """Draw the turn as numbered steps. `card_lookup` maps a name to a Card."""
        status = getattr(plan, "_status", "fresh")
        key: tuple = ()
        if plan is not None and not plan.is_empty:
            key = (
                status, plan.summary, tuple(plan.watch_for),
                getattr(plan, "source", "claude"), bool(getattr(plan, "lethal", False)),
                plan.mana_spent, plan.more, tuple(plan.choices), tuple(plan.others[:3]), tuple(plan.replies[:3]), plan.reply_damage,
                tuple((s.action, s.card, s.target, s.note) for s in plan.steps),
            )
        first_lookup = self._plan is None
        self._plan = (plan, card_lookup)
        if first_lookup and self._hand:
            self._draw_hand()  # names can have pictures now
        if key == self._plan_key:
            return
        new_line = self._plan_key is None or key[1:] != self._plan_key[1:]
        self._plan_key = key
        self._draw_plan(plan, card_lookup, status)
        if new_line:
            self.plan_canvas.yview_moveto(0)
        self._draw_banner()
        self._size_plan()
        self._draw_compact()

    def _lethal(self) -> str:
        """'' | 'now' | 'draft' for the plan on screen."""
        plan = self._plan[0] if self._plan else None
        if plan is None or plan.is_empty or not getattr(plan, "lethal", False):
            return ""
        status = getattr(plan, "_status", "fresh")
        return {"fresh": "now", "draft": "draft"}.get(status, "")

    def _draw_plan(self, plan, card_lookup, status: str) -> None:
        canvas, f = self.plan_canvas, self.fonts
        canvas.delete("all")
        self._plan_hits = []
        self._plan_refs = []
        width = self._width(canvas)

        if plan is None or plan.is_empty:
            self.plan_source.configure(text="")
            canvas.create_text(8, 8, anchor="nw", text=NO_PLAN, fill=T.FG_DIM, font=f.body,
                               width=width - 16)
            self._plan_content = max(self.row_h, canvas.bbox("all")[3] + 8)
            self._size_plan()
            return

        local = getattr(plan, "source", "claude") == "local"
        source = "QUICK PLAN" if local else "CLAUDE"
        if getattr(plan, "source", "") == "mira":
            source = "MIRA"
        elif getattr(plan, "source", "") == "review":
            source = "MATCH REVIEW"
        if plan.mana_spent:
            source = f"{plan.mana_spent} mana  ·  {source}"
        self.plan_source.configure(text=source, fg=T.FG_DIM if local else T.ACCENT)

        y = 0
        # A plan written during the opponent's turn predates their plays and
        # your draw, so it must never read as final.
        if status != "fresh":
            text, colour = {
                "draft": ("DRAFT: opponent still playing, will recheck", T.WARN),
                "stale": ("STALE: the board has moved on, recomputing", T.BAD),
            }.get(status, (status.upper(), T.WARN))
            height = f.small_bold.metrics("linespace") + 8
            canvas.create_rectangle(0, y, width, y + height, fill=colour, outline="")
            canvas.create_text(8, y + height // 2, anchor="w", fill=T.INK, font=f.small_bold,
                               text=_ellipsize(text, f.small_bold, width - 16))
            y += height + 2

        if plan.summary:
            line = f.summary.metrics("linespace")
            y += 6
            for text in _wrap(plan.summary, f.summary, width - 20, 3):
                canvas.create_text(10, y, anchor="nw", text=text, font=f.summary,
                                   fill=T.FG_DIM if status != "fresh" else T.GOOD)
                y += line
            y += 8

        for index, step in enumerate(plan.steps, start=1):
            y = self._draw_step(index, step, card_lookup, y, width, status == "stale",
                                later=plan.source == "mira" and index > 1 and step.action not in ("keep", "toss"))
        y = self._draw_outlook(plan, y, width)

        if plan.watch_for:
            y += 4
            line = f.note.metrics("linespace")
            text = "Play around: " + ", ".join(plan.watch_for)
            for part in _wrap(text, f.note, width - 20, 3):
                canvas.create_text(10, y, anchor="nw", text=part, fill=T.WARN, font=f.note)
                y += line
            y += 4

        self._plan_content = y
        self._size_plan()

    def _draw_outlook(self, plan, y: int, width: int) -> int:
        """Under the steps: what follows, what else was good, what they may do."""
        canvas, f = self.plan_canvas, self.fonts
        line = f.note.metrics("linespace")

        def write(text: str, colour: str, lines: int = 2) -> None:
            nonlocal y
            for part in _wrap(text, f.note, width - 20, lines):
                canvas.create_text(10, y, anchor="nw", text=part, fill=colour, font=f.note)
                y += line

        if plan.choices:
            y += 6
            canvas.create_text(10, y, anchor="nw", text="HOW MUCH MIRA PREFERS EACH", fill=T.FG_DIM, font=f.small_bold)
            y += f.small_bold.metrics("linespace") + 4
            best = max(share for _, _, share in plan.choices)
            left, room = width - 10 - f.body_bold.measure("100%") - 78, 70
            for name, extra, share in plan.choices:
                first, height = share == best, f.body_bold.metrics("linespace")
                middle = y + height // 2
                text = _ellipsize(name, f.body_bold, left - 20)
                canvas.create_text(10, middle, anchor="w", text=text, font=f.body_bold, fill=T.FG if first else T.FG_DIM)
                used = 10 + f.body_bold.measure(text) + 8
                canvas.create_rectangle(left, middle - 3, left + room, middle + 3, fill=T.LINE, width=0)
                canvas.create_rectangle(left, middle - 3, left + max(2, round(room * share)), middle + 3,
                                        fill=T.GOOD if first else T.FG_DIM, width=0)
                canvas.create_text(width - 10, middle, anchor="e", text=f"{share:.0%}", font=f.body_bold,
                                   fill=T.GOOD if first else T.FG_DIM)
                if extra and left - used > 40:
                    canvas.create_text(used, middle, anchor="w", font=f.note, fill=T.FG_DIM,
                                       text=_ellipsize("+ " + extra, f.note, left - used - 8))
                y += height + 5
        if plan.more:
            y += 2
            write("Then look again: the next card is not known yet", T.FG_DIM)
        if plan.others:
            y += 6
            canvas.create_text(10, y, anchor="nw", text="OTHER FIRST MOVES", fill=T.FG_DIM, font=f.small_bold)
            y += f.small_bold.metrics("linespace") + 1
            for label, change in plan.others[:3]:
                cost = round(-change * 100)
                figure = f"−{cost}%" if cost else "about equal"
                canvas.create_text(width - 10, y, anchor="ne", text=figure, font=f.note,
                                   fill=T.BAD if cost >= 5 else T.WARN if cost >= 2 else T.GOOD)
                canvas.create_text(10, y, anchor="nw", fill=T.FG, font=f.note,
                                   text=_ellipsize(label, f.note, width - 34 - f.note.measure(figure)))
                y += line
        if plan.replies:
            y += 6
            names = ", ".join(f"{name} {share:.0%}" for name, share in plan.replies[:3])
            damage = f". You take about {plan.reply_damage:.0f}" if plan.reply_damage >= 1 else ""
            write(f"They may answer with {names}{damage}", T.WARN)
        return y + 6 if plan.choices or plan.more or plan.others or plan.replies else y

    def _draw_step(self, index: int, step, card_lookup, y: int, width: int, stale: bool,
                   later: bool = False) -> int:
        canvas, f = self.plan_canvas, self.fonts
        style = getattr(step, "badge_style", "normal")
        card = card_lookup(step.card) if step.card else None
        x0, right = 72, width - 10
        avail = right - x0

        if step.action == "end_turn":
            head = "End turn"
        elif step.action in ("keep", "toss"):
            head = f"{step.action.upper()}  {step.card}"
        elif step.action == "attack":
            head = step.card
        else:
            verb = _VERBS.get(step.action, step.action.title())
            if step.action == "hero_power":
                head = verb if step.card in ("", verb) else f"{verb}: {step.card}"
            else:
                head = f"{verb} {step.card}"
        target = f"→ {step.target}" if step.target else ""
        colour = {"good": T.GOOD, "bad": T.BAD}.get(style, T.FG)
        if stale or later:
            colour = T.FG_DIM
        target_colour = T.FG_DIM if stale or later else (T.BAD if step.action == "attack" else T.ACCENT)

        # Lay the text out first: the row is as tall as it needs to be.
        gap = self._step_width("  ")
        head_w, target_w = self._step_width(head), self._step_width(target)
        lines: list[list[tuple[int, str, str, tkfont.Font]]] = []
        if head_w + (gap + target_w if target else 0) <= avail:
            line = [(0, head, colour, f.step)]
            used = head_w
            if target:
                line.append((head_w + gap, target, target_colour, f.step))
                used += gap + target_w
            lines.append(line)
        else:
            for part in _wrap(head, f.step, avail, 2):
                lines.append([(0, part, colour, f.step)])
                used = f.step.measure(part)
            if target:
                for part in _wrap(target, f.step, avail, 2):
                    lines.append([(0, part, target_colour, f.step)])
                    used = f.step.measure(part)
        if step.note:
            note_w = self._note_width(step.note)
            if used + 14 + note_w <= avail:
                lines[-1].append((avail - note_w, step.note, T.FG_DIM, f.note))
            else:
                for part in _wrap(step.note, f.note, avail, 2):
                    lines.append([(0, part, T.FG_DIM, f.note)])

        heights = [max(seg[3].metrics("linespace") for seg in line) for line in lines]
        height = max(self.row_h + 10, sum(heights) + 14)
        inner = height - 3
        canvas.create_rectangle(0, y, width, y + inner, fill=T.BG_ROW, outline="")
        if card is not None:
            item = canvas.create_image(0, y, anchor="nw")
            self._art(canvas, item, (card.card_id, width, inner, "plan"), self._plan_refs)
            self._plan_hits.append((y, y + height, card.card_id))

        # Badge: a number for ordered actions, a green tick / red cross for
        # mulligan decisions -- those are not a sequence, they are verdicts.
        cy = y + inner // 2
        fill = {"good": T.GOOD, "bad": T.BAD}.get(style, T.FG_DIM if stale else T.ACCENT)
        glyph = {"good": "✓", "bad": "✕"}.get(style, str(index))
        canvas.create_oval(8, cy - 12, 32, cy + 12, fill=T.BG_PANEL if later else fill,
                           outline=T.FG_DIM if later else "")
        canvas.create_text(20, cy, text=glyph, fill=T.FG_DIM if later else T.INK, font=f.body_bold)

        if step.action == "attack":
            self._sword(canvas, 51, cy)
        elif card is not None and card.cost is not None and step.action != "end_turn":
            self._gem(canvas, 51, cy, card.cost, "gem", r=13)

        ty = y + (inner - sum(heights)) // 2
        for line, line_h in zip(lines, heights):
            for dx, text, fill, font in line:
                canvas.create_text(x0 + dx, ty + line_h // 2, anchor="w", text=text,
                                   fill=fill, font=font)
            ty += line_h
        return y + height

    def _sword(self, canvas: tk.Canvas, cx: int, cy: int) -> None:
        """Marks an attack. Drawn, so it cannot be mistaken for a red 'toss' cross."""
        canvas.create_polygon(
            cx + 11, cy - 11, cx + 10, cy - 4, cx - 3, cy + 9, cx - 9, cy + 3,
            cx + 4, cy - 10, fill=T.ARMOR, outline=T.INK,
        )
        canvas.create_line(cx - 11, cy - 1, cx + 1, cy + 11, fill=T.BAD, width=4, capstyle="round")
        canvas.create_line(cx - 5, cy + 5, cx - 11, cy + 11, fill=T.BAD, width=4, capstyle="round")

    _plan_content = 30

    def _size_plan(self) -> None:
        """Give the plan the height it needs, up to just over half the panel."""
        body = self.body.winfo_height()
        if body <= 1:
            body = self.root.winfo_height()
        # Half the panel at most, after the fixed parts and a few list rows.
        others = sum(
            w.winfo_reqheight() + 4
            for w in self.body.grid_slaves()
            if w not in (self.plan_canvas, self.deck_canvas, self.opp_canvas)
        )
        rows = 2 if self._lethal() else 4
        lists = sum(self.list_row_h.values()) * rows
        limit = max(self.row_h * 4, min(int(body * 0.52), body - others - lists))
        view = max(self.row_h, min(self._plan_content, limit))
        self.plan_canvas.configure(height=view)
        _fit_scroll(self.plan_canvas, self._width(self.plan_canvas), self._plan_content, view)
        self.plan_canvas.delete("thumb")
        if self._plan_content > view:
            top = self.plan_canvas.yview()[0]
            y = top * self._plan_content
            width = self._width(self.plan_canvas)
            self.plan_canvas.create_rectangle(
                width - 4, y, width, y + view * view / self._plan_content,
                fill=T.ACCENT, outline="", tags="thumb",
            )

    def _draw_banner(self) -> None:
        lethal = self._lethal()
        if not lethal:
            self.banner.grid_remove()
            return
        self.banner.grid()
        self.banner.delete("all")
        width = self._width(self.banner)
        height = int(self.banner.cget("height"))
        text = "LETHAL" if lethal == "now" else "LETHAL NEXT TURN?"
        self.banner.create_text(width // 2, height // 2, text=f"★  {text}  ★",
                                fill="#ffffff", font=self.fonts.banner)

    def _draw_compact(self) -> None:
        canvas, f = self.compact, self.fonts
        canvas.delete("all")
        width = self._width(canvas)
        height = int(canvas.cget("height"))
        plan = self._plan[0] if self._plan else None
        x = 10
        lethal = self._lethal()
        canvas.configure(bg=T.LETHAL_BG if lethal else T.BG_PANEL)
        if lethal:
            label = "LETHAL" if lethal == "now" else "LETHAL?"
            canvas.create_text(x, height // 2, anchor="w", text=label, fill="#ffffff", font=f.summary)
            x += f.summary.measure(label) + 12
        if self._win and not lethal:
            text = self._win_text()
            canvas.create_text(x, height // 2, anchor="w", text=text, fill=T.FG, font=f.summary)
            x += f.summary.measure(text) + 12
        if plan is None or plan.is_empty:
            text, colour = "No plan yet", T.FG_DIM
        else:
            text = plan.summary or plan.steps[0].label()
            status = getattr(plan, "_status", "fresh")
            colour = "#ffffff" if lethal else (T.GOOD if status == "fresh" else T.WARN)
            if status != "fresh":
                text = f"{status.title()}: {text}"
            if lethal and text.lower().startswith("lethal:"):
                text = text[7:].strip()
        canvas.create_text(x, height // 2, anchor="w", fill=colour, font=f.body_bold,
                           text=_ellipsize(text, f.body_bold, width - x - 8))

    # -- hover tooltips ----------------------------------------------------

    def _row_at(self, source: str, y: float) -> str:
        """card_id of the row under canvas coordinate y."""
        hits = self._plan_hits if source == "plan" else self._lists.get(source, {}).get("hits", [])
        for top, bottom, card_id in hits:
            if top <= y < bottom:
                return card_id
        return ""

    def _on_hover(self, event: tk.Event, source: str) -> None:
        if source == "hand":
            key = next((t for a, b, t in self._hand_hits if a <= event.x < b), "")
            text = (lambda: key)
        else:
            key = self._row_at(source, event.widget.canvasy(event.y))
            text = (lambda: self.describe_card(key) if self.describe_card else "")
        if key == self._tooltip_for:
            return
        self._hide_tooltip()
        self._tooltip_for = key
        if key:
            self._tooltip_after = self.root.after(
                TOOLTIP_DELAY_MS, self._show_tooltip, text, event.y_root
            )

    def _show_tooltip(self, describe: Callable[[], str], y_root: int) -> None:
        self._tooltip_after = None
        text = describe()
        if not text:
            return
        if self._tooltip is None:
            self._tooltip = tk.Toplevel(self.root)
            self._tooltip.withdraw()
            self._tooltip.overrideredirect(True)
            self._tooltip.attributes("-topmost", True)
            self._tooltip_label = tk.Label(
                self._tooltip, justify="left", bg=T.BG_HEADER, fg=T.FG, font=self.fonts.body,
                wraplength=300, padx=10, pady=8, highlightthickness=1,
                highlightbackground=T.ACCENT,
            )
            self._tooltip_label.pack()
            _no_activate(self._tooltip)

        self._tooltip_label.configure(text=text)
        # Prefer the side away from the game, and never leave the screen.
        self._tooltip.update_idletasks()
        width = self._tooltip.winfo_reqwidth()
        height = self._tooltip.winfo_reqheight()
        screen_w, screen_h = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        x = self.root.winfo_rootx() - width - 6
        if x < 0:
            x = self.root.winfo_rootx() + self.root.winfo_width() + 6
        x = max(0, min(x, screen_w - width))
        y = max(0, min(y_root - 20, screen_h - height - 8))
        self._tooltip.geometry(f"+{x}+{y}")
        self._tooltip.deiconify()

    def _hide_tooltip(self) -> None:
        self._tooltip_for = ""
        if self._tooltip_after is not None:
            self.root.after_cancel(self._tooltip_after)
            self._tooltip_after = None
        if self._tooltip is not None:
            self._tooltip.withdraw()

    # -- loop --------------------------------------------------------------

    def after(self, delay_ms: int, callback: Callable[[], None]) -> None:
        self.root.after(delay_ms, callback)

    def run(self) -> None:
        self.root.mainloop()
