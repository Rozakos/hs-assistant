"""Decode Hearthstone deckstrings.

Format (version 1): base64 over a stream of varints.
    byte 0        reserved, always 0
    varint        version (1)
    varint        format (1=wild, 2=standard, 3=classic, 4=twist)
    varint n      hero count, then n dbfIds
    varint n      single-copy count, then n dbfIds
    varint n      double-copy count, then n dbfIds
    varint n      n-copy count, then n (dbfId, count) pairs
    [byte 1]      optional sideboard marker, then varint n, then n
                  (cardDbfId, ownerDbfId) pairs
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field

FORMATS = {1: "Wild", 2: "Standard", 3: "Classic", 4: "Twist"}


class DeckstringError(ValueError):
    pass


class _Reader:
    def __init__(self, data: bytes):
        self._data = data
        self._pos = 0

    @property
    def exhausted(self) -> bool:
        return self._pos >= len(self._data)

    def byte(self) -> int:
        if self.exhausted:
            raise DeckstringError("unexpected end of deckstring")
        value = self._data[self._pos]
        self._pos += 1
        return value

    def varint(self) -> int:
        result = 0
        shift = 0
        while True:
            byte = self.byte()
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7
            if shift > 63:
                raise DeckstringError("varint too long")


@dataclass
class Deck:
    format: str
    hero_dbf_ids: list[int]
    cards: dict[int, int] = field(default_factory=dict)
    """dbfId -> copies in the deck."""
    sideboard: dict[int, list[int]] = field(default_factory=dict)
    """owner dbfId -> list of card dbfIds (E.T.C., Zilliax modules, etc.)."""

    @property
    def total_cards(self) -> int:
        return sum(self.cards.values())


def decode(deckstring: str) -> Deck:
    try:
        raw = base64.b64decode(deckstring, validate=True)
    except Exception as exc:
        raise DeckstringError(f"not valid base64: {exc}") from exc

    reader = _Reader(raw)
    if reader.byte() != 0:
        raise DeckstringError("missing reserved leading zero byte")

    version = reader.varint()
    if version != 1:
        raise DeckstringError(f"unsupported deckstring version {version}")

    fmt = reader.varint()
    heroes = [reader.varint() for _ in range(reader.varint())]

    cards: dict[int, int] = {}
    for copies in (1, 2):
        for _ in range(reader.varint()):
            cards[reader.varint()] = copies
    for _ in range(reader.varint()):
        dbf_id = reader.varint()
        cards[dbf_id] = reader.varint()

    # Sideboards are a later addition; older strings simply end here.
    sideboard: dict[int, list[int]] = {}
    if not reader.exhausted:
        try:
            if reader.byte() == 1:
                for _ in range(reader.varint()):
                    card_dbf_id = reader.varint()
                    owner_dbf_id = reader.varint()
                    sideboard.setdefault(owner_dbf_id, []).append(card_dbf_id)
        except DeckstringError:
            pass  # trailing bytes we don't understand -- the main deck is still good

    return Deck(
        format=FORMATS.get(fmt, f"Format{fmt}"),
        hero_dbf_ids=heroes,
        cards=cards,
        sideboard=sideboard,
    )
