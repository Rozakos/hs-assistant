"""Track a Hearthstone game from Power.log events.

Everything here is derived from the log -- there is no screen reading, so
zones, mana, health and card identities are exact rather than inferred.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from .cards import CardDB, Card, clean_card_text, pretty_class
from .powerlog import Event, Option

ZONE_DECK = "DECK"
ZONE_HAND = "HAND"
ZONE_PLAY = "PLAY"
ZONE_GRAVEYARD = "GRAVEYARD"
ZONE_SECRET = "SECRET"

OUT_OF_DECK_ZONES = {ZONE_HAND, ZONE_PLAY, ZONE_GRAVEYARD, ZONE_SECRET, "SETASIDE", "REMOVEDFROMGAME"}

NON_DECK_CARD_TYPES = {"HERO", "HERO_POWER", "PLAYER", "GAME", "ENCHANTMENT"}

# Zones that prove the opponent actually committed a card. SETASIDE is
# deliberately excluded: it holds Discover options, so a card sitting there was
# merely *offered* to them, not played -- and two of every three never will be.
COMMITTED_ZONES = {ZONE_PLAY, ZONE_GRAVEYARD, ZONE_SECRET}

# Some minions grant Taunt to the *other* player's whole board via an aura.
# Hearthstone does not set the TAUNT tag on the affected minions, so reading
# the tag alone reports them as attackable and a "face is open" read is wrong.
# This cost a lethal: Scaled Lancer was in play, every enemy minion had Taunt,
# and only the one printed Taunt showed up in the state.
ENEMY_TAUNT_AURA_TEXT = "all enemy minions have taunt"


@dataclass
class Entity:
    entity_id: int
    card_id: str = ""
    tags: dict[str, str] = field(default_factory=dict)
    from_deck: bool = False
    """True if this entity was first seen sitting in a deck (rather than
    created mid-game by another card). Lets us track deck depletion exactly."""
    original: bool = False
    """In a deck when the game began, so it belongs to the decklist. Copies
    shuffled in later are from_deck but not original."""

    @property
    def added(self) -> int:
        """The entity that made this card during the match, or 0 for a card of the deck list."""
        return 0 if self.original else self.int_tag("DISPLAYED_CREATOR") or self.int_tag("CREATOR")
    base_card_id: str = ""
    """What it was before the game transformed it."""
    hand_turn: int = 0
    """Turn it entered its owner's hand."""
    opening: bool = False
    """Dealt in the opening hand and not swapped away: a kept card."""
    hand_from: str = ""
    """Zone it came from when it entered the hand; empty if it was created there."""
    hand_step: str = ""
    """Step of the game at that moment: tells the turn's draw from the rest."""

    def tag(self, name: str, default: str = "") -> str:
        return self.tags.get(name, default)

    def int_tag(self, name: str, default: int = 0) -> int:
        raw = self.tags.get(name)
        if raw is None:
            return default
        try:
            return int(raw)
        except ValueError:
            return default

    @property
    def zone(self) -> str:
        return self.tag("ZONE")

    @property
    def controller(self) -> int | None:
        raw = self.tags.get("CONTROLLER")
        return int(raw) if raw and raw.isdigit() else None

    @property
    def card_type(self) -> str:
        return self.tag("CARDTYPE")


@dataclass
class PlayerInfo:
    player_id: int
    entity_id: int | None = None
    name: str = ""
    hero_entity_id: int | None = None


