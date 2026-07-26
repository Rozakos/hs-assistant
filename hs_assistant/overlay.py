"""Frameless, always-on-top overlay.

tkinter rather than Qt so there is nothing extra to install. The window is
draggable by its header, stays above the game, and hosts the tick loop.
"""

from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from pathlib import Path

from PIL import Image, ImageTk

from .art import TileCache

BG = "#12151c"
BG_PANEL = "#1a1f2b"
BG_HEADER = "#0d1017"
FG = "#e6e9ef"
FG_DIM = "#8b93a7"
ACCENT = "#5db3ff"
GOOD = "#6ee7a0"
WARN = "#ffcc66"
BAD = "#ff7a7a"

FONT = ("Segoe UI", 9)
FONT_BOLD = ("Segoe UI Semibold", 9)
FONT_TITLE = ("Segoe UI Semibold", 10)
FONT_MONO = ("Cascadia Mono", 9)
FONT_CARD = ("Segoe UI Semibold", 9)

ROW_H = 27
"""Height of one deck row. Tiles are 256x59, cropped to this."""

Row = tuple[str, str, int, str]
"""(card_id, label, count, style) -- style is one of:
normal | played (faded, already seen) | threat (red) | caption (section label)."""


class Overlay:
    def __init__(
        self,
        geometry: str = "380x560+40+40",
        opacity: float = 0.92,
        on_ask: Callable[[str], None] | None = None,
        on_toggle_auto: Callable[[bool], None] | None = None,
    ):
        self.on_ask = on_ask
        self.on_toggle_auto = on_toggle_auto

        self.root = tk.Tk()
        self.root.title("HS Assistant")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", opacity)
        self.root.geometry(geometry)
        self.root.configure(bg=BG)

        self._drag_origin = (0, 0)
        self._collapsed = False

        self.tiles = TileCache()
        self._tile_photos: dict[tuple[str, int], ImageTk.PhotoImage] = {}
        self._deck_rows: list[Row] = []
        self._deck_header = ""
        self._opp_rows: list[Row] = []
        self._opp_header = ""
        self._plan: tuple | None = None
        self._tooltip: tk.Toplevel | None = None
        self._tooltip_label: tk.Label | None = None
        self._tooltip_for = ""
        self.describe_card = None  # set by the app: card_id -> text

        self._build()

        # An overrideredirect window ignores the position given before it is
        # realized, so re-apply the geometry once the widgets exist.
        self.root.update_idletasks()
        self.root.geometry(geometry)

    # -- construction ------------------------------------------------------

    def _build(self) -> None:
        header = tk.Frame(self.root, bg=BG_HEADER, height=28)
        header.pack(fill="x")
        header.pack_propagate(False)
        header.bind("<Button-1>", self._drag_start)
        header.bind("<B1-Motion>", self._drag_move)

        title = tk.Label(header, text="HS ASSISTANT", bg=BG_HEADER, fg=ACCENT, font=FONT_TITLE)
        title.pack(side="left", padx=10)
        title.bind("<Button-1>", self._drag_start)
        title.bind("<B1-Motion>", self._drag_move)

        for text, command in (("✕", self.root.destroy), ("–", self._toggle_collapse)):
            tk.Button(
                header,
                text=text,
                command=command,
                bg=BG_HEADER,
                fg=FG_DIM,
                activebackground=BG_HEADER,
                activeforeground=FG,
                relief="flat",
                bd=0,
                font=FONT,
                width=3,
                cursor="hand2",
            ).pack(side="right")

        self.body = tk.Frame(self.root, bg=BG)
        self.body.pack(fill="both", expand=True)

        self.status = tk.Label(
            self.body,
            text="Starting...",
            bg=BG,
            fg=FG_DIM,
            font=FONT,
            anchor="w",
            padx=10,
            pady=4,
        )
        self.status.pack(fill="x")

        self.matchup = tk.Label(
            self.body,
            text="No game in progress",
            bg=BG_PANEL,
            fg=FG,
            font=FONT_BOLD,
            anchor="w",
            padx=10,
            pady=6,
        )
        self.matchup.pack(fill="x", padx=8, pady=(0, 6))

        # The plan sits directly under the matchup: it is what you read while
        # the turn timer runs, so it must never be pushed below the fold by the
        # expanding deck lists.
        self._section("THIS TURN")
        self.plan_canvas = tk.Canvas(
            self.body, bg=BG_PANEL, highlightthickness=0, bd=0, height=self.STEP_H
        )
        self.plan_canvas.pack(fill="x", padx=8)

        self._section("YOUR DECK")
        self.deck_canvas = tk.Canvas(
            self.body,
            bg=BG_PANEL,
            highlightthickness=0,
            bd=0,
            height=ROW_H * 12,
        )
        self.deck_canvas.pack(fill="both", expand=True, padx=8)
        self._bind_tooltip(self.deck_canvas, "deck")

        self._section("OPPONENT")
        self.opp_canvas = tk.Canvas(
            self.body, bg=BG_PANEL, highlightthickness=0, bd=0, height=ROW_H * 8
        )
        self.opp_canvas.pack(fill="both", expand=True, padx=8)
        self._bind_tooltip(self.opp_canvas, "opp")

        self.advice = self._text_area(height=5, mono=False)

        entry_row = tk.Frame(self.body, bg=BG)
        entry_row.pack(fill="x", padx=8, pady=(4, 8))

        self.question = tk.Entry(
            entry_row,
            bg=BG_PANEL,
            fg=FG,
            insertbackground=FG,
            relief="flat",
            font=FONT,
        )
        self.question.pack(side="left", fill="x", expand=True, ipady=4, padx=(0, 6))
        self.question.bind("<Return>", lambda _event: self._ask())

        tk.Button(
            entry_row,
            text="Ask",
            command=self._ask,
            bg=ACCENT,
            fg=BG_HEADER,
            activebackground=ACCENT,
            relief="flat",
            bd=0,
            font=FONT_BOLD,
            width=6,
            cursor="hand2",
        ).pack(side="right")

        footer = tk.Frame(self.body, bg=BG)
        footer.pack(fill="x", padx=8, pady=(0, 8))

        self.auto_var = tk.BooleanVar(value=True)
        tk.Checkbutton(
            footer,
            text="Auto-advise each turn",
            variable=self.auto_var,
            command=self._toggle_auto,
            bg=BG,
            fg=FG_DIM,
            selectcolor=BG_PANEL,
            activebackground=BG,
            activeforeground=FG,
            relief="flat",
            font=FONT,
            cursor="hand2",
        ).pack(side="left")

        self.usage = tk.Label(footer, text="", bg=BG, fg=FG_DIM, font=FONT)
        self.usage.pack(side="right")

    def _section(self, label: str) -> None:
        tk.Label(
            self.body,
            text=label,
            bg=BG,
            fg=FG_DIM,
            font=("Segoe UI Semibold", 8),
            anchor="w",
            padx=10,
        ).pack(fill="x", pady=(4, 2))

    def _text_area(self, height: int, mono: bool) -> tk.Text:
        widget = tk.Text(
            self.body,
            height=height,
            bg=BG_PANEL,
            fg=FG,
            font=FONT_MONO if mono else FONT,
            relief="flat",
            wrap="word",
            padx=10,
            pady=8,
            bd=0,
            highlightthickness=0,
        )
        widget.pack(fill="both", expand=True, padx=8)
        widget.configure(state="disabled")
        widget.tag_configure("dim", foreground=FG_DIM)
        widget.tag_configure("good", foreground=GOOD)
        widget.tag_configure("warn", foreground=WARN)
        widget.tag_configure("bad", foreground=BAD)
        widget.tag_configure("accent", foreground=ACCENT)
        return widget

    # -- interaction -------------------------------------------------------

    def _drag_start(self, event: tk.Event) -> None:
        self._drag_origin = (event.x_root, event.y_root)
        self._window_origin = (self.root.winfo_x(), self.root.winfo_y())

    def _drag_move(self, event: tk.Event) -> None:
        dx = event.x_root - self._drag_origin[0]
        dy = event.y_root - self._drag_origin[1]
        self.root.geometry(f"+{self._window_origin[0] + dx}+{self._window_origin[1] + dy}")

    def _toggle_collapse(self) -> None:
        self._collapsed = not self._collapsed
        if self._collapsed:
            self._restore_geometry = self.root.geometry()
            self.body.pack_forget()
            width = self.root.winfo_width()
            self.root.geometry(f"{width}x28")
        else:
            self.body.pack(fill="both", expand=True)
            self.root.geometry(self._restore_geometry)

    def _toggle_auto(self) -> None:
        if self.on_toggle_auto is not None:
            self.on_toggle_auto(self.auto_var.get())

    def _ask(self) -> None:
        text = self.question.get().strip()
        self.question.delete(0, "end")
        if self.on_ask is not None:
            self.on_ask(text)

    # -- updates -----------------------------------------------------------

    def set_status(self, text: str, level: str = "dim") -> None:
        colors = {"dim": FG_DIM, "good": GOOD, "warn": WARN, "bad": BAD, "accent": ACCENT}
        self.status.configure(text=text, fg=colors.get(level, FG_DIM))

    def set_matchup(self, text: str) -> None:
        self.matchup.configure(text=text)

    def set_usage(self, text: str) -> None:
        self.usage.configure(text=text)

    def _write(self, widget: tk.Text, chunks: list[tuple[str, str]]) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        for text, tag in chunks:
            widget.insert("end", text, tag or "")
        widget.configure(state="disabled")

    def _tile_photo(self, card_id: str, width: int, faded: bool = False) -> ImageTk.PhotoImage | None:
        """Tile scaled to one row, darkened so white text stays readable.

        `faded` is used for cards already played -- they stay visible but
        clearly recede behind the ones still to come.
        """
        key = (card_id, width, faded)
        cached = self._tile_photos.get(key)
        if cached is not None:
            return cached

        path = self.tiles.get(card_id)
        if path is None:
            return None
        try:
            source = Image.open(path).convert("RGB")
        except (OSError, ValueError):
            return None

        # Tiles are 256x59; a row is much wider and shorter than that. Scaling
        # to the row directly would stretch the art badly, so scale to the row
        # WIDTH keeping aspect, then crop a horizontal band out of the middle.
        scaled_h = max(ROW_H, round(width * source.height / source.width))
        image = source.resize((width, scaled_h), Image.LANCZOS)
        # Card art sits slightly above centre, so bias the crop upward.
        top = max(0, round((scaled_h - ROW_H) * 0.42))
        image = image.crop((0, top, width, top + ROW_H))

        # Card art is bright and busy, and the name sits on the left. Composite
        # a horizontal gradient -- near-solid dark under the text, fading right
        # so the art still reads.
        floor, span = (250, 120) if faded else (232, 190)
        gradient = Image.new("L", (width, 1))
        gradient.putdata(
            [int(floor - span * (x / max(width - 1, 1)) ** 0.7) for x in range(width)]
        )
        dark = Image.new("RGB", image.size, (12, 15, 22))
        image = Image.composite(dark, image, gradient.resize((width, ROW_H)))

        photo = ImageTk.PhotoImage(image)
        self._tile_photos[key] = photo
        return photo

    def set_deck(self, rows: list[Row], header: str = "") -> None:
        """rows are (card_id, label, count, style)."""
        self._deck_rows = rows
        self._deck_header = header
        self._redraw(self.deck_canvas, rows, header, "No deck detected yet — queue for a game.")

    def set_opponent_cards(self, rows: list[Row], header: str = "") -> None:
        self._opp_rows = rows
        self._opp_header = header
        self._redraw(self.opp_canvas, rows, header, "Archetype not identified yet.")

    def _redraw(self, canvas: tk.Canvas, rows: list[Row], header: str, empty_text: str) -> None:
        canvas.delete("all")
        width = max(canvas.winfo_width(), 200)
        y = 0

        if header:
            canvas.create_text(6, y + 9, anchor="w", text=header, fill=ACCENT, font=FONT_BOLD)
            y += 22

        if not rows:
            canvas.create_text(6, y + 9, anchor="w", text=empty_text, fill=FG_DIM, font=FONT)
            return

        missing_art = False
        for card_id, label, count, style in rows:
            if style == "caption":
                canvas.create_text(
                    6, y + 8, anchor="w", text=label, fill=FG_DIM, font=("Segoe UI Semibold", 8)
                )
                y += 18
                continue

            photo = self._tile_photo(card_id, width, faded=(style == "played"))
            if photo is not None:
                canvas.create_image(0, y, anchor="nw", image=photo)
            else:
                missing_art = True
                canvas.create_rectangle(0, y, width, y + ROW_H - 2, fill=BG, outline="")

            colour = {"played": FG_DIM, "threat": BAD}.get(style, FG)
            canvas.create_text(
                8, y + ROW_H // 2, anchor="w", text=label, fill=colour, font=FONT_CARD
            )
            if count > 1:
                canvas.create_text(
                    width - 10, y + ROW_H // 2, anchor="e", text=f"{count}",
                    fill=WARN, font=FONT_BOLD,
                )
            y += ROW_H

        canvas.configure(scrollregion=(0, 0, width, y))
        if missing_art:
            self.root.after(600, self._poll_tiles)

    STEP_H = 30

    def set_plan(self, plan, card_lookup) -> None:
        """Draw the turn as numbered steps. `card_lookup` maps a name to a Card."""
        canvas = self.plan_canvas
        canvas.delete("all")
        self._plan = (plan, card_lookup)

        width = max(canvas.winfo_width(), 200)
        if plan is None or plan.is_empty:
            canvas.configure(height=self.STEP_H)
            canvas.create_text(
                8, self.STEP_H // 2, anchor="w",
                text="No plan yet — waiting for your turn.", fill=FG_DIM, font=FONT,
            )
            return

        y = 0
        # A plan written during the opponent's turn predates their plays and
        # your draw, so it must never read as final.
        status = getattr(plan, "_status", "fresh")
        if status != "fresh":
            banner, colour = {
                "draft": ("DRAFT — opponent still playing, will recheck", WARN),
                "stale": ("STALE — board has moved on, recomputing", BAD),
            }[status]
            canvas.create_rectangle(0, y, width, y + 20, fill=BG, outline="")
            canvas.create_text(
                8, y + 10, anchor="w", text=banner, fill=colour,
                font=("Segoe UI Semibold", 8),
            )
            y += 22

        if plan.summary:
            canvas.create_text(
                8, y + 11, anchor="w", text=plan.summary,
                fill=FG_DIM if status != "fresh" else GOOD,
                font=FONT_BOLD, width=width - 16,
            )
            y += 26

        missing_art = False
        for index, step in enumerate(plan.steps, start=1):
            card = card_lookup(step.card)
            photo = self._tile_photo(card.card_id, width, faded=True) if card else None
            if photo is not None:
                canvas.create_image(0, y, anchor="nw", image=photo)
            else:
                if card is not None:
                    missing_art = True
                canvas.create_rectangle(0, y, width, y + self.STEP_H - 2, fill=BG, outline="")

            # Badge: a number for ordered actions, a green tick / red cross for
            # mulligan decisions -- those are not a sequence, they are verdicts.
            cy = y + self.STEP_H // 2
            style = getattr(step, "badge_style", "normal")
            fill = {"good": GOOD, "bad": BAD}.get(style, ACCENT)
            glyph = {"good": "✓", "bad": "✕"}.get(style, str(index))
            canvas.create_oval(6, cy - 9, 24, cy + 9, fill=fill, outline="")
            canvas.create_text(15, cy, text=glyph, fill=BG_HEADER, font=FONT_BOLD)

            colour = {"good": GOOD, "bad": BAD}.get(
                style, BAD if step.action == "attack" else FG
            )
            canvas.create_text(32, cy, anchor="w", text=step.label(), fill=colour, font=FONT_CARD)
            if step.note:
                canvas.create_text(
                    width - 8, cy, anchor="e", text=step.note, fill=FG_DIM, font=("Segoe UI", 8)
                )
            y += self.STEP_H

        if plan.watch_for:
            y += 4
            canvas.create_text(
                8, y + 8, anchor="w",
                text="Play around: " + ", ".join(plan.watch_for),
                fill=WARN, font=("Segoe UI", 8), width=width - 16,
            )
            y += 20

        canvas.configure(height=max(y, self.STEP_H))
        if missing_art:
            self.root.after(600, self._poll_tiles)

    # -- hover tooltips ----------------------------------------------------

    def _bind_tooltip(self, canvas: tk.Canvas, source: str) -> None:
        canvas.bind("<Motion>", lambda e: self._on_hover(e, source))
        canvas.bind("<Leave>", lambda _e: self._hide_tooltip())

    def _row_at(self, source: str, y: int) -> str:
        """card_id of the row under the cursor, accounting for header/captions."""
        rows = self._deck_rows if source == "deck" else self._opp_rows
        header = self._deck_header if source == "deck" else self._opp_header
        top = 22 if header else 0
        for card_id, _label, _count, style in rows:
            height = 18 if style == "caption" else ROW_H
            if top <= y < top + height:
                return "" if style == "caption" else card_id
            top += height
        return ""

    def _on_hover(self, event: tk.Event, source: str) -> None:
        card_id = self._row_at(source, event.y)
        if card_id == self._tooltip_for:
            return
        self._tooltip_for = card_id
        if not card_id or self.describe_card is None:
            self._hide_tooltip()
            return

        text = self.describe_card(card_id)
        if not text:
            self._hide_tooltip()
            return

        if self._tooltip is None:
            self._tooltip = tk.Toplevel(self.root)
            self._tooltip.overrideredirect(True)
            self._tooltip.attributes("-topmost", True)
            self._tooltip_label = tk.Label(
                self._tooltip, justify="left", bg="#0d1017", fg=FG,
                font=FONT, wraplength=300, padx=10, pady=8,
                relief="solid", bd=1,
            )
            self._tooltip_label.pack()

        self._tooltip_label.configure(text=text)
        # Place it to the side the overlay is NOT docked against, so the
        # tooltip never covers the game window.
        self._tooltip.update_idletasks()
        width = self._tooltip.winfo_width()
        x = self.root.winfo_rootx() - width - 6
        if x < 0:
            x = self.root.winfo_rootx() + self.root.winfo_width() + 6
        y = min(event.y_root - 20, self.root.winfo_screenheight() - self._tooltip.winfo_height() - 10)
        self._tooltip.geometry(f"+{x}+{max(0, y)}")
        self._tooltip.deiconify()

    def _hide_tooltip(self) -> None:
        self._tooltip_for = ""
        if self._tooltip is not None:
            self._tooltip.withdraw()

    def _poll_tiles(self) -> None:
        if self.tiles.drain():
            self._redraw(self.deck_canvas, self._deck_rows, self._deck_header, "")
            self._redraw(self.opp_canvas, self._opp_rows, self._opp_header, "")
            if self._plan is not None:
                self.set_plan(*self._plan)
        elif self._deck_rows or self._opp_rows:
            self.root.after(900, self._poll_tiles)

    def set_advice(self, text: str, level: str = "") -> None:
        self._write(self.advice, [(text, level)])

    def after(self, delay_ms: int, callback: Callable[[], None]) -> None:
        self.root.after(delay_ms, callback)

    def run(self) -> None:
        self.root.mainloop()
