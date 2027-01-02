"""Render the in-game move markers over a sketch of the board, on any display.

    python tools/preview_marks.py OUTDIR

The sketch is not Hearthstone: it places rough card and hero shapes where they
usually are, to judge how the markers read. Alignment needs the real game.
"""

import sys
import tkinter as tk
from pathlib import Path

from PIL import ImageGrab

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hs_assistant.geometry import move_point, render_rect  # noqa: E402
from hs_assistant.ingame import InGameOverlay  # noqa: E402


def sketch(canvas, width, height, hand, mine, theirs):
    rect = render_rect(width, height)
    u = rect.height
    cx, top = width / 2, rect.top
    canvas.create_rectangle(0, 0, width, height, fill="#111111", width=0)
    canvas.create_rectangle(rect.left, top, rect.right, rect.bottom, fill="#6b5438", width=0)

    def at(x, y):
        return cx + x * u, top + y * u

    def oval(x, y, rx, ry, fill, text):
        px, py = at(x, y)
        canvas.create_oval(px-rx*u, py-ry*u, px+rx*u, py+ry*u, fill=fill, outline="#222")
        canvas.create_text(px, py, text=text, fill="white", font=("TkDefaultFont", -round(.022*u)))

    oval(0, .18, .07, .085, "#7a2e2e", "enemy hero")
    oval(0, .76, .07, .085, "#2e4d7a", "your hero")
    oval(.16, .21, .045, .045, "#555", "power")
    oval(.166, .76, .045, .045, "#555", "power")
    oval(.555, .456, .07, .028, "#a8861d", "END TURN")
    for zone, count, y, colour in ((4, mine, .545, "#3b6b3b"), (5, theirs, .369, "#6b3b3b")):
        for slot in range(count):
            oval((slot-(count-1)/2)*.135, y, .058, .072, colour, f"minion {slot+1}")
    for slot in range(hand):
        px, py = move_point(3, slot, hand, width, height)
        canvas.create_rectangle(px-.03*u, py-.035*u, px+.085*u, py+.14*u, fill="#d8c9a0", outline="#222")
        canvas.create_text(px+.025*u, py+.03*u, text=f"card {slot+1}", font=("TkDefaultFont", -round(.018*u)))


def render(root, path, width, height, source, target=None, hand=5, mine=3, theirs=3, place=None):
    window = tk.Toplevel(root)
    window.overrideredirect(True)
    window.geometry(f"{width}x{height}+0+0")
    canvas = tk.Canvas(window, width=width, height=height, highlightthickness=0)
    canvas.pack()
    sketch(canvas, width, height, hand, mine, theirs)
    marks = InGameOverlay.__new__(InGameOverlay)
    marks.canvas = canvas
    marks.draw_move(source, target, width, height, place)
    window.lift()
    for _ in range(5):
        root.update()
        root.after(60)
        root.update_idletasks()
    ImageGrab.grab(bbox=(0, 0, width, height), xdisplay=window.winfo_screen()).save(path)
    window.destroy()


SCENES = {
    "place_between": dict(source=(3, 1, 5), place=(1, 3)),
    "place_right": dict(source=(3, 4, 5), target=(5, 0, 3), place=(3, 3)),
    "attack_face": dict(source=(4, 0, 3), target=(2, 0, 1)),
    "attack_minion_7v7": dict(source=(4, 6, 7), target=(5, 0, 7), mine=7, theirs=7),
    "hero_attack": dict(source=(1, 0, 1), target=(5, 1, 3)),
    "spell_10_cards_last": dict(source=(3, 9, 10), target=(5, 2, 3), hand=10),
    "play_minion_1_card": dict(source=(3, 0, 1), hand=1),
    "play_minion_4_cards": dict(source=(3, 1, 4), hand=4),
    "heal_own_hero": dict(source=(3, 0, 7), target=(1, 0, 1), hand=7),
    "hero_power_face": dict(source=(6, 0, 1), target=(2, 0, 1)),
    "end_turn": dict(source=(0, 0, 1), mine=1, theirs=0),
}

if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "marks")
    out.mkdir(parents=True, exist_ok=True)
    root = tk.Tk()
    root.withdraw()
    for name, scene in SCENES.items():
        render(root, out / f"{name}_16x9.png", 1920, 1080, **scene)
    for name in ("spell_10_cards_last", "attack_minion_7v7"):
        render(root, out / f"{name}_21x9.png", 2560, 1080, **SCENES[name])
        render(root, out / f"{name}_16x10.png", 1920, 1200, **SCENES[name])