@dataclass
class BoardMinion:
    card: Card | None
    card_id: str
    attack: int
    health: int
    max_health: int
    position: int
    taunt: bool
    divine_shield: bool
    stealth: bool
    frozen: bool
    can_attack: bool
    rush: bool = False
    charge: bool = False
    summoned_this_turn: bool = False
    taunt_from_aura: bool = False
    """Taunt granted by an enemy minion's aura rather than printed on this card.
    Worth distinguishing: killing the aura source removes it from every minion
    at once, which can open the whole board in a single trade."""
    dormant: bool = False
    """Asleep: on the board but not really in play. A dormant minion cannot
    attack, cannot be attacked or targeted, and its Taunt does not wall
    anything. The log states this outright via the DORMANT and UNTOUCHABLE
    tags -- it was previously only visible as prose in the card text, which
    meant the whole Dreadseed package read as a live board."""
    entity_id: int = 0
    immune: bool = False
    poisonous: bool = False
    lifesteal: bool = False
    reborn: bool = False
    elusive: bool = False
    deathrattle: bool = False
    spell_power: int = 0
    attacks_left: int = 1
    """How many more times it may swing this turn (Windfury and friends)."""
    no_face: bool = False
    """Barred from the enemy hero this turn, whatever the reason."""

    @property
    def attackable(self) -> bool:
        """Can the opponent's attackers actually pick this as a target?"""
        return not (self.dormant or self.stealth or self.immune)

    @property
    def walls(self) -> bool:
        """Does its Taunt really stop attacks? Not while asleep, stealthed or
        immune."""
        return self.taunt and self.attackable

    @property
    def can_attack_face(self) -> bool:
        """Rush is not Charge: a Rush minion can hit minions the turn it lands,
        but not the enemy hero. Getting this wrong turns a planned lethal into
        an illegal click, so it is tracked separately from can_attack."""
        if self.dormant or self.no_face or not self.can_attack:
            return False
        if self.summoned_this_turn and self.rush and not self.charge:
            return False
        return True

    def describe(self, with_text: bool = False) -> str:
        """One line for the prompt.

        `with_text` appends the card's rules text. Board minions were name and
        stats only for a long time, which hid Deathrattles that decide whether
        a trade is good -- killing a Lightshower Elemental heals its owner 8,
        and an IMPFERNAL! dying damages everything. Both changed the right play.
        """
        name = self.card.name if self.card else (self.card_id or "Unknown minion")
        notes = [
            k
            for k, on in (
                ("DORMANT - cannot attack, be attacked or be targeted", self.dormant),
                ("Taunt (from enemy aura)" if self.taunt_from_aura else "Taunt", self.taunt),
                ("Divine Shield", self.divine_shield),
                ("Stealth", self.stealth),
                ("Frozen", self.frozen),
                ("Immune", self.immune),
                ("Poisonous", self.poisonous),
                ("Lifesteal", self.lifesteal),
                ("Reborn", self.reborn),
                ("Elusive", self.elusive),
                (f"{self.attacks_left} attacks left", self.can_attack and self.attacks_left > 1),
            )
            if on
        ]
        if not self.can_attack:
            notes.append("can't attack")
        elif not self.can_attack_face:
            notes.append("RUSH - minions only, CANNOT hit face this turn")
        suffix = f" [{', '.join(notes)}]" if notes else ""

        line = f"{name} {self.attack}/{self.health}{suffix}"
        if with_text and self.card is not None and self.card.text:
            line += f" — {clean_card_text(self.card.text)}"
        return line


@dataclass
class HandCard:
    """A card in hand as it is right now: real cost and stats, not printed ones."""

    entity_id: int
    card: Card | None
    cost: int
    attack: int
    health: int
    position: int
    playable: bool | None = None
    """The game's own verdict. None when it has not told us yet."""
    targets: tuple[int, ...] = ()
    needs_target: bool = False
    rush: bool = False
    charge: bool = False
    reason: str = ""

    @property
    def name(self) -> str:
        return self.card.name if self.card else "Unknown card"

    def describe(self) -> str:
        if self.card is None:
            return "(hidden card)"
        printed = self.card.cost
        line = f"({self.cost}) {self.card.name}"
        if printed is not None and printed != self.cost:
            line += f" [normally {printed}]"
        if self.card.card_type in ("MINION", "WEAPON"):
            line += f" - {self.attack}/{self.health}"
        if self.card.card_type not in ("MINION", "SPELL"):
            line += f" - {self.card.card_type.title()}"
        if self.card.text:
            line += f" - {clean_card_text(self.card.text)}"
        return line


@dataclass
class HandSlot:
    """One card in the opponent's hand, as far as anyone can know it."""

    card: Card | None
    held: int
    kept: bool
    created_by: str
    coin: bool = False


@dataclass
class Weapon:
    card: Card | None
    attack: int
    durability: int

    @property
    def name(self) -> str:
        return self.card.name if self.card else "Weapon"

    def describe(self) -> str:
        text = clean_card_text(self.card.text) if self.card else ""
        return f"{self.name} {self.attack}/{self.durability}" + (f" — {text}" if text else "")


REFUSALS = {
    "REQ_ENOUGH_MANA": "not enough mana",
    "REQ_NOT_MINION_JUST_PLAYED": "just played",
    "REQ_NOT_EXHAUSTED_HERO_POWER": "already used",
    "REQ_NOT_EXHAUSTED_ACTIVATE": "already used",
    "REQ_MINION_CAP": "board is full",
    "REQ_ATTACK_GREATER_THAN_0": "no attack",
}

# Tags that move after the list of legal moves is printed without changing it.
_COSMETIC_TAGS = {"TIMEOUT", "TURN_START", "LAST_AFFECTED_BY", "MULLIGAN_STATE"}


