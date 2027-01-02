"""Where things are on the Hearthstone screen.

The log tells us *what* is in hand and in what order; it never says where a
card physically sits. This module converts a card's index into pixels so the
in-game overlay can mark it.

Everything is expressed as a fraction of the **render area**, not the window.
Hearthstone draws at 16:9 and fills the height, so on an ultrawide the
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

    The height always fills. A window wider than 16:9 gets bars left and right; a
    narrower one cuts the sides off (seen at 1.58), so left can be below zero.
    """
    if width <= 0 or height <= 0:
        return Rect(0, 0, max(width, 1), max(height, 1))

    render_w = round(height * ASPECT)
    return Rect((width - render_w) // 2, 0, render_w, height)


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


# --- hand ------------------------------------------------------------------
#
# The in-game hand fans along an arc: cards are centred on a fixed point, the
# gap between them shrinks as the hand grows, and the middle cards sit higher
# than the ends. Measured from calibration frames on a 1920x1080 client rect
# by reading mana-gem centres against a pixel ruler:
#
#   4 cards  gems at 655, 795, 940, 1085          pitch 143, mid 870
#   8 cards  gems at 620, 690, 762, 833, 906,
#                    978, 1050, 1122              pitch  72, mid 871
#
# pitch * n is 572 in both cases, so the fan has a fixed total sweep and the
# gap is simply divided among however many cards are held.
#
# NOTE: this is fitted from two hand sizes. It has NOT been checked against a
# live game -- run `python main.py --calibrate hand` and confirm the rings land
# on the cards before trusting it. Automated gem detection across the full
# frame set was too unreliable to widen the fit (a fixed UI element at x~1235
# is detected in nearly every frame), so these came from reading two rulers.

HAND_MID_X = 870 / 1920      # 0.4531 -- the fan is centred left of screen centre
HAND_SWEEP = 572 / 1920      # 0.2979 -- pitch * card count, constant
HAND_Y = 975 / 1080          # 0.9028 -- gem row at the middle of the fan
HAND_ARC_RISE = 62 / 1080    # 0.0574 -- how much lower the outermost card sits
HAND_RADIUS = 0.026


def hand_card_centres(count: int, width: int, height: int) -> list[tuple[int, int]]:
    """Mana-gem centres of the cards in hand, left to right.

    Returns [] for an empty hand. The y follows the fan arc, so the outermost
    cards sit lower than the middle ones.
    """
    if count <= 0:
        return []

    rect = render_rect(width, height)
    pitch = HAND_SWEEP / count
    first = -(count - 1) / 2

    spots = []
    for i in range(count):
        offset = first + i
        # Normalised distance from the middle of the fan, 0 at centre, 1 at edge.
        edge = abs(offset) / max((count - 1) / 2, 1)
        spots.append(
            rect.at(HAND_MID_X + offset * pitch, HAND_Y + HAND_ARC_RISE * edge * edge)
        )
    return spots


def hand_mark_radius(width: int, height: int) -> int:
    return max(12, round(render_rect(width, height).width * HAND_RADIUS))


# --- choices ----------------------------------------------------------------
#
# Measured on a live Discover with three cards, in render heights. Four cards are
# drawn smaller to fit; their pitch is an estimate.

CHOICE_Y = .410
CHOICE_PITCH = .381
CHOICE_HALF_W, CHOICE_HALF_H = .168, .209


def choice_pitch(count: int) -> float:
    return CHOICE_PITCH * min(1, 3 / count)


def move_point(zone: int, slot: int, count: int, width: int, height: int):
    """Mira token to client pixels. Offsets are in render-area heights."""
    rect = render_rect(width, height)
    centre = width / 2
    fixed = {1: (0, .76), 2: (0, .18), 6: (.166, .76), 7: (.16, .21)}
    if zone == 0:  # End Turn
        x, y = .555, .456
    elif zone in fixed:
        x, y = fixed[zone]
    elif not 0 <= slot < count:
        return None
    elif zone == 3:
        # Aim just inside the exposed edge beside the mana gem.
        offset = slot - (count - 1) / 2
        x = -.08 + offset * min(.133, .55 / count) + .032
        y = .906 + min(.044, .014 * abs(offset) ** 2)
    elif zone in (4, 5):
        x = (slot - (count - 1) / 2) * .135
        y = .545 if zone == 4 else .369
    elif zone == 8:
        x, y = (slot - (count - 1) / 2) * choice_pitch(count), CHOICE_Y
    else:
        return None
    return round(centre + x * rect.height), round(rect.top + y * rect.height)


def gap_point(position: int, count: int, width: int, height: int):
    """The spot on your side between minions where a new one goes."""
    rect = render_rect(width, height)
    return round(width / 2 + (position - count / 2) * .135 * rect.height), round(rect.top + .545 * rect.height)
