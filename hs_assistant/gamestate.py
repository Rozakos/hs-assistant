"""Track a Hearthstone game from Power.log events.

Everything here is derived from the log -- there is no screen reading, so
zones, mana, health and card identities are exact rather than inferred.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .cards import CardDB, Card, clean_card_text, pretty_class
from .powerlog import Event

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

    @property
    def attackable(self) -> bool:
        """Can the opponent's attackers actually pick this as a target?"""
        return not self.dormant

    @property
    def can_attack_face(self) -> bool:
        """Rush is not Charge: a Rush minion can hit minions the turn it lands,
        but not the enemy hero. Getting this wrong turns a planned lethal into
        an illegal click, so it is tracked separately from can_attack."""
        if self.dormant or not self.can_attack:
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


class GameState:
    """Accumulates Power.log events into a queryable snapshot of the game."""

    def __init__(self, card_db: CardDB):
        self.cards = card_db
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

    @property
    def opponent_player_id(self) -> int | None:
        if self.local_player_id is None:
            return None
        return 2 if self.local_player_id == 1 else 1

    # -- event application -------------------------------------------------

    def apply(self, event: Event) -> None:
        handler = getattr(self, f"_on_{event.kind}", None)
        if handler is not None:
            handler(event)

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

    def _on_full_entity(self, event: Event) -> None:
        if event.entity_id is None:
            return
        entity = self._entity(event.entity_id)
        if event.card_id:
            entity.card_id = event.card_id
        entity.tags.update(event.tags)
        if entity.zone == ZONE_DECK:
            entity.from_deck = True
        self._maybe_identify_local_player(entity)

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
        entity.tags.update(event.tags)

    _on_change_entity = _on_show_entity

    def _on_tag_change(self, event: Event) -> None:
        entity_id = event.entity_id
        if entity_id is None and event.entity is not None:
            entity_id = self._resolve_named_entity(event.entity.name)
        if entity_id is None:
            return

        entity = self._entity(entity_id)
        if event.entity is not None and event.entity.card_id and not entity.card_id:
            entity.card_id = event.entity.card_id
        entity.tags[event.tag] = event.value

        if event.tag == "ZONE" and event.value == ZONE_DECK:
            entity.from_deck = True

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

        result = []
        for entity in minions:
            max_health = entity.int_tag("HEALTH")
            damage = entity.int_tag("DAMAGE")
            card = self.card_for(entity)
            # Keywords live on the tag when granted mid-game, and in the card
            # text when printed on the card. Check both.
            text = (card.text or "") if card else ""
            result.append(
                BoardMinion(
                    card=card,
                    card_id=entity.card_id,
                    attack=entity.int_tag("ATK"),
                    health=max_health - damage,
                    max_health=max_health,
                    position=entity.int_tag("ZONE_POSITION"),
                    taunt=entity.int_tag("TAUNT") == 1 or aura_taunt,
                    taunt_from_aura=aura_taunt and entity.int_tag("TAUNT") != 1,
                    divine_shield=entity.int_tag("DIVINE_SHIELD") == 1,
                    stealth=entity.int_tag("STEALTH") == 1,
                    frozen=entity.int_tag("FROZEN") == 1,
                    can_attack=entity.int_tag("EXHAUSTED") == 0
                    and entity.int_tag("NUM_ATTACKS_THIS_TURN") < 1 + entity.int_tag("WINDFURY"),
                    rush=entity.int_tag("RUSH") == 1 or "Rush" in text,
                    charge=entity.int_tag("CHARGE") == 1 or "Charge" in text,
                    summoned_this_turn=entity.int_tag("NUM_TURNS_IN_PLAY") == 0,
                    dormant=entity.int_tag("DORMANT") == 1
                    or entity.int_tag("UNTOUCHABLE") == 1,
                )
            )
        return result

    def secrets(self, player_id: int | None) -> list[Card | None]:
        return [self.card_for(e) for e in self._entities_in(ZONE_SECRET, player_id)]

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
            and e.controller == player_id
            and e.card_id
            and e.zone in OUT_OF_DECK_ZONES
        ]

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

    def opponent_known_hand(self) -> list[Card]:
        """Opponent cards sitting in their hand whose identity we happen to know
        (a taken Discover, a revealed draw, a card we made them keep)."""
        return self._opponent_cards_in({ZONE_HAND})
