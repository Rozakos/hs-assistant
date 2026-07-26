"""Parse Power.log lines into structured events.

Power.log is indentation-sensitive: a FULL_ENTITY or SHOW_ENTITY line is
followed by its tag lines at a deeper indent. The parser therefore keeps a
"current entity" context and attaches subsequent tag lines to it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

LINE_RE = re.compile(
    r"^(?P<level>\w) (?P<ts>[\d:.]+) (?P<method>[\w.]+)\(\) - (?P<body>.*)$"
)

ENTITY_RE = re.compile(
    r"\[entityName=(?P<name>.*?) id=(?P<id>\d+) zone=(?P<zone>\w+) "
    r"zonePos=(?P<zone_pos>-?\d+) cardId=(?P<card_id>[^\s\]]*) player=(?P<player>\d+)\]"
)

TAG_CHANGE_RE = re.compile(
    r"^TAG_CHANGE Entity=(?P<entity>.+?) tag=(?P<tag>\w+) value=(?P<value>\S+)"
)
# "Updating" comes in two shapes: with an Entity= prefix, and as a bare
# [entityName=... ] bracket. Both appear in real logs.
FULL_ENTITY_RE = re.compile(
    r"^FULL_ENTITY - (?:Creating|Updating) "
    r"(?:ID=(?P<id>\d+)|(?:Entity=)?(?P<entity>\[.*?\]|\S+)) "
    r"CardID=(?P<card_id>\S*)\s*$"
)
SHOW_ENTITY_RE = re.compile(
    r"^SHOW_ENTITY - Updating Entity=(?P<entity>.+?) CardID=(?P<card_id>\S*)\s*$"
)
CHANGE_ENTITY_RE = re.compile(
    r"^CHANGE_ENTITY - Updating Entity=(?P<entity>.+?) CardID=(?P<card_id>\S*)\s*$"
)
HIDE_ENTITY_RE = re.compile(
    r"^HIDE_ENTITY - Entity=(?P<entity>.+?) tag=(?P<tag>\w+) value=(?P<value>\S+)"
)
TAG_RE = re.compile(r"^tag=(?P<tag>\w+) value=(?P<value>\S+)")
PLAYER_RE = re.compile(r"^Player EntityID=(?P<id>\d+) PlayerID=(?P<player_id>\d+)")
GAME_ENTITY_RE = re.compile(r"^GameEntity EntityID=(?P<id>\d+)")
BLOCK_START_RE = re.compile(r"^BLOCK_START BlockType=(?P<block_type>\w+) Entity=(?P<entity>.+?) EffectCardId=")
PLAYER_NAME_RE = re.compile(r"PlayerID=(?P<player_id>\d+), PlayerName=(?P<name>\S+)")


@dataclass
class EntityRef:
    """A reference to an entity as it appeared in the log."""

    entity_id: int | None = None
    name: str = ""
    card_id: str = ""
    zone: str = ""
    player: int | None = None

    @property
    def is_game(self) -> bool:
        return self.name == "GameEntity"


def parse_entity_ref(raw: str) -> EntityRef:
    """Parse the several shapes an Entity= value can take."""
    raw = raw.strip()
    match = ENTITY_RE.search(raw)
    if match:
        return EntityRef(
            entity_id=int(match["id"]),
            name=match["name"],
            card_id=match["card_id"],
            zone=match["zone"],
            player=int(match["player"]),
        )
    if raw.isdigit():
        return EntityRef(entity_id=int(raw))
    # Bare player name, or the literal "GameEntity".
    return EntityRef(name=raw)


# --- events ---------------------------------------------------------------


@dataclass
class Event:
    kind: str
    entity: EntityRef | None = None
    entity_id: int | None = None
    card_id: str = ""
    tag: str = ""
    value: str = ""
    tags: dict[str, str] = field(default_factory=dict)
    block_type: str = ""
    player_id: int | None = None
    name: str = ""


class PowerLogParser:
    """Feed it Power.log lines; get back events.

    Tag lines are buffered onto the entity they belong to, so an entity event
    is only emitted once all of its tags have been seen.
    """

    def __init__(self) -> None:
        self._pending: Event | None = None
        self._pending_indent = -1

    def feed(self, line: str) -> list[Event]:
        match = LINE_RE.match(line)
        if not match:
            return []

        method = match["method"]
        body = match["body"]

        if method == "GameState.DebugPrintGame":
            name_match = PLAYER_NAME_RE.search(body)
            if name_match:
                return [
                    Event(
                        kind="player_name",
                        player_id=int(name_match["player_id"]),
                        name=name_match["name"],
                    )
                ]
            return []

        if method != "GameState.DebugPrintPower":
            return []

        indent = len(body) - len(body.lstrip(" "))
        content = body.strip()
        if not content:
            return []

        # A tag line belonging to the entity we are currently accumulating.
        if self._pending is not None and indent > self._pending_indent:
            tag_match = TAG_RE.match(content)
            if tag_match:
                self._pending.tags[tag_match["tag"]] = tag_match["value"]
                return []

        events = self._flush()
        events.extend(self._parse_content(content, indent))
        return events

    def flush(self) -> list[Event]:
        """Emit any entity still accumulating tags. Call when the log goes idle."""
        return self._flush()

    def _flush(self) -> list[Event]:
        if self._pending is None:
            return []
        pending, self._pending = self._pending, None
        self._pending_indent = -1
        return [pending]

    def _begin(self, event: Event, indent: int) -> list[Event]:
        self._pending = event
        self._pending_indent = indent
        return []

    def _parse_content(self, content: str, indent: int) -> list[Event]:
        if content.startswith("CREATE_GAME"):
            return [Event(kind="create_game")]

        match = GAME_ENTITY_RE.match(content)
        if match:
            return self._begin(Event(kind="game_entity", entity_id=int(match["id"])), indent)

        match = PLAYER_RE.match(content)
        if match:
            return self._begin(
                Event(
                    kind="player_entity",
                    entity_id=int(match["id"]),
                    player_id=int(match["player_id"]),
                ),
                indent,
            )

        match = FULL_ENTITY_RE.match(content)
        if match:
            ref = parse_entity_ref(match["entity"]) if match["entity"] else None
            entity_id = int(match["id"]) if match["id"] else (ref.entity_id if ref else None)
            return self._begin(
                Event(
                    kind="full_entity",
                    entity_id=entity_id,
                    card_id=match["card_id"],
                    entity=ref,
                ),
                indent,
            )

        for regex, kind in ((SHOW_ENTITY_RE, "show_entity"), (CHANGE_ENTITY_RE, "change_entity")):
            match = regex.match(content)
            if match:
                ref = parse_entity_ref(match["entity"])
                return self._begin(
                    Event(kind=kind, entity_id=ref.entity_id, card_id=match["card_id"], entity=ref),
                    indent,
                )

        match = TAG_CHANGE_RE.match(content)
        if match:
            ref = parse_entity_ref(match["entity"])
            return [
                Event(
                    kind="tag_change",
                    entity=ref,
                    entity_id=ref.entity_id,
                    tag=match["tag"],
                    value=match["value"],
                )
            ]

        match = HIDE_ENTITY_RE.match(content)
        if match:
            ref = parse_entity_ref(match["entity"])
            return [
                Event(
                    kind="tag_change",
                    entity=ref,
                    entity_id=ref.entity_id,
                    tag=match["tag"],
                    value=match["value"],
                )
            ]

        match = BLOCK_START_RE.match(content)
        if match:
            ref = parse_entity_ref(match["entity"])
            return [
                Event(
                    kind="block_start",
                    block_type=match["block_type"],
                    entity=ref,
                    entity_id=ref.entity_id,
                )
            ]

        if content.startswith("BLOCK_END"):
            return [Event(kind="block_end")]

        return []