class GameState:
    """Accumulates Power.log events into a queryable snapshot of the game."""

    def __init__(self, card_db: CardDB):
        self.cards = card_db
        self.version = 0
        """Goes up with every event, so callers can tell cheaply whether
        anything happened since they last looked."""
        self.reset()

    # -- lifecycle ---------------------------------------------------------

    def reset(self) -> None:
        self.entities: dict[int, Entity] = {}
        self.players: dict[int, PlayerInfo] = {}
        self.game_entity_id: int | None = None
        self.local_player_id: int | None = None
        self.turn: int = 0
        self.step: str = ""
        self.game_over: bool = False
        self.result: str = ""
        self.in_game: bool = False
        self._name_to_player: dict[str, int] = {}
        self._options: dict[int, Option] | None = None
        self._choice: Event | None = None
        self.choice_shown = False
        """The cards to choose from are on screen, not just announced."""
        self._swapping = False
        self.plays: list[tuple[int, int, int]] = []
        """(turn, player, entity) of every card either side has played."""
        self.deathrattles = Counter()
        """Minions with a Deathrattle each player has had on the board."""
        self.moves_made = 0
        """Moves we have sent this turn."""
        self.last_turn_start: tuple | None = None
        """strength() when our previous turn began."""
        self._this_turn_start = (0, None)
        self.game_type = ""
        self.format_type = ""

    @property
    def game_kind(self) -> str:
        """standard | wild | arena | other: which decks to expect."""
        if "ARENA" in self.game_type:
            return "arena"
        if self.game_type in ("GT_RANKED", "GT_CASUAL", "GT_VS_FRIEND", ""):
            return {"FT_STANDARD": "standard", "FT_WILD": "wild"}.get(self.format_type, "other")
        return "other"

    def _on_game_info(self, event: Event) -> None:
        if event.tag == "GameType":
            self.game_type = event.value
        elif event.tag == "FormatType":
            self.format_type = event.value

    def _entered_hand(self, entity: Entity, before: str = "") -> None:
        entity.hand_turn = self.turn
        entity.hand_from, entity.hand_step = before, self.step
        # Replacements arrive once the choices are in; the first deal is before.
        entity.opening = self.turn <= 1 and self.step in ("", "BEGIN_MULLIGAN") and not self._swapping

    @property
    def options(self) -> dict[int, Option] | None:
        """Every move the game would accept right now, straight from the log.

        None when it is not our move, or when something has happened since the
        list was printed -- an outdated list is worse than none.
        """
        return self._options

    @property
    def choice(self) -> Event | None:
        """The Discover waiting for our pick: entity offers the cards in choices."""
        return self._choice

    @property
    def opponent_player_id(self) -> int | None:
        if self.local_player_id is None:
            return None
        return 2 if self.local_player_id == 1 else 1

    # -- event application -------------------------------------------------

    def apply(self, event: Event) -> None:
        handler = getattr(self, f"_on_{event.kind}", None)
        if handler is not None:
            self.version += 1
            if event.tag not in _COSMETIC_TAGS:
                self._options = None
            handler(event)

    def _on_options(self, event: Event) -> None:
        self._options = event.options if self.is_local_turn() else None
        if self._options is not None and self._this_turn_start[0] != self.turn:
            self.last_turn_start = self._this_turn_start[1]
            self._this_turn_start = (self.turn, self.strength())
            self.moves_made = 0

    def _on_choice(self, event: Event) -> None:
        offered = [self.entities.get(ref.entity_id) for ref in event.choices]
        ours = offered and all(e is not None and e.controller == self.local_player_id for e in offered)
        self._choice = event if ours and self.is_local_turn() else None
        self.choice_shown = False

    def _on_sent(self, event: Event) -> None:
        """Our move is on its way: apply() has already dropped the old list."""
        self.moves_made += 1

    def _on_choice_shown(self, event: Event) -> None:
        self.choice_shown = self._choice is not None and self._choice.entity_id == event.entity_id

    def _on_chosen(self, event: Event) -> None:
        if self._choice is not None and self._choice.entity_id == event.entity_id:
            self._choice = None

    def _entity(self, entity_id: int) -> Entity:
        entity = self.entities.get(entity_id)
        if entity is None:
            entity = Entity(entity_id=entity_id)
            self.entities[entity_id] = entity
        return entity

    def _on_create_game(self, event: Event) -> None:
        self.reset()
        self.in_game = True

    def _on_game_entity(self, event: Event) -> None:
        if event.entity_id is None:
            return
        self.game_entity_id = event.entity_id
        entity = self._entity(event.entity_id)
        entity.tags.update(event.tags)
        self._refresh_game_tags()

    def _on_player_entity(self, event: Event) -> None:
        if event.entity_id is None or event.player_id is None:
            return
        entity = self._entity(event.entity_id)
        entity.tags.update(event.tags)
        player = self.players.setdefault(event.player_id, PlayerInfo(player_id=event.player_id))
        player.entity_id = event.entity_id

    def _on_player_name(self, event: Event) -> None:
        if event.player_id is None:
            return
        player = self.players.setdefault(event.player_id, PlayerInfo(player_id=event.player_id))
        player.name = event.name
        self._name_to_player[event.name] = event.player_id
        if event.name == "UNKNOWN HUMAN PLAYER" and event.player_id in (1, 2):
            self.local_player_id = 3 - event.player_id  # the game knows its own player's name

    def _on_full_entity(self, event: Event) -> None:
        if event.entity_id is None:
            return
        entity = self._entity(event.entity_id)
        if event.card_id:
            entity.card_id = event.card_id
        entity.tags.update(event.tags)
        if entity.zone == ZONE_DECK:
            entity.from_deck = True
            # CREATE_GAME lays out both decks before the first step begins.
            entity.original = not self.step and self.turn <= 1
        elif entity.zone == ZONE_HAND:
            self._entered_hand(entity)
        self._arrived(entity, "")
        self._maybe_identify_local_player(entity)

    def _played(self, entity: Entity) -> None:
        """The game marks a card as just played the moment it leaves the hand."""
        if entity.controller in (1, 2):
            self.plays.append((self.turn, entity.controller, entity.entity_id))

    def _arrived(self, entity: Entity, before: str) -> None:
        if entity.zone != ZONE_PLAY or before == ZONE_PLAY or entity.controller is None:
            return
        card = self.card_for(entity)
        if card and card.card_type == "MINION" and "DEATHRATTLE" in card.mechanics:
            self.deathrattles[entity.controller] += 1

    def _on_show_entity(self, event: Event) -> None:
        if event.entity_id is None:
            return
        entity = self._entity(event.entity_id)
        if event.card_id:
            entity.card_id = event.card_id
        # SHOW_ENTITY reveals a card that was previously hidden; if we already
        # knew it was in a deck, keep that origin.
        if entity.zone == ZONE_DECK or event.tags.get("ZONE") == ZONE_DECK:
            entity.from_deck = True
        before = entity.zone
        entity.tags.update(event.tags)
        if entity.zone == ZONE_HAND and before != ZONE_HAND:
            self._entered_hand(entity, before)
        self._arrived(entity, before)
        if event.tags.get("JUST_PLAYED") == "1":
            self._played(entity)

    def _on_change_entity(self, event: Event) -> None:
        if event.entity_id is not None:
            entity = self._entity(event.entity_id)
            entity.base_card_id = entity.base_card_id or entity.card_id
        self._on_show_entity(event)

    def _on_tag_change(self, event: Event) -> None:
        entity_id = event.entity_id
        if entity_id is None and event.entity is not None:
            entity_id = self._resolve_named_entity(event.entity.name)
        if entity_id is None:
            return

        entity = self._entity(entity_id)
        if event.entity is not None and event.entity.card_id and not entity.card_id:
            entity.card_id = event.entity.card_id
        before = entity.zone
        entity.tags[event.tag] = event.value

        if event.tag == "ZONE":
            if event.value == ZONE_DECK:
                entity.from_deck = True
                if before == ZONE_HAND and self.turn <= 1:
                    self._swapping = True  # mulligan: this one was sent back
                    entity.opening = False
            elif event.value == ZONE_HAND and before != ZONE_HAND:
                self._entered_hand(entity, before)
            self._arrived(entity, before)
        elif event.tag == "JUST_PLAYED" and event.value == "1":
            self._played(entity)

        if entity_id == self.game_entity_id:
            self._refresh_game_tags()
        elif event.tag == "HERO_ENTITY":
            for player in self.players.values():
                if player.entity_id == entity_id and event.value.isdigit():
                    player.hero_entity_id = int(event.value)
        elif event.tag == "PLAYSTATE" and event.value in ("WON", "LOST", "TIED"):
            self._record_result(entity_id, event.value)

        self._maybe_identify_local_player(entity)

    def _resolve_named_entity(self, name: str) -> int | None:
        if name == "GameEntity":
            return self.game_entity_id
        player_id = self._name_to_player.get(name)
        if player_id is not None:
            player = self.players.get(player_id)
            if player is not None:
                return player.entity_id
        # Unseen player name: bind it to whichever player entity has no name yet.
        if name and not name.isdigit():
            for player in self.players.values():
                if not player.name and player.entity_id is not None:
                    player.name = name
                    self._name_to_player[name] = player.player_id
                    return player.entity_id
        return None

    def _refresh_game_tags(self) -> None:
        if self.game_entity_id is None:
            return
        game = self._entity(self.game_entity_id)
        self.turn = game.int_tag("TURN", self.turn)
        self.step = game.tag("STEP", self.step)

    def _record_result(self, entity_id: int, value: str) -> None:
        for player in self.players.values():
            if player.entity_id == entity_id and player.player_id == self.local_player_id:
                self.game_over = True
                self.result = value

    def _maybe_identify_local_player(self, entity: Entity) -> None:
        """The local player is whoever has face-up cards in hand.

        Opponent hand entities are created with an empty CardID; ours arrive
        fully identified, so the first revealed hand card settles it.
        """
        if self.local_player_id is not None:
            return
        if entity.zone == ZONE_HAND and entity.card_id and entity.controller in (1, 2):
            # Start of Game cards are shown to both players, so one face-up card among
            # hidden ones is the opponent's.
            if all(e.card_id for e in self._entities_in(ZONE_HAND, entity.controller)):
                self.local_player_id = entity.controller

    # -- queries -----------------------------------------------------------

    def _entities_in(self, zone: str, player_id: int | None) -> list[Entity]:
        if player_id is None:
            return []
        return [
            e
            for e in self.entities.values()
            if e.zone == zone and e.controller == player_id
        ]

    def card_for(self, entity: Entity) -> Card | None:
        return self.cards.by_card_id(entity.card_id) if entity.card_id else None

    def hand(self, player_id: int | None) -> list[Card | None]:
        entities = sorted(
            self._entities_in(ZONE_HAND, player_id),
            key=lambda e: e.int_tag("ZONE_POSITION", 99),
        )
        return [self.card_for(e) for e in entities]

    def hand_size(self, player_id: int | None) -> int:
        return len(self._entities_in(ZONE_HAND, player_id))

    def _grants_enemy_taunt(self, player_id: int | None) -> bool:
        """Does this player have a minion giving the OTHER side's board Taunt?"""
        if player_id is None:
            return False
        for entity in self._entities_in(ZONE_PLAY, player_id):
            card = self.card_for(entity)
            if card and card.text and ENEMY_TAUNT_AURA_TEXT in card.text.lower():
                return True
        return False

    def board(self, player_id: int | None) -> list[BoardMinion]:
        minions = [
            e
            for e in self._entities_in(ZONE_PLAY, player_id)
            if e.card_type == "MINION"
        ]
        minions.sort(key=lambda e: e.int_tag("ZONE_POSITION", 99))

        # An aura on the opposing board can give every one of these minions
        # Taunt without setting their TAUNT tag.
        other = self.opponent_player_id if player_id == self.local_player_id else self.local_player_id
        aura_taunt = self._grants_enemy_taunt(other)

        mine = player_id == self.local_player_id
        return [self._minion(e, aura_taunt, mine) for e in minions]

    def _attacks_left(self, entity: Entity) -> int:
        allowed = 1 + entity.int_tag("EXTRA_ATTACKS_THIS_TURN")
        if entity.int_tag("MEGA_WINDFURY") or entity.int_tag("WINDFURY") >= 3:
            allowed += 3
        elif entity.int_tag("WINDFURY"):
            allowed += 1
        return max(0, allowed - entity.int_tag("NUM_ATTACKS_THIS_TURN"))

    def _minion(self, entity: Entity, aura_taunt: bool, mine: bool) -> BoardMinion:
        max_health = entity.int_tag("HEALTH")
        card = self.card_for(entity)
        mechanics = card.mechanics if card else frozenset()
        dormant = entity.int_tag("DORMANT") == 1 or entity.int_tag("UNTOUCHABLE") == 1
        # EXHAUSTED stays set on a minion that just landed with Rush; the game
        # lifts it through ATTACKABLE_BY_RUSH, for minions only.
        rushing = entity.int_tag("ATTACKABLE_BY_RUSH") == 1
        charge = entity.int_tag("CHARGE") == 1
        attacks_left = self._attacks_left(entity)
        can_attack = (
            attacks_left > 0
            and (entity.int_tag("EXHAUSTED") == 0 or rushing or charge)
            and not dormant
            and entity.int_tag("FROZEN") == 0
            and entity.int_tag("CANT_ATTACK") == 0
        )

        # The game's own list settles it whenever we have it.
        option = self._options.get(entity.entity_id) if (mine and self._options) else None
        if option is not None:
            can_attack = option.ok and bool(option.targets)

        return BoardMinion(
            card=card,
            card_id=entity.card_id,
            attack=entity.int_tag("ATK"),
            health=max_health - entity.int_tag("DAMAGE"),
            max_health=max_health,
            position=entity.int_tag("ZONE_POSITION"),
            taunt=entity.int_tag("TAUNT") == 1 or aura_taunt,
            taunt_from_aura=aura_taunt and entity.int_tag("TAUNT") != 1,
            divine_shield=entity.int_tag("DIVINE_SHIELD") == 1,
            stealth=entity.int_tag("STEALTH") == 1,
            frozen=entity.int_tag("FROZEN") == 1,
            can_attack=can_attack,
            rush=rushing or entity.int_tag("RUSH") == 1,
            charge=charge,
            # The turn counter tag is only written once it moves, so a minion
            # that has been here for turns can lack it. JUST_PLAYED is exact.
            summoned_this_turn=rushing or entity.int_tag("JUST_PLAYED") == 1,
            dormant=dormant,
            entity_id=entity.entity_id,
            immune=entity.int_tag("IMMUNE") == 1,
            poisonous=entity.int_tag("POISONOUS") == 1 or entity.int_tag("VENOMOUS") == 1,
            lifesteal=entity.int_tag("LIFESTEAL") == 1,
            reborn=entity.int_tag("REBORN") == 1,
            elusive=entity.int_tag("ELUSIVE") == 1
            or entity.int_tag("CANT_BE_TARGETED_BY_SPELLS") == 1,
            deathrattle=entity.int_tag("DEATHRATTLE") == 1 or "DEATHRATTLE" in mechanics,
            spell_power=entity.int_tag("SPELLPOWER"),
            attacks_left=max(1, attacks_left),
            no_face=(rushing and not charge)
            or entity.int_tag("CANNOT_ATTACK_HEROES") == 1
            or entity.int_tag("CANT_ATTACK_HEROES") == 1,
        )

    def hand_cards(self, player_id: int | None) -> list[HandCard]:
        """The hand with live costs, stats and what the game lets you play."""
        cards = []
        entities = sorted(
            self._entities_in(ZONE_HAND, player_id),
            key=lambda e: e.int_tag("ZONE_POSITION", 99),
        )
        options = self._options if player_id == self.local_player_id else None
        for entity in entities:
            card = self.card_for(entity)
            option = options.get(entity.entity_id) if options else None
            cards.append(
                HandCard(
                    entity_id=entity.entity_id,
                    card=card,
                    cost=max(0, entity.int_tag("COST", (card.cost or 0) if card else 0)),
                    attack=entity.int_tag("ATK", (card.attack or 0) if card else 0),
                    health=entity.int_tag("HEALTH", (card.health or 0) if card else 0),
                    position=entity.int_tag("ZONE_POSITION", 99),
                    playable=None if options is None else bool(option and option.ok),
                    targets=tuple(option.targets) if option else (),
                    needs_target=bool(option and option.has_target_list),
                    rush=entity.int_tag("RUSH") == 1,
                    charge=entity.int_tag("CHARGE") == 1,
                    reason="" if option is None or option.ok
                    else REFUSALS.get(option.error, "not playable now"),
                )
            )
        return cards

    def weapon(self, player_id: int | None) -> Weapon | None:
        for entity in self._entities_in(ZONE_PLAY, player_id):
            if entity.card_type == "WEAPON":
                durability = entity.int_tag("DURABILITY") or entity.int_tag("HEALTH")
                return Weapon(
                    self.card_for(entity),
                    entity.int_tag("ATK"),
                    durability - entity.int_tag("DAMAGE"),
                )
        return None

    def hero_attack(self, player_id: int | None) -> int:
        """Attack the hero can still use this turn, weapon and buffs included.

        The game keeps the total on the hero during its owner's turn, so the
        weapon must not be added on top.
        """
        hero = self.hero(player_id)
        if hero is None:
            return 0
        if self._options is not None and player_id == self.local_player_id:
            option = self._options.get(hero.entity_id)
            if option is not None:
                return hero.int_tag("ATK") if option.ok and option.targets else 0
        if hero.int_tag("FROZEN") or hero.int_tag("EXHAUSTED") or not self._attacks_left(hero):
            return 0
        return hero.int_tag("ATK")

    def hero_swings(self, player_id: int | None) -> int:
        """Attacks the hero has left, Windfury and weapon charges included."""
        hero = self.hero(player_id)
        if hero is None or not self.hero_attack(player_id):
            return 0
        weapon_entity = next(
            (e for e in self._entities_in(ZONE_PLAY, player_id) if e.card_type == "WEAPON"), None
        )
        windfury = hero.int_tag("WINDFURY") or (weapon_entity.int_tag("WINDFURY") if weapon_entity else 0)
        left = max(1, (2 if windfury else 1) - hero.int_tag("NUM_ATTACKS_THIS_TURN"))
        weapon = self.weapon(player_id)
        return min(left, max(1, weapon.durability)) if weapon else left

    def hero_immune(self, player_id: int | None) -> bool:
        hero = self.hero(player_id)
        return hero is not None and hero.int_tag("IMMUNE") == 1

    def strength(self) -> tuple[int, int, int, int]:
        """Our life, theirs, our attack on the board, theirs."""
        sides = (self.local_player_id, self.opponent_player_id)
        return (*(sum(self.hero_health(p)) for p in sides),
                *(sum(max(0, m.attack) for m in self.board(p)) for p in sides))

    def spell_power(self, player_id: int | None) -> int:
        return sum(m.spell_power for m in self.board(player_id))

    def vitals(self) -> dict:
        """The handful of numbers worth showing at a glance."""
        me, them = self.local_player_id, self.opponent_player_id
        my_hp, my_armor = self.hero_health(me)
        opp_hp, opp_armor = self.hero_health(them)
        mana, crystals = self.mana(me)
        weapon = self.weapon(me)
        their_weapon = self.weapon(them)
        return {
            "my_hp": my_hp, "my_armor": my_armor,
            "opp_hp": opp_hp, "opp_armor": opp_armor,
            "mana": mana, "crystals": crystals,
            "my_hand": self.hand_size(me), "opp_hand": self.hand_size(them),
            "my_deck": self.deck_count(me), "opp_deck": self.deck_count(them),
            "my_attack": self.hero_attack(me) + sum(
                m.attack * m.attacks_left for m in self.board(me) if m.can_attack_face
            ),
            "opp_attack": (their_weapon.attack if their_weapon else 0) + sum(
                m.attack for m in self.board(them) if not m.dormant and not m.frozen
            ),
            "opp_secrets": len(self.secrets(them)),
            "turn": self.turn,
            "your_turn": self.is_local_turn(),
            "my_class": self.hero_class(me), "opp_class": self.hero_class(them),
            "in_mulligan": self.in_mulligan,
            "weapon": f"{weapon.name} {weapon.attack}/{weapon.durability}" if weapon else "",
        }

    def secrets(self, player_id: int | None) -> list[Card | None]:
        """Secrets only. Quests and auras share the zone, but everyone can read those."""
        cards = [(e, self.card_for(e)) for e in self._entities_in(ZONE_SECRET, player_id)]
        return [card for e, card in cards if card is None or e.int_tag("SECRET") or "SECRET" in card.mechanics]

    def quests(self, player_id: int | None) -> list[Entity]:
        """Quests, and the auras and objectives that count turns the same way."""
        return [e for e in self._entities_in(ZONE_SECRET, player_id) if e.card_id and e.int_tag("QUEST_PROGRESS_TOTAL")]

    def hero_power(self, player_id: int | None) -> tuple[Card | None, int, bool]:
        """(card, cost, already used this turn) for a player's hero power.

        Easy to forget and always available, which makes it the most commonly
        missed point of damage or value in a turn -- especially on a turn where
        nothing in hand is castable.
        """
        if player_id is None:
            return (None, 0, False)
        for entity in self._entities_in(ZONE_PLAY, player_id):
            if entity.card_type != "HERO_POWER":
                continue
            card = self.card_for(entity)
            cost = entity.int_tag("COST", card.cost if card and card.cost is not None else 2)
            used = entity.int_tag("EXHAUSTED") == 1
            return (card, cost, used)
        return (None, 0, False)

    def hero(self, player_id: int | None) -> Entity | None:
        player = self.players.get(player_id) if player_id is not None else None
        if player is None or player.entity_id is None:
            return None
        # HERO_ENTITY usually arrives as a tag line inside the Player block
        # rather than as a later TAG_CHANGE, so read it off the player entity
        # directly and treat the cached id as a fallback.
        entity = self.entities.get(player.entity_id)
        if entity is not None:
            hero_id = entity.int_tag("HERO_ENTITY")
            if hero_id:
                return self.entities.get(hero_id)
        if player.hero_entity_id is not None:
            return self.entities.get(player.hero_entity_id)
        return None

    def hero_health(self, player_id: int | None) -> tuple[int, int]:
        """Returns (health remaining, armor)."""
        hero = self.hero(player_id)
        if hero is None:
            return (0, 0)
        return (hero.int_tag("HEALTH") - hero.int_tag("DAMAGE"), hero.int_tag("ARMOR"))

    def hero_class(self, player_id: int | None) -> str:
        hero = self.hero(player_id)
        if hero is None:
            return ""
        card = self.card_for(hero)
        if card and card.card_class and card.card_class != "NEUTRAL":
            return pretty_class(card.card_class)
        return ""

    def mana(self, player_id: int | None) -> tuple[int, int]:
        """Returns (available mana, total crystals)."""
        player = self.players.get(player_id) if player_id is not None else None
        if player is None or player.entity_id is None:
            return (0, 0)
        entity = self.entities.get(player.entity_id)
        if entity is None:
            return (0, 0)
        total = entity.int_tag("RESOURCES")
        temp = entity.int_tag("TEMP_RESOURCES")
        used = entity.int_tag("RESOURCES_USED")
        return (max(0, total + temp - used), total)

    def fatigue(self, player_id: int | None) -> int:
        player = self.players.get(player_id) if player_id is not None else None
        if player is None or player.entity_id is None:
            return 0
        entity = self.entities.get(player.entity_id)
        return entity.int_tag("FATIGUE") if entity else 0

    def deck_count(self, player_id: int | None) -> int:
        return len(self._entities_in(ZONE_DECK, player_id))

    @property
    def in_mulligan(self) -> bool:
        """True while the mulligan is still open.

        The mulligan is a real decision point but it is not a "turn", so
        anything keyed only on turn changes misses it entirely.
        """
        return self.in_game and self.step in ("BEGIN_MULLIGAN", "MULLIGAN")

    @property
    def mulligan_open(self) -> bool:
        """The mulligan is on and we have not confirmed our choice yet."""
        player = self.players.get(self.local_player_id)
        owner = self.entities.get(player.entity_id) if player else None
        return self.in_mulligan and not (owner and owner.tag("MULLIGAN_STATE") in ("DEALING", "WAITING", "DONE"))

    def mulligan_hand(self) -> list[Card | None]:
        """The cards you are being offered, in left-to-right order.

        The Coin is in hand during the mulligan but is not one of the cards you
        choose between, so it must be excluded or every mark is shifted by one.
        There is a separate Coin printing per expansion (AT_COIN, BAR_COIN1,
        CATA_COIN2, ...), so match on the name rather than any single id.
        """
        return [
            card
            for card in self.hand(self.local_player_id)
            if card is None or card.name != "The Coin"
        ]

    def is_local_turn(self) -> bool:
        player = self.players.get(self.local_player_id) if self.local_player_id else None
        if player is None or player.entity_id is None:
            return False
        entity = self.entities.get(player.entity_id)
        return entity is not None and entity.int_tag("CURRENT_PLAYER") == 1

    def drawn_from_deck(self, player_id: int | None) -> list[str]:
        """card_ids of our own deck cards that have left the deck zone."""
        if player_id is None:
            return []
        return [
            e.card_id
            for e in self.entities.values()
            if e.from_deck
            and not e.added
            and e.controller == player_id
            and e.card_id
            and e.zone in OUT_OF_DECK_ZONES
        ]

    def shuffled_in(self, player_id: int | None) -> Counter[str]:
        """Cards now in a deck that were not in its list, by the card that put them there."""
        makers = Counter()
        for entity in self._entities_in(ZONE_DECK, player_id):
            if entity.added:
                maker = self.entities.get(entity.added)
                makers[maker.card_id if maker else ""] += 1
        return makers

    def _opponent_cards_in(self, zones: set[str]) -> list[Card]:
        opponent = self.opponent_player_id
        if opponent is None:
            return []
        seen: list[Card] = []
        for entity in sorted(self.entities.values(), key=lambda e: e.entity_id):
            if entity.controller != opponent or not entity.card_id:
                continue
            if entity.zone not in zones:
                continue
            card = self.card_for(entity)
            # Heroes and hero powers are visible from turn one and say nothing
            # about the decklist, so they'd only dilute archetype detection.
            if card and card.collectible and card.card_type not in NON_DECK_CARD_TYPES:
                seen.append(card)
        return seen

    def opponent_revealed_cards(self) -> list[Card]:
        """Opponent cards we have watched them actually commit, in play order.

        Discover options are excluded -- see COMMITTED_ZONES. This feeds
        archetype matching, so a card they were merely offered would skew it.
        """
        return self._opponent_cards_in(COMMITTED_ZONES)

    def _creator_of(self, entity: Entity) -> str:
        for tag in ("DISPLAYED_CREATOR", "CREATOR"):
            source = self.entities.get(entity.int_tag(tag))
            card = self.card_for(source) if source else None
            if card is not None:
                return card.name
        return ""

    def opponent_hand(self) -> list[HandSlot]:
        """Their hand left to right: how long each card has sat there, whether
        it survived the mulligan, and what made it."""
        slots = []
        for entity in sorted(
            self._entities_in(ZONE_HAND, self.opponent_player_id),
            key=lambda e: e.int_tag("ZONE_POSITION", 99),
        ):
            card = self.card_for(entity)
            created = "" if entity.original else self._creator_of(entity)
            # The Coin is the only card made during the opening deal.
            coin = (card is not None and card.name == "The Coin") or (
                not entity.original and entity.opening and not created
            )
            slots.append(
                HandSlot(
                    card=card,
                    held=max(0, (self.turn + 1) // 2 - (entity.hand_turn + 1) // 2),
                    kept=entity.original and entity.opening,
                    created_by=created,
                    coin=coin,
                )
            )
        return slots

    def opponent_deck_cards(self) -> list[Card]:
        """Cards we have seen that were in their decklist from the start.

        Leaves out anything Discovered, copied or created: those say nothing
        about the list they queued with.
        """
        seen = []
        for entity in self.entities.values():
            if not entity.original or entity.controller != self.opponent_player_id:
                continue
            card = self.cards.by_card_id(entity.base_card_id or entity.card_id)
            if card is not None and card.card_type not in NON_DECK_CARD_TYPES:
                seen.append(card)
        return seen

    def opponent_known_hand(self) -> list[Card]:
        """Opponent cards sitting in their hand whose identity we happen to know
        (a taken Discover, a revealed draw, a card we made them keep)."""
        return self._opponent_cards_in({ZONE_HAND})
