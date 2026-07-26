"""Where things are on the Hearthstone screen.

The log tells us *what* is in hand and in what order; it never says where a
card physically sits. This module converts a card's index into pixels so the
in-game overlay can mark it.

Everything is expressed as a fraction of the **render area**, not the window.
Hearthstone draws at 16:9 and pillarboxes the remainder, so on an ultrawide the
window is much wider than the picture -- measuring against the window would put
every mark off by half the bar width.

The constants below are calibrated against captures/calibration/ frames. If a
patch moves the UI, re-measure rather than nudging them blind: `--calibrate`
draws numbered rings at the computed spots so you can see the error directly.
"""

from __future__ import annotations

from dataclasses import dataclass

ASPECT = 16 / 9


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    def at(self, fx: float, fy: float) -> tuple[int, int]:
        """Point at fractional position (0..1, 0..1) within this rect."""
        return (round(self.left + fx * self.width), round(self.top + fy * self.height))


def render_rect(width: int, height: int) -> Rect:
    """The 16:9 area Hearthstone actually draws into, centred in the window.

    A window wider than 16:9 gets vertical pillarbox bars; a taller one gets
    horizontal letterbox bars. Either way the picture is centred.
    """
    if width <= 0 or height <= 0:
        return Rect(0, 0, max(width, 1), max(height, 1))

    if width / height > ASPECT:
        # Too wide: full height, bars left and right.
        render_w = round(height * ASPECT)
        return Rect((width - render_w) // 2, 0, render_w, height)

    # Too tall (or exact): full width, bars top and bottom.
    render_h = round(width / ASPECT)
    return Rect(0, (height - render_h) // 2, width, render_h)


# --- mulligan ---------------------------------------------------------------
#
# The mulligan deals 3 cards (on the play) or 4 (on the draw, with the Coin).
# They are centred horizontally, evenly spaced, and sit slightly above the
# vertical middle. This is by far the simplest layout in the game -- no fan
# arc, no variable overlap -- which is why it is the first one implemented.

# Measured from captures/calibration on a 1920x1080 client rect:
#   card centres  x = 620, 960, 1304   (pitch 342, dead centre on 960)
#   card span     y = 398..659         (centre 528, height 261)
MULLIGAN_Y = 528 / 1080  # 0.4889
"""Vertical centre of a mulligan card, as a fraction of render height."""

MULLIGAN_PITCH = 342 / 1920  # 0.1781
"""Horizontal distance between adjacent card centres, fraction of render width."""

MULLIGAN_RADIUS = 0.045
"""Mark radius, fraction of render width -- roughly half a card's width, so the
ring sits inside the art without covering the name or the mana cost."""


def mulligan_card_centres(count: int, width: int, height: int) -> list[tuple[int, int]]:
    """Centres of the mulligan cards, left to right, in window coordinates."""
    if count <= 0:
        return []

    rect = render_rect(width, height)
    # Cards straddle the centre line: 3 cards -> offsets -1, 0, +1;
    # 4 cards -> -1.5, -0.5, +0.5, +1.5.
    first = -(count - 1) / 2
    return [
        rect.at(0.5 + (first + i) * MULLIGAN_PITCH, MULLIGAN_Y)
        for i in range(count)
    ]


def mulligan_mark_radius(width: int, height: int) -> int:
    return max(18, round(render_rect(width, height).width * MULLIGAN_RADIUS))
