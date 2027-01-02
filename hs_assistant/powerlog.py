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
# The game prints every move it would accept right now, with the reason it
# refuses the others. This is the authority on what is legal.
OPTION_RE = re.compile(r"^option (?P<number>\d+) type=(?P<type>\w+) mainEntity=(?P<entity>.*?) error=(?P<error>\w+)")
SUB_OPTION_RE = re.compile(r"^subOption \d+ entity=(?P<entity>.*?) error=(?P<error>\w+)")
TARGET_RE = re.compile(r"^target \d+ entity=(?P<entity>.*?) error=(?P<error>\w+)")
# UNKNOWN ENTITY nests brackets, which ENTITY_RE cannot span.
ENTITY_ID_RE = re.compile(r" id=(\d+) zone=")
CHOICES_RE = re.compile(r"^id=(?P<id>\d+) .*ChoiceType=(?P<type>\w+) CountMin=(?P<min>\d+) CountMax=(?P<max>\d+)")
CHOICE_ITEM_RE = re.compile(r"^(?P<kind>Source|Entities\[\d+\])=(?P<entity>.*)$")
CHOICE_ID_RE = re.compile(r"^id=(\d+)\b")
SENT_RE = re.compile(r"selectedOption=(\d+) selectedSubOption=(-?\d+) selectedTarget=(\d+)")
BLOCK_START_RE = re.compile(r"^BLOCK_START BlockType=(?P<block_type>\w+) Entity=(?P<entity>.+?) EffectCardId=")
PLAYER_NAME_RE = re.compile(r"PlayerID=(?P<player_id>\d+), PlayerName=(?P<name>.+?)\s*$")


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


@dataclass
class Option:
    """One thing you could click, as the game itself judged it."""

    entity_id: int
    error: str = "NONE"
    targets: list[int] = field(default_factory=list)
    has_target_list: bool = False
    """The game listed targets, so this needs (or can take) one."""
    subs: list[Option] = field(default_factory=list)
    """The halves of a Choose One card, left to right, each with its own targets."""

    @property
    def ok(self) -> bool:
        return self.error == "NONE"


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
    options: dict[int, Option] | None = None
    choices: list[EntityRef] = field(default_factory=list)
    """Cards offered by a Discover; entity is the card that offers them."""
    sub: int = -1
    """kind "sent": which half of a Choose One card was played, from zero."""
    target: int | None = None


class PowerLogParser:
    """Feed it Power.log lines; get back events.

    Tag lines are buffered onto the entity they belong to, so an entity event
    is only emitted once all of its tags have been seen.
    """

    def __init__(self) -> None:
        self._pending: Event | None = None
        self._pending_indent = -1
        self._options: dict[int, Option] | None = None
        self._option: Option | None = None
        self._parent: Option | None = None  # whose subOptions are being read
        self._listed: dict[int, int] = {}  # option number -> entity, until the move is sent
        self._choice: Event | None = None
        self._sent_choices = -1
        # How much of the open block has been handed out already.
        self._sent_tags = -1
        self._sent_options = -1

    def _feed_option(self, body: str) -> list[Event]:
        content = body.strip()
        if content.startswith("id="):
            events = self._flush()
            self._options, self._option = {}, None
            self._listed = {}
            return events
        if self._options is None:
            return []

        if content.startswith("subOption "):
            # Choose One and Titan abilities. Their targets are not the
            # parent's: a Titan would seem able to attack whatever they hit.
            self._option = None
            match = SUB_OPTION_RE.match(content)
            found = ENTITY_ID_RE.search(match["entity"]) if match else None
            if found and self._parent is not None:
                self._option = Option(int(found[1]), match["error"])
                self._parent.subs.append(self._option)
            return []

        match = OPTION_RE.match(content)
        if match:
            self._option = self._parent = None
            found = ENTITY_ID_RE.search(match["entity"])
            # Retail logs use INVALID for the empty mainEntity on option zero,
            # even on turns where the subsequent SendOption selects it.
            if (match["type"] == "END_TURN" and not match["entity"]
                    and match["error"] in ("NONE", "INVALID")):
                self._options[0] = Option(0)  # No source entity for End Turn.
                self._listed[int(match["number"])] = 0
            elif match["type"] == "POWER" and found:
                self._option = self._parent = Option(int(found[1]), match["error"])
                self._options[self._option.entity_id] = self._option
                self._listed[int(match["number"])] = self._option.entity_id
            return []
        match = TARGET_RE.match(content)
        if match and self._option is not None:
            self._option.has_target_list = True
            found = ENTITY_ID_RE.search(match["entity"])
            if match["error"] == "NONE" and found:
                target = int(found[1])
                if target not in self._option.targets:
                    self._option.targets.append(target)
        return []

    def _feed_choices(self, body: str) -> list[Event]:
        """A Discover (or any "pick one of these") the game is showing."""
        content = body.strip()
        match = CHOICES_RE.match(content)
        if match:
            events = self._flush()
            if match["type"] == "GENERAL":
                self._choice = Event(kind="choice", entity_id=int(match["id"]),
                                     value=f"{match['min']}-{match['max']}")
            return events
        match = CHOICE_ITEM_RE.match(content)
        if match and self._choice is not None:
            # Hidden cards print nested brackets; only the number is readable.
            ref = parse_entity_ref(match["entity"])
            if ref.entity_id is None and (found := ENTITY_ID_RE.search(match["entity"])):
                ref = EntityRef(entity_id=int(found[1]))
            if match["kind"] == "Source":
                self._choice.entity = ref
            else:
                self._choice.choices.append(ref)
        return []

    def feed(self, line: str) -> list[Event]:
        match = LINE_RE.match(line)
        if not match:
            return []

        method = match["method"]
        body = match["body"]

        if method == "GameState.DebugPrintOptions":
            return self._feed_option(body)

        if method == "GameState.DebugPrintEntityChoices":
            return self._feed_choices(body)

        if method == "GameState.SendOption":
            found = SENT_RE.search(body)
            source = self._listed.get(int(found[1])) if found else None
            events = self._flush()
            if source is not None:
                events.append(Event(kind="sent", entity_id=source, sub=int(found[2]), target=int(found[3]) or None))
            return events

        if method in ("GameState.SendChoices", "GameState.DebugPrintEntitiesChosen"):
            found = CHOICE_ID_RE.match(body.strip())
            return self._flush() + [Event(kind="chosen", entity_id=int(found[1]))] if found else []

        if method == "ChoiceCardMgr.WaitThenShowChoices":
            # The cards are on screen from here, seconds after the game decided on them.
            found = CHOICE_ID_RE.match(body.strip())
            if found and body.rstrip().endswith("BEGIN"):
                return self._flush() + [Event(kind="choice_shown", entity_id=int(found[1]))]
            return []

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
            key, _, value = body.strip().partition("=")
            if key in ("GameType", "FormatType"):
                return [Event(kind="game_info", tag=key, value=value.strip())]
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
        """Emit what has been read so far. Call when the log goes quiet.

        The block stays open: a read can end halfway through an entity or the
        list of moves, and the rest must still find its owner next time.
        """
        return self._emit()

    def _emit(self) -> list[Event]:
        events: list[Event] = []
        if self._pending is not None and len(self._pending.tags) != self._sent_tags:
            events.append(self._pending)
            self._sent_tags = len(self._pending.tags)
        if self._options is not None:
            size = sum(1 + len(o.targets) + sum(1 + len(s.targets) for s in o.subs)
                       for o in self._options.values())
            if size != self._sent_options:
                events.append(Event(kind="options", options=self._options))
                self._sent_options = size
        if self._choice is not None and len(self._choice.choices) != self._sent_choices:
            events.append(self._choice)
            self._sent_choices = len(self._choice.choices)
        return events

    def _flush(self) -> list[Event]:
        """Emit and close the open block: something new is starting."""
        events = self._emit()
        self._pending = None
        self._pending_indent = -1
        self._options = self._option = self._parent = self._choice = None
        self._sent_tags = self._sent_options = self._sent_choices = -1
        return events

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
