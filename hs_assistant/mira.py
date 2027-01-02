"""Project visible Power.log entities onto HearthMagician's layout-9 policy.

Only the direct policy runs here. Unobserved simulator features stay zero.
One decision contains plain values so inference never reads a changing GameState.
"""
import csv
import hashlib
import json
import logging
import math
import queue
import re
import subprocess
import sys
import threading
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from .mira_server import plain_attention
from .cards import clean_card_text
from .plan import Plan, Step

log = logging.getLogger(__name__)

CHECKSUM = "ca867a5a6c9a1360072ed18a6ecc2640512b0b5570cde7432cdb9fe0dcd30376"
CLASSES = "WARRIOR SHAMAN DEATHKNIGHT MAGE PRIEST PALADIN HUNTER ROGUE WARLOCK DEMONHUNTER DRUID".split()
# The simulator's own class numbers.
HAND = "__PUBLIC_OPP_HAND__"
COIN = "GAME_005"
ENCHANTED, CREATED_BY = 4, 7
RACES = dict(BEAST=1, DEMON=2, DRAGON=3, MECHANICAL=4, MURLOC=5, PIRATE=6, TOTEM=7, ELEMENTAL=8, NAGA=9,
             UNDEAD=10, QUILBOAR=11, ALL=12, DRAENEI=13)
HERALDED, IMBUED = "4327", "IMBUE"
COUNTERS = {HERALDED: 4327, "4534": 4534, "4806": 4806}  # public counters the network knows by number
"""Component role: the card that made this one."""
ALWAYS_KEPT = {"TLC_460", "TLC_817"}
"""Quests Mira was trained to keep without asking."""
# Retail basic powers use HERO_nn bp IDs. The simulator uses its legacy IDs.
BASIC_POWERS = dict(zip(
    (f"HERO_{i:02}bp" for i in range(1, 10)),
    "CS2_102 CS2_049 CS2_083b CS2_101 DS1h_292 CS2_017 CS2_056 CS2_034 CS1h_001".split(),
))
SPELL_SCHOOLS = ("ARCANE", "FIRE", "FROST", "NATURE", "HOLY", "SHADOW", "FEL")
# Hero and hero power skins (HERO_08c, HERO_09aqhp, CS1h_001_H1) play as the basic card.
SKIN_RE = re.compile(r"^(HERO_\d\d)[a-z]*?(?:(?:bp|hp)(\d?))?$")
LEGACY_SKIN_RE = re.compile(r"^((?:CS2|CS1h|DS1h)_\w+?)_H\d+$")


def model_id(card_id):
    """The ID the simulator and the network know a card by."""
    if "_COIN" in card_id or card_id.startswith("COIN_"):
        return COIN
    if match := LEGACY_SKIN_RE.match(card_id):
        return match[1]
    match = SKIN_RE.match(card_id)
    if not match:
        return card_id
    hero, upgraded = match[1], match[2]
    if upgraded is None:  # the hero itself
        return hero
    return BASIC_POWERS.get(hero + "bp", hero + "bp") if not upgraded else f"{hero}bp{upgraded}"


@dataclass
class Judgement:
    """What one look of the network says about a position."""

    index: int = -1
    win: float | None = None
    """Our chance to win from here, 0 to 1."""
    hand: list[list[tuple[str, float]]] = field(default_factory=list)
    """Per card in their hand, left to right: likely card ids with their chance."""
    keep: list[float] = field(default_factory=list)
    """Mulligan only: how much Mira wants to keep each offered card."""
    shares: list[float] = field(default_factory=list)
    """How much Mira prefers each move. They add up to 1."""


@dataclass
class Mulligan:
    """The opening hand, one keep-or-replace question per card."""

    sample: dict
    cards: list[tuple[int, str, str]]
    """Token number, model id and name, left to right as shown."""
    order: list[int]
    """Places in `cards` in the order Mira was trained to answer them."""
    enemy_class: str
    search = None
    blocked = prefer = ""

    @property
    def steps(self):
        return self.cards

    def advice(self, judgement):
        verdicts = [chance >= .5 for chance in judgement.keep]
        steps = [Step("keep" if keep else "toss", name, "", f"Mira: {max(chance, 1-chance):.0%} sure")
                 for keep, chance, (_, _, name) in zip(verdicts, judgement.keep, self.cards)]
        plan = Plan(steps=steps, for_turn=self.sample["State"]["Turn"], source="mira")
        plan._verdicts = verdicts
        return plan


@dataclass
class Decision:
    sample: dict
    steps: list[Step]
    # Entity IDs disambiguate copies even when their features are identical.
    entities: list[int]
    # Where each token is drawn: (zone, position, count), which on the board
    # counts locations, unlike the slot the network is told.
    points: list[tuple[int, int, int]]
    search: dict | None = None
    blocked: str = field(default="", compare=False)
    """Why the search cannot take this position, for the log."""
    prefer: int = field(default=-1, compare=False)
    """The network's own move, so the search can go on without an option it does not know."""
    names: list[str] = field(default_factory=list)
    """What to call each token in a plan."""
    gifts: list[str] = field(default_factory=list)
    """For a choice: the Dark Gift that comes with each card, or nothing."""

    def find(self, source, target=None, sub=-1):
        """The move the player made, as its number here. None if it is not one of ours."""
        def entity(pointer):
            return self.entities[pointer-1] if 1 <= pointer <= len(self.entities) else None

        for index, action in enumerate(self.sample["Actions"]):
            if action["ActionType"] == 5:
                if source == 0:
                    return index
            elif (entity(action["SourceTokenIdx"]) == source and entity(action["TargetTokenIdx"]) == target
                    and (sub < 0 or action["ChooseOne"] in (0, sub + 1))):
                return index
        return None

    def same(self, a, b):
        """Two moves that are the same for the player: twin cards, or only the copy differs."""
        x, y = self.sample["Actions"][a], self.sample["Actions"][b]
        if a == b:
            return True
        keys = ("ActionType", "SourceCardId", "TargetTokenIdx", "ChooseOne")
        return x["ActionType"] in (0, 4) and all(x[k] == y[k] for k in keys)

    def label(self, index):
        step = self.steps[index]
        return "End turn" if step.action == "end_turn" else step.label()

    def _between(self, position):
        """Where a new minion goes, in words and as (gap, minions on the board)."""
        row = [self.names[i] for i, token in enumerate(self.search["Tokens"]) if token["Zone"] == 4]
        if not row or not 0 <= position <= len(row):
            return "", None
        if position == 0:
            text = f"left of {row[0]}"
        elif position == len(row):
            text = f"right of {row[-1]}"
        else:
            text = f"between {row[position-1]} and {row[position]}"
        return text, (position, len(row))

    def line(self, found):
        """A plan from the search: the whole turn, what else was good, what they may answer."""
        plan = self.plan(found["index"])
        first = plan.steps[0]
        text, place = self._between(found.get("position", -1))
        source = self.sample["Actions"][found["index"]]["SourceTokenIdx"]
        minion = self.sample["Actions"][found["index"]]["ActionType"] == 0 and source > 0 and \
            self.sample["State"]["Tokens"][source-1]["Attrs"][13]
        if text and minion:
            first = Step(first.action, first.card, first.target, ", ".join(filter(None, (first.note, text))))
            plan.steps = [first]
            plan._move = (*plan._move[:2], place)

        for move in (found.get("line") or [])[1:]:
            step = self._later(move)
            if step is None:
                plan.more = True  # needs a card we do not hold yet
                break
            plan.steps.append(step)

        wins = {int(k): v for k, v in (found.get("moves") or {}).items()}
        best = wins.get(found["index"])
        if best is not None:
            others = sorted(((v - best, self.label(i)) for i, v in wins.items()
                             if not self.same(i, found["index"])), reverse=True)
            seen = set()
            plan.others = [(label, min(0., change)) for change, label in others if not (label in seen or seen.add(label))]
        plan.lethal = found.get("mode") == "lethal"
        plan.replies = [(model, share) for model, share in found.get("replies") or []]
        plan.reply_damage = found.get("damage") or 0
        return plan

    def _later(self, move):
        """A later move of the turn, or None when it uses something that is not there yet."""
        kind, source, target = move["type"], move["source"], move["target"]
        if kind == 5:
            return Step("end_turn")
        if not 1 <= source <= len(self.names) or not (target == -1 or 1 <= target <= len(self.names)):
            return None
        aim = "" if target == -1 else self.names[target-1]
        if target > 2:
            zone, place, count = self.points[target-1]
            if zone in (4, 5) and count > 1:
                aim = f"{'your' if zone == 4 else 'enemy'} {aim}"
        action = {0: "play", 1: "attack", 2: "attack", 3: "hero_power", 8: "play"}.get(kind)
        return Step(action, self.names[source-1], aim) if action else None

    def advice(self, judgement):
        plan = self.plan(judgement.index)
        if self.steps[judgement.index].action == "pick" and judgement.shares:
            plan.choices = [(step.card, gift, share) for step, gift, share in zip(self.steps, self.gifts, judgement.shares)]
        return plan

    def plan(self, index):
        plan = Plan(steps=[self.steps[index]],
                    for_turn=self.sample["State"]["Turn"], source="mira")
        action = self.sample["Actions"][index]

        def point(pointer):
            return self.points[pointer-1] if pointer >= 1 else None

        if action["ActionType"] == 4:
            plan._move = point(action["TargetTokenIdx"]), None
            return plan
        source = (0, 0, 1) if action["ActionType"] == 5 else point(action["SourceTokenIdx"])
        plan._move = source, point(action["TargetTokenIdx"])
        return plan


def _counts(ids):
    return [dict(Id=key, Count=count) for key, count in Counter(ids).items() if count > 0]


def _remaining(state, deck):
    remaining = Counter(deck.counts) if deck else Counter()
    remaining.subtract(state.drawn_from_deck(state.local_player_id))
    return remaining


def _log(value):
    return math.log(1 + max(0, min(100, value)))/4


def _signed_log(value):
    return max(-10., min(10., math.copysign(math.log(1 + abs(value)), value))) if value else 0.


def _keywords(entity, card, in_hand):
    """Attributes 48-54: what a card can do now, printed or given to it."""
    names = ("RUSH", "CHARGE", "LIFESTEAL", "POISONOUS", "REBORN", "TRADEABLE", "CANT_BE_TARGETED_BY_SPELLS")
    return [float(entity.int_tag(name, int(name in card.mechanics)) != 0) if card and (in_hand or name != "TRADEABLE")
            else 0. for name in names]


def _school(card):
    return (SPELL_SCHOOLS.index(card.school) + 1)/8 if card and card.school in SPELL_SCHOOLS else 0


def _attached(state):
    """Enchantments by what they hang on."""
    found = {}
    for entity in state.entities.values():
        if entity.card_type == "ENCHANTMENT" and entity.zone == "PLAY" and entity.card_id:
            found.setdefault(entity.int_tag("ATTACHED"), []).append(entity)
    return found


def _made_how(text):
    """What the card that created another one says it does, in the network's words."""
    text = clean_card_text(text or "").lower()
    found = [kind for kind, word in ((10, "discover"), (11, "copy"), (12, "random")) if word in text]
    return found[0] if len(found) == 1 else 4


def _their_hand(state):
    """One token per card in their hand: only what both players could know."""
    tokens = []
    cards = sorted(state._entities_in("HAND", state.opponent_player_id), key=lambda e: e.int_tag("ZONE_POSITION", 99))
    for slot, entity in enumerate(cards):
        attrs, card, source = [0.] * 56, state.card_for(entity), ""
        attrs[0] = 1
        attrs[1], attrs[2] = entity.hand_turn/64, max(0, state.turn - entity.hand_turn)/64
        dealt = entity.hand_step in ("", "BEGIN_MULLIGAN")
        known = model_id(card.card_id) if card else ""
        if dealt:
            kind = 7 if entity.opening and entity.original else 8 if entity.original else 4
            attrs[1], attrs[2] = 0, state.turn/64
            if kind == 4:
                known = COIN
            elif state.in_mulligan:
                kind, attrs[1], attrs[2] = 3, entity.hand_turn/64, 0  # nobody has swapped anything yet
        elif entity.hand_from == "DECK":
            kind = 9 if entity.hand_step == "MAIN_START" else 3
        elif entity.hand_from == "PLAY":
            kind = 5
        else:
            made_by = next((state.entities[i] for i in map(entity.int_tag, ("DISPLAYED_CREATOR", "CREATOR"))
                            if i in state.entities and state.entities[i].card_id), None)
            maker = state.card_for(made_by) if made_by else None
            source = model_id(made_by.card_id) if made_by else ""
            kind = _made_how(maker.text if maker else "")
        attrs[kind] = 1
        if known:
            attrs[13] = 1
            if card is not None and card.cost is not None:
                attrs[14] = (entity.int_tag("COST", card.cost) - card.cost)/10
        tokens.append(dict(CardId=HAND, Zone=0, Slot=slot, Attrs=attrs,
                           CompIds=[known, source], CompRoles=[0, CREATED_BY]))
    return tokens


def _deck_flags(state, deck, remaining, dense):
    """What cards ask about the deck the match began with."""
    if not deck:
        return
    cards = [(state.cards.by_card_id(key), count) for key, count in deck.counts.items()]
    cards = [(card, count) for card, count in cards if card]
    dense[2] = float(len({card.cost for card, _ in cards}) >= 10)
    dense[3] = float(any(model_id(key) == "BE_013" for key in deck.counts))
    dense[4] = float(sum((card.cost or 0)*count for card, count in cards if card.card_type == "MINION") == 100)
    left = [state.cards.by_card_id(key) for key, count in remaining.items() if count > 0]
    dense[5] = float(not any(card and card.card_class == "NEUTRAL" for card in left))


def _their_plays(state):
    """The cards of their own deck they have played: what gives the deck away."""
    played = dict.fromkeys(i for _, who, i in state.plays if who == state.opponent_player_id)
    cards = [e for e in map(state.entities.get, played) if e is not None and e.original]
    return [model_id(e.base_card_id or e.card_id) for e in cards if e.card_id]


def _sample(state, deck, dense, tokens, actions):
    remaining = _remaining(state, deck)
    _deck_flags(state, deck, remaining, dense)
    # After the tokens that moves point at, so their numbers stay the same.
    return dict(State=dict(Turn=state.turn, Dense128=dense, Tokens=tokens + _effects(state) + _their_hand(state), OwnDeck=_counts(remaining),
                           OppPlayed=_counts(_their_plays(state))),
                Actions=actions)


GIFT_MAKER = "EDR_102t"
# What each Dark Gift changes on the card it comes with. The network sees the card as it will be once picked.
GIFTS = {
    "EDR_100t": dict(ATK=3, LIFESTEAL=1), "EDR_100t1": dict(ATK=2, HEALTH=2), "EDR_100t2": dict(COST=-2, ATK=-2),
    "EDR_100t3": dict(HEALTH=4, TAUNT=1), "EDR_100t6": dict(CHARGE=1), "EDR_100t8": dict(ATK=4, HEALTH=5),
    "EDR_100t9": dict(REBORN=1), "EDR_100t13": dict(DIVINE_SHIELD=1, WINDFURY=1),
}


def _pick(state, deck, choice, dense, tokens, pointers, points):
    """One candidate per card a Discover offers, encoded as the network saw them in training."""
    dense[105] = 1
    source = choice.entity
    source_id = source.entity_id if source else None
    offering = state.entities.get(source_id)
    source_card = model_id((offering.card_id if offering else "") or (source.card_id if source else ""))
    mana = state.mana(state.local_player_id)[0]
    actions, steps, gifts = [], [], []
    for slot, ref in enumerate(choice.choices):
        entity = state.entities[ref.entity_id]
        card = state.card_for(entity)
        if card is None:
            return None  # a hidden card: nothing to judge

        gift = state.entities.get(entity.int_tag("DARK_GIFT_ENTITY")) if source_card == GIFT_MAKER else None
        gift = gift.card_id if gift else ""
        gives = GIFTS.get(gift, {})

        def has(*names):
            return any(entity.int_tag(name) or name in card.mechanics or name in gives for name in names)

        def stat(name, printed):
            return max(0, entity.int_tag(name, printed or 0))

        cost = max(0, stat("COST", card.cost) + gives.get("COST", 0))
        attack, health = (card.attack or 0, card.health or 0)
        attrs = [0.] * 56
        attrs[:12] = [cost/10, cost <= mana, attack/10, health/10, has("TAUNT"), has("DIVINE_SHIELD"),
                      has("DEATHRATTLE"), card.card_type == "SPELL", card.card_type == "MINION",
                      card.card_type in ("WEAPON", "LOCATION"),
                      min(99, max(0, stat("ATK", attack) + gives.get("ATK", 0)))/10,
                      min(99, stat("HEALTH", health) + gives.get("HEALTH", 0))/10]
        attrs[12:19] = [has(name) for name in ("RUSH", "CHARGE", "LIFESTEAL", "POISONOUS", "REBORN")] + [
            has("WINDFURY", "MEGA_WINDFURY"), has("BATTLECRY")]
        school = entity.tag("SPELL_SCHOOL")
        attrs[19] = (int(school) if school.isdigit() else
                     SPELL_SCHOOLS.index(school) + 1 if school in SPELL_SCHOOLS else 0) / 8
        tokens.append(dict(CardId=model_id(entity.card_id), Zone=8, Slot=min(slot, 7), Attrs=attrs))
        if gift:
            tokens[-1].update(CompIds=[gift + ("e1" if gift == "EDR_100t8" else "e")], CompRoles=[ENCHANTED])
        given = state.cards.by_card_id(gift) if gift else None
        gifts.append(given.name if given else "")
        points.append((8, slot, len(choice.choices)))
        pointers.setdefault(ref.entity_id, len(tokens))
        steps.append(Step("pick", card.name, "", (f"With {gifts[-1]}, card" if gifts[-1] else "Card")
                          + f" {slot+1} of {len(choice.choices)}"))
        actions.append(dict(ActionType=4, SourceTokenIdx=pointers.get(source_id, -1), TargetTokenIdx=len(tokens),
                            SourceCardId=source_card, TargetCardId=tokens[-1]["CardId"], Position=-1, ChooseOne=-1,
                            HasTarget=True, TargetIsOwnHero=False, TargetIsEnemyHero=False,
                            IsMinionPlayWithBoard=False))
    return Decision(_sample(state, deck, dense, tokens, actions), steps, list(pointers), points, gifts=gifts)


def mulligan(state, deck=None):
    """The opening hand as Mira's mulligan questions. None when it is not open."""
    if not (state.in_game and state.mulligan_open and state.game_kind == "standard" and state.hero_class(state.opponent_player_id)):
        return None
    board = _board(state, {})
    if board is None:
        return None
    dense, tokens, pointers, labels = board[:4]
    cards, entities = [], []
    for entity, pointer in pointers.items():
        token = tokens[pointer-1]
        if token["Zone"] == 3 and token["CardId"] != COIN:
            cards.append((pointer, token["CardId"], labels[entity]))
            entities.append(entity)
    if len(cards) < 3:
        return None  # still being dealt
    return Mulligan(_sample(state, deck, dense, tokens, []), cards,
                    sorted(range(len(cards)), key=entities.__getitem__),
                    state.hero_class(state.opponent_player_id).upper().replace(" ", ""))


def decision(state, deck=None):
    if not (state.in_game and not state.game_over and state.game_kind == "standard"
            and state.is_local_turn() and not state.in_mulligan and (state.options or state.choice)):
        return None
    choice, options = state.choice, state.options or {}
    if choice and (choice.value != "1-1" or len(choice.choices) < 2):
        return None
    board = _board(state, options)
    if board is None:
        return None
    dense, tokens, pointers, labels, points = board
    if choice:
        return _pick(state, deck, choice, dense, tokens, pointers, points)
    return _moves(state, deck, options, *board)


def _board(state, options):
    """Everything on the table: features, tokens, and where and what each one is."""
    me, enemy = state.local_player_id, state.opponent_player_id
    players = (me, enemy)
    if not all(state.hero(p) and state.hero_health(p)[0] > 0 for p in players):
        return None

    dense = [0.] * 128
    dense[1] = min(state.turn, 30) / 10
    tokens, pointers, labels, points = [], {}, {}, []

    # Minions and locations share one row on screen.
    rows = [sorted((e for e in state._entities_in("PLAY", p) if e.card_type in ("MINION", "LOCATION")),
                   key=lambda e: e.int_tag("ZONE_POSITION", 99)) for p in players]
    places = {e.entity_id: (place, len(row)) for row in rows for place, e in enumerate(row)}

    def add(entity, zone, slot, label):
        attrs = [0.] * 56
        card_id = model_id(entity.card_id)
        tokens.append(dict(CardId=card_id, Zone=zone, Slot=slot, Attrs=attrs))
        place = places.get(entity.entity_id)
        if zone in (4, 5) and place:
            points.append((zone, *place))
        else:
            points.append((zone, slot, state.hand_size(me) if zone == 3 else 1))
        pointers[entity.entity_id] = len(tokens)  # 1-based, CLS occupies index zero
        labels[entity.entity_id] = label
        return attrs

    def ready(entity):
        option = options.get(entity.entity_id)
        return bool(option and option.ok)

    boards = [state.board(p) for p in players]
    attached = _attached(state)

    def enchanted(entity, attrs_index=None):
        """Names what hangs on the card just added."""
        ids = [model_id(e.card_id) for e in attached.get(entity.entity_id, ()) if e.card_id != entity.card_id][:6]
        if ids:
            tokens[-1].update(CompIds=ids, CompRoles=[ENCHANTED]*len(ids))
            if attrs_index is not None:
                tokens[-1]["Attrs"][attrs_index] = 1

    progress = [_progress(state, p) for p in players]
    for side, player in enumerate(players):
        hero = state.hero(player)
        hp, armor = state.hero_health(player)
        mana, crystals = state.mana(player)
        weapon = state.weapon(player)
        power, cost, used = state.hero_power(player)
        attrs = add(hero, side + 1, 0, "face" if side else "Your hero")
        attrs[:7] = [hp/10, armor/10, hero.int_tag("HEALTH")/10, hero.int_tag("ATK")/10,
                     hero.int_tag("FROZEN"), hero.int_tag("IMMUNE"), ready(hero)]
        if weapon:
            attrs[7:9] = [weapon.attack/10, weapon.durability/5]
        attrs[9:15] = [cost/10, bool(power and not used and (side or mana >= cost)),
                       (crystals if side else mana)/10, crystals/10,
                       state.deck_count(player)/30, state.hand_size(player)/10]
        attrs[17] = len(state.secrets(player))/5
        owner = state.entities.get(state.players[player].entity_id) if player in state.players else None
        number = owner.int_tag if owner else lambda name, default=0: default
        done = progress[side]
        attrs[16] = number("CORPSES")/10
        attrs[19:21] = [min(8, number(HERALDED))/4, min(10, number(IMBUED))/5]
        attrs[23:27] = [min(10, state.spell_power(player))/5, min(30, done.spells)/10, len(done.schools)/7,
                        min(20, done.deathrattles)/10]
        attrs[55] = min(30, number("FATIGUE"))/10
        enchanted(hero)
        dense[64 + side] = min(20, number("MAXRESOURCES", 10))/10
        dense[70 + 2*side] = min(10, number("OVERLOAD_OWED"))/5
        dense[71 + 2*side] = min(10, number("OVERLOAD_LOCKED"))/5
        dense[93 + (1 - side)] = min(10, sum(state.turn - 2 <= turn < state.turn and who == player
                                             for turn, who, _ in state.plays))/5
        dense[120 + side] = min(30, number("NUM_FRIENDLY_MINIONS_THAT_DIED_THIS_GAME"))/15
        cls = state.hero_class(player).upper().replace(" ", "")
        if cls in CLASSES:
            dense[42 + side*11 + CLASSES.index(cls)] = 1
        # A hero's swing counts with the minions': ours now, theirs as their weapon allows next turn.
        if not hero.int_tag("FROZEN"):
            swings = state.hero_swings(player) if ready(hero) or side else 0
            damage = (weapon.attack if weapon else 0) if side else state.hero_attack(player)
            if side:
                dense[32] += damage/5
            elif swings and damage > 0:
                dense[30] += swings/5
                dense[31] += damage*swings/5
    player_entity = state.entities.get(state.players[me].entity_id)
    if player_entity:
        dense[33] = player_entity.int_tag("FIRST_PLAYER")
        dense[107] = min(state.moves_made, 15)/10
        before, now = state.last_turn_start, state.strength()
        if before:
            dense[89:93] = [max(-3, min(3, (b - a)/15)) for a, b in zip(before, now)]
        dense[100] = min(player_entity.int_tag("NUM_CARDS_PLAYED_THIS_TURN"), 15)/5

    for slot, item in enumerate(state.hand_cards(me)):
        entity = state.entities[item.entity_id]
        card = item.card
        if not card:
            return None
        cost = item.cost
        dense[18] += min(cost, 10)/10
        attrs = add(entity, 3, slot, card.name)
        printed = card.cost if card.cost is not None else cost
        attrs[:3] = [min(15, cost)/10, max(-5, min(10, printed-cost))/5, cost <= state.mana(me)[0]]
        attrs[9:13] = [slot/10, item.attack/10, item.health/10, entity.int_tag("DURABILITY")/5]
        attrs[13:18] = [card.card_type == kind for kind in ("MINION", "SPELL", "WEAPON", "LOCATION", "HERO")]
        attrs[18:20] = [entity.int_tag(tag, int(tag in card.mechanics)) for tag in ("TAUNT", "DIVINE_SHIELD")]
        # The network saw these five only on cards that were given them; the printed ones are in 48-54.
        attrs[20:25] = [entity.int_tag(tag) != 0 and tag not in card.mechanics
                        for tag in ("RUSH", "CHARGE", "LIFESTEAL", "POISONOUS", "REBORN")]
        attrs[25:28] = [any(name in card.mechanics or entity.int_tag(name) for name in names)
                        for names in (("WINDFURY", "MEGA_WINDFURY"), ("DEATHRATTLE",), ("BATTLECRY",))]
        number = entity.int_tag("TAG_SCRIPT_DATA_NUM_1")
        attrs[3:5] = [_log(number), number > 0]
        attrs[32:35] = [_log(entity.int_tag("TAG_SCRIPT_DATA_NUM_2")), _school(card), RACES.get(card.race, 0)/13]
        attrs[35] = entity.int_tag("POWERED_UP")
        if card.card_type in ("MINION", "WEAPON"):
            extra = item.attack - (card.attack or 0) + item.health - (card.health or 0)
            attrs[5] = max(-1, min(3, extra/10))
        attrs[7] = entity.int_tag("TAG_SCRIPT_DATA_NUM_2") > 0
        attrs[48:55] = _keywords(entity, card, True)
        enchanted(entity, 7)

    for side, board in enumerate(boards):
        dense[6 + side] = len(board)
        for slot, unit in enumerate(board):
            entity = state.entities[unit.entity_id]
            name = unit.card.name if unit.card else unit.card_id
            attrs = add(entity, 4 + side, slot, name)
            attrs[:6] = [unit.attack/10, unit.health/10, unit.taunt, unit.divine_shield,
                         unit.frozen, entity.int_tag("DEATHRATTLE")]
            printed = unit.card.mechanics if unit.card else ()
            attrs[7:10] = [entity.int_tag(tag) != 0 and tag not in printed for tag in ("LIFESTEAL", "POISONOUS", "REBORN")]
            attrs[10] = entity.int_tag("WINDFURY")
            attrs[14:18] = [unit.health < unit.max_health, unit.max_health/10, 0, unit.dormant]
            attrs[20] = min(15, entity.int_tag("COST", (unit.card.cost if unit.card else 0) or 0))/10
            attrs[24] = state._attacks_left(entity)/4 if unit.can_attack else 0
            attrs[28] = unit.stealth
            attrs[30:32] = [unit.charge and "CHARGE" not in printed, unit.rush and "RUSH" not in printed]
            attrs[27] = min(10, unit.spell_power)/5
            attrs[41:44] = [_log(entity.int_tag("TAG_SCRIPT_DATA_NUM_1")), _log(entity.int_tag("TAG_SCRIPT_DATA_NUM_2")),
                            RACES.get(unit.card.race, 0)/13 if unit.card else 0]
            attrs[48:55] = _keywords(entity, unit.card, False)
            enchanted(entity, 40)
            dense[8 + side] += unit.attack/5
            dense[10 + side] += unit.health/5
            dense[12 + side] += unit.health/5 if unit.taunt else 0
            dense[14 + side] += unit.divine_shield
            dense[25 + side] += attrs[20]
            dense[27 + side] += attrs[5]
            if side and not unit.frozen and not unit.dormant:
                dense[32] += unit.attack/5
            elif not side and unit.can_attack:
                dense[30] += attrs[24]*4/5
                dense[31 if unit.can_attack_face else 29] += unit.attack*attrs[24]*4/5

    for side, row in enumerate(rows):
        slot = len(boards[side])  # the simulator lists locations after minions
        for entity in (e for e in row if e.card_type == "LOCATION"):
            card = state.card_for(entity)
            attrs = add(entity, 4 + side, slot, card.name if card else "Location")
            health = entity.int_tag("HEALTH")
            attrs[1] = attrs[15] = (health - entity.int_tag("DAMAGE"))/5  # uses left
            attrs[20] = min(15, entity.int_tag("COST", (card.cost if card else 0) or 0))/10
            attrs[21] = entity.int_tag("EXHAUSTED")
            slot += 1
        if any(e.card_type == "LOCATION" for e in row):
            # Layout 8+: once a location is in the row, the slot also says where each one stands.
            for e in row:
                token = tokens[pointers[e.entity_id]-1]
                token["Slot"] += 8 * (places[e.entity_id][0] + 1)

    for side, player in enumerate(players):
        for entity in state._entities_in("PLAY", player):
            if entity.card_type != "HERO_POWER":
                continue
            card = state.card_for(entity)
            attrs = add(entity, 6 + side, 0, card.name if card else "Hero power")
            attrs[0] = 1
            attrs[8] = state.hero_power(player)[1]/10
            attrs[9] = entity.int_tag("EXHAUSTED")
            attrs[14] = ready(entity)
    return dense, tokens, pointers, labels, points


def _progress(state, player):
    """Spells cast, their schools and the Deathrattle minions of one player so far."""
    cards = [state.card_for(state.entities[i]) for _, who, i in state.plays if who == player and i in state.entities]
    spells = [card for card in cards if card and card.card_type == "SPELL"]
    return SimpleNamespace(spells=2*len(spells),  # the simulator notes a cast when it starts and when it ends
                           schools={card.school for card in spells if card.school in SPELL_SCHOOLS},
                           deathrattles=state.deathrattles[player])


def _effects(state):
    attached = _attached(state)
    return [token for side, player in enumerate((state.local_player_id, state.opponent_player_id))
            for token in _effects_of(state, player, side, attached, _progress(state, player))[:23]]


def _effects_of(state, player, side, attached, progress):
    """What works on a player without standing on the board, as the network lists it."""
    found = []

    def add(card_id, kind, first, second=0., third=0., **more):
        attrs = [0.] * 56
        attrs[kind] = 1
        attrs[8:11] = [first, second, third]
        for index, value in more.pop("flags", {}).items():
            attrs[index] = float(value)
        found.append(dict(CardId=card_id, Zone=6 + side, Slot=len(found) + 1, Attrs=attrs, **more))

    hero, owner = state.hero(player), state.players[player].entity_id
    seen = set()
    for entity in attached.get(owner, []) + attached.get(hero.entity_id if hero else None, []):
        numbers = [entity.int_tag(f"TAG_SCRIPT_DATA_NUM_{i}") for i in (1, 2, 3)]
        if (entity.card_id, *numbers) in seen:
            continue
        seen.add((entity.card_id, *numbers))
        maker = state.entities.get(entity.int_tag("CREATOR"))
        made_by = model_id(maker.card_id) if maker and maker.card_id else ""
        parts = dict(CompIds=[made_by], CompRoles=[CREATED_BY]) if made_by else {}
        add(model_id(entity.card_id), 1, *map(_signed_log, numbers), **parts)
    for entity in state._entities_in("SECRET", player):
        card = state.card_for(entity)
        total = entity.int_tag("QUEST_PROGRESS_TOTAL")
        if total and card:
            now = entity.int_tag("QUEST_PROGRESS")
            add(model_id(entity.card_id), 2, now/total, math.log(1 + max(0, now)))
        elif not total and card and not side:
            add(model_id(entity.card_id), 6, 1.)
    weapon = state.weapon(player)
    if weapon and weapon.card:
        add(model_id(weapon.card.card_id), 5, weapon.attack/5, weapon.durability/5)
    hidden = len(state.secrets(player)) if side else 0
    if hidden:
        add("UNKNOWN_SECRET", 6, min(5, hidden)/5, 1.)
    cast, schools = min(30, progress.spells)/10, len(progress.schools)/7
    if progress.deathrattles:
        add("GLOBAL_NZOTH_DR_POOL", 7, min(20, progress.deathrattles)/10)
    if progress.spells:
        add("GLOBAL_SPELLS_PLAYED", 7, cast, schools)
    if progress.schools:
        add("GLOBAL_SPELL_SCHOOLS", 7, schools, cast,
            flags={15 + i: name in progress.schools for i, name in enumerate(SPELL_SCHOOLS)})
    entity = state.entities.get(owner)
    for name, number in COUNTERS.items():
        value = entity.int_tag(name) if entity else 0
        if value:
            add(f"TAG_{number}", 4, _signed_log(value))
    return found


def _moves(state, deck, options, dense, tokens, pointers, labels, points):
    """One candidate per move the game offers."""
    me, enemy = state.local_player_id, state.opponent_player_id
    players = (me, enemy)
    actions, steps = [], []
    for source, option in options.items():
        if not option.ok or source not in pointers:
            continue
        entity = state.entities[source]
        if entity.controller != me:
            continue
        zone = tokens[pointers[source]-1]["Zone"]
        kind = {1: 2, 3: 0, 4: 1, 6: 3}.get(zone)
        location = entity.card_type == "LOCATION" and entity.zone == "PLAY"
        if location:
            kind = 8
        if kind is None or (kind in (1, 2) and not option.targets):
            continue
        card = state.card_for(entity)
        choose_one = bool(card and "CHOOSE_ONE" in card.mechanics)
        if choose_one and kind == 3:
            continue
        # Each half of a Choose One card is a move of its own. Without halves
        # the game does both at once.
        halves = ([(i, sub) for i, sub in enumerate(option.subs, 1) if sub.ok] if choose_one and option.subs
                  else [(0 if choose_one else -1, option)])
        moves = []
        for half, offer in halves:
            targets = offer.targets if offer.has_target_list else [None]
            # A minion whose battlecry has nothing to hit is still playable.
            if not targets and kind == 0 and entity.card_type != "SPELL":
                targets = [None]
            chosen = ""
            if half > 0:
                offered = state.entities.get(offer.entity_id)
                found = state.card_for(offered) if offered else None
                chosen = f"Choose {found.name if found else ('left', 'right')[min(half, 2) - 1]}"
            moves += [(half, chosen, target) for target in targets]
        for half, chosen, target in moves:
            if target is not None and target not in pointers:
                continue
            dest = pointers.get(target, -1)
            target_name = labels.get(target, "")
            if dest > 2 and points[dest-1][0] in (4, 5):
                owner = "your" if points[dest-1][0] == 4 else "enemy"
                target_name = f"{owner} {target_name} #{points[dest-1][1]+1}"
            note = ""
            if zone in (3, 4):
                position = points[pointers[source]-1][1] + 1
                note = f"Hand #{position}" if zone == 3 else f"Board #{position}"
            note = ", ".join(filter(None, (chosen, note)))
            steps.append(Step("play" if location else ("play", "attack", "attack", "hero_power")[kind],
                              labels[source], target_name, note))
            actions.append(dict(ActionType=kind, SourceTokenIdx=pointers[source], TargetTokenIdx=dest,
                                SourceCardId=tokens[pointers[source]-1]["CardId"],
                                TargetCardId=tokens[dest-1]["CardId"] if target else "",
                                Position=-1, ChooseOne=half, HasTarget=target is not None,
                                TargetIsOwnHero=dest == 1, TargetIsEnemyHero=dest == 2, IsMinionPlayWithBoard=False))
    if not actions:
        return None
    if 0 in state.options and state.options[0].ok:
        steps.append(Step("end_turn"))
        actions.append(dict(ActionType=5, SourceTokenIdx=-1, TargetTokenIdx=-1,
                            SourceCardId="", TargetCardId="", Position=-1, ChooseOne=-1,
                            HasTarget=False, TargetIsOwnHero=False, TargetIsEnemyHero=False,
                            IsMinionPlayWithBoard=False))
    remaining = _remaining(state, deck)
    sample = _sample(state, deck, dense, tokens, actions)
    result = Decision(sample, steps, list(pointers), points, names=[labels[e] for e in pointers])
    # Decline search where the snapshot cannot reproduce major public effects.
    extra = state.shuffled_in(me)
    weapons = [(p, state.weapon(p)) for p in players]
    known = sum(remaining.values()) + sum(extra.values())
    result.blocked = "; ".join(why for why, bad in (
        ("a choice" if state.choice else "one move", len(actions) < 2 or bool(state.choice)),
        (f"deck of {state.deck_count(me)}, {known} known", known != state.deck_count(me)),
        ("drawn but not in the list: " + ", ".join(c for c, n in remaining.items() if n < 0), min(remaining.values(), default=0) < 0),
        ("unknown weapon", any(weapon and not weapon.card for _, weapon in weapons)),
    ) if bad)
    if not result.blocked:
        result.search = dict(
            Turn=state.turn, Classes=[state.hero_class(p).upper().replace(" ", "") for p in players],
            Remaining=list(remaining.elements()), EnemyDeck=state.deck_count(enemy),
            Played=round(dense[100]*5), Actions=actions, First=bool(dense[33]),
            Plays=[dict(Card=model_id(state.entities[i].card_id), Turn=turn, Own=who == me, Original=state.entities[i].original)
                   for turn, who, i in state.plays if i in state.entities and state.entities[i].card_id
                   and turn < state.turn],
            Shuffled=[dict(Maker=model_id(card), Count=n) for card, n in extra.items()],
            Secrets=[dict(Card=model_id(e.card_id) if e.card_id else "", Own=p == me, Class=e.tags.get("CLASS") or state.hero_class(p).upper().replace(" ", ""))
                     for p in players for e in state._entities_in("SECRET", p) if not e.int_tag("QUEST_PROGRESS_TOTAL")],
            Weapons=[dict(Card=model_id(w.card.card_id), Attack=w.attack, Durability=w.durability, Own=p == me)
                     for p, w in weapons if w],
            Quests=[dict(Card=model_id(e.card_id), Progress=e.int_tag("QUEST_PROGRESS"),
                         Total=e.int_tag("QUEST_PROGRESS_TOTAL"), Own=p == me,
                         Used=bool(e.int_tag("EXHAUSTED"))) for p in players for e in state.quests(p)],
            Tokens=[dict(token, Attrs=list(map(float, token["Attrs"])),
                         Age=state.entities[uid].int_tag("NUM_TURNS_IN_PLAY", 2),
                         Attacks=state.entities[uid].int_tag(
                             "LOCATION_ACTION_COOLDOWN" if state.entities[uid].card_type == "LOCATION"
                             else "NUM_ATTACKS_THIS_TURN"))
                    for uid, token in zip(pointers, tokens)],
        )
    return result


class Policy:
    def __init__(self, root: Path, device="auto"):
        import torch
        ready = torch.cuda.is_available()  # also true for an AMD card with the ROCm build
        if device == "gpu" and not ready:
            raise RuntimeError("mira_device is gpu, but this Python has no working GPU build of torch")
        self.device = "cuda" if ready and device != "cpu" else "cpu"
        if self.device == "cuda":
            plain_attention()
        checkpoint = root / "weights/ema1301.pt"
        with checkpoint.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != CHECKSUM:
                raise ValueError("Invalid ema1301 checkpoint checksum")
        exp = str((root / "exp").resolve())
        sys.path.insert(0, exp)
        try:
            import train_autostone as engine
        finally:
            sys.path.remove(exp)
        self.engine = engine
        self.root = root
        self.checkpoint = checkpoint
        self.model, self.vocab = engine.load_checkpoint(checkpoint, self.device)
        self.model.eval()
        self.card_ids = {number: card for card, number in self.vocab.items()}

    def choose(self, request):
        return self.judge(request).index

    def judge(self, request):
        import torch
        with torch.inference_mode():
            return self._mulligan(request) if isinstance(request, Mulligan) else self._move(request)

    def _run(self, samples):
        config = self.model.config
        rows = [self.engine.encode_state(sample, self.vocab, config=config) for sample in samples]
        output = self.model(self.engine.pack_states(rows, self.device, config=config), return_rep=True)
        return output, rows

    def _move(self, request):
        import torch
        output, rows = self._run([request.sample])
        logits = output["policy_logits"][0]
        if not torch.isfinite(logits).all():
            raise ValueError("Invalid policy scores")
        return Judgement(logits.argmax().item(), self._win(output), self._their_hand(request.sample, output),
                         shares=logits[:len(request.steps)].float().softmax(-1).tolist())

    @staticmethod
    def _win(output):
        value = output["value_logit"][0].sigmoid().item()
        return value if 0 <= value <= 1 else None  # not a number: say nothing

    def _their_hand(self, sample, output, keep=6):
        """The likeliest cards for every face-down card in their hand."""
        import torch
        tokens = sample["State"]["Tokens"]
        places = [i for i, token in enumerate(tokens) if token["CardId"] == HAND]
        if not places:
            return []
        positions = torch.tensor(places, device=self.device)
        rows = torch.zeros_like(positions)
        logits = self.model.hand_logits(output["tok_rep"][rows, positions], output["hand_table"])
        if self.model.config.hand_groups:
            logits = self.model.hand_candidates(logits, output["hand_public"], rows, positions)
        chances, ids = logits.float().softmax(-1).topk(keep)
        result = []
        for place, chance, number in zip(places, chances.tolist(), ids.tolist()):
            known = tokens[place]["CompIds"][0]
            result.append([(known, 1.)] if known else
                          [(self.card_ids.get(i + 1, ""), c) for i, c in zip(number, chance) if c >= .01])
        return result

    def _mulligan(self, request):
        """Card by card, each answer seen by the next, over the decks this class plays."""
        decks = self._enemy_decks(request.enemy_class)
        keep = [0.] * len(request.cards)
        tokens = [dict(token, Attrs=list(token["Attrs"])) for token in request.sample["State"]["Tokens"]]
        state = dict(request.sample["State"], Tokens=tokens)
        answers, win, seen = {}, None, set()
        for place in request.order:
            pointer, card, _ = request.cards[place]
            if card in ALWAYS_KEPT and card not in seen:
                seen.add(card)
                answers[place] = keep[place] = 1.
                tokens[pointer-1]["Attrs"][36] = 1
        for place in request.order:
            if place in answers:
                continue
            pointer, card, _ = request.cards[place]
            samples = [dict(State=state, Actions=[dict(
                ActionType=11, SourceTokenIdx=pointer, TargetTokenIdx=-1, SourceCardId=card, TargetCardId="",
                Position=-1 - deck, ChooseOne=replace, HasTarget=False, TargetIsOwnHero=False,
                TargetIsEnemyHero=False, IsMinionPlayWithBoard=False) for replace in (0, 1)]) for deck, _ in decks]
            output, _ = self._run(samples)
            logits = output["policy_logits"]
            chances = (logits[:, 0] - logits[:, 1]).sigmoid().tolist()
            keep[place] = sum(weight * chance for (_, weight), chance in zip(decks, chances))
            if keep[place] != keep[place]:
                raise ValueError("Invalid mulligan scores")
            win = self._win(output) if win is None else win
            tokens[pointer-1]["Attrs"][36 if keep[place] >= .5 else 37] = 1
        return Judgement(win=win, keep=keep)

    def _enemy_decks(self, enemy_class):
        """(number, share) of every deck type the mulligan was trained against for this class."""
        table = json.loads((self.root / "exp/decks/archetypes.json").read_text("utf-8"))
        known = [(row["id"], row["share"]) for row in table["archetypes"].values()
                 if row["card_class"] == enemy_class and row["share"] > 0]
        rest = table["other"].get(enemy_class, 0)
        if rest > 0 or not known:
            known.append((0, rest or 1))
        total = sum(share for _, share in known)
        return [(number, share/total) for number, share in known]

    def win_rates(self):
        """Ladder win rate per deck type, in percent."""
        path = self.root / "training/deck-winrates.csv"
        if not path.is_file():
            return {}
        with path.open(encoding="utf-8", newline="") as stream:
            return {row["archetype"]: float(row["hsguru_winrate_pct"]) for row in csv.DictReader(stream)
                    if row.get("hsguru_winrate_pct")}

    def search_server(self):
        from contextlib import contextmanager

        @contextmanager
        def server():
            exp = self.root / "exp"
            gpu = self.device == "cuda"
            args = SimpleNamespace(
                dotnet=Path.home() / ".dotnet/hearthmagician/dotnet.exe",
                worker=exp / "bin/Coach/Experiment.dll", device=self.device, bf16=False, compile=False,
                port=0, server_flags=["--static-weights", "--cpu-threads", "4"],
                decks_info=self.engine.deck_pool_info(exp / "decks/ladder-3722/mix-20261228b/decks.json"),
            )
            sys.path.insert(0, str(exp))
            try:
                from autostone_gpu_server import gpu_spec
                if gpu and not hasattr(self.engine, "_plain_server"):
                    self.engine._plain_server = start = self.engine._server_process
                    # command: python -u autostone_gpu_server.py ...
                    self.engine._server_process = lambda command: start(
                        [*command[:2], str(Path(__file__).with_name("mira_server.py")), *command[2:]])
                rules = self.engine.checkpoint_rules(str(self.checkpoint))
                manager = self.engine.gpu_server(args, self.checkpoint)
            finally:
                sys.path.remove(str(exp))
            with manager as port:
                command = self.engine.worker_command(
                    args, "autostone-play", coach_stdin=1, coach_strength=2 if gpu else 1, model=gpu_spec(port, 0), hand_prediction=1,
                    page=self.root / "web/play.html", catalog=self.root / "web/names.zh.json",
                    banner=self.root / "assets/mira-banner.webp", mull_mode="policy",
                    **rules, **self.engine.worker_deck_options(args))
                worker = SearchWorker(command, exp)
                try:
                    yield worker
                finally:
                    worker.close()
        return server()


class SearchWorker:
    """Keep the simulator warm. Each input line creates an independent game.

    One request is outstanding at a time and carries an id the worker repeats.
    A process that is late, confused or dead is killed and replaced.
    """

    TIMEOUT = 15.
    FIRST_TIMEOUT = 45.  # a new process also has to start .NET and read the decks

    def __init__(self, command, cwd):
        self.command = command
        self.cwd = cwd
        self.process = None
        self.closed = False
        self.missing = None
        self._lock = threading.Lock()
        self._ident = 0
        self._fresh = True

    def kill(self):
        """Stop for good. Safe from any thread; unblocks a running choose()."""
        with self._lock:
            self.closed = True
            if self.process is not None:
                self.process.kill()

    def close(self):
        """Reap the process. Only from the thread that calls choose()."""
        with self._lock:
            process, self.process = self.process, None
        if process is None:
            return
        process.kill()
        for pipe in (process.stdin, process.stdout):
            try:
                pipe.close()
            except OSError:
                pass  # unsent input to a dead process
        process.wait()

    def _start(self):
        if self.process is not None and self.process.poll() is None:
            return self.process
        self.close()
        with self._lock:
            if self.closed:
                raise RuntimeError("Legend worker is closed")
            self.process = subprocess.Popen(
                self.command, cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self._fresh = True
            return self.process

    def choose(self, request):
        """The searched move, or None when the simulator cannot judge this position."""
        process = self._start()
        self._ident += 1
        limit = self.FIRST_TIMEOUT if self._fresh else self.TIMEOUT
        expired = threading.Event()

        def expire():
            expired.set()
            process.kill()

        timer = threading.Timer(limit, expire)
        timer.daemon = True
        timer.start()
        try:
            process.stdin.write(json.dumps(dict(request.search, Id=self._ident, Prefer=request.prefer)) + "\n")
            process.stdin.flush()
            move = self._read(process, len(request.steps))
            self._fresh = False
            return move
        except Exception as exc:
            timer.cancel()
            self.close()
            if expired.is_set():
                raise TimeoutError(f"Legend search exceeded {limit:g} seconds") from exc
            raise
        finally:
            timer.cancel()
            timer.join()
            if expired.is_set():
                self.close()  # never give a killed process another position

    def _read(self, process, count):
        diagnostic = ""
        for line in process.stdout:
            if not line.startswith("COACH "):
                if not line.startswith("AUTOSTONE_DECKS"):
                    diagnostic = (diagnostic + line)[-750:]
                continue
            reply = json.loads(line[6:])
            if not isinstance(reply, dict) or "id" not in reply:
                raise RuntimeError("Coach.cs is out of date: rebuild exp/bin/Coach")
            if reply["id"] not in (self._ident, -1):
                continue  # answers an earlier position
            if reply.get("error"):
                raise RuntimeError(f"Legend worker: {reply['error']}")
            self.missing = reply.get("missing")  # what the simulator cannot do here; the replay tool prints it
            index = reply.get("index")
            if (isinstance(index, int) and 0 <= index < count
                    and reply.get("mode") in ("search", "lethal")):
                return reply
            return None
        raise RuntimeError(diagnostic or "Legend worker stopped")


class Legend:
    """Runs searches on one thread, newest position only.

    `results` receives (ticket, game, request, move); move is None on failure.
    """

    RESTART_SERVER_AFTER = 2
    GIVE_UP_AFTER = 5

    def __init__(self, open_server, results):
        self.open_server = open_server
        self.results = results
        self.jobs = queue.SimpleQueue()
        self.closed = False
        self.dead = False
        self.worker = None
        # Not a daemon: leaving the server context is what stops its process.
        self.thread = threading.Thread(target=self._run, name="legend")
        self.thread.start()

    def submit(self, ticket, game, request):
        if not (self.closed or self.dead):
            self.jobs.put((ticket, game, request))

    def close(self):
        """Does not block: the thread tears the server down and exits."""
        self.closed = True
        self.jobs.put(None)
        worker = self.worker
        if worker is not None:
            worker.kill()

    def _next(self, job):
        """Skip positions that a newer one has already replaced."""
        while job is not None and not self.jobs.empty():
            job = self.jobs.get()
        return job

    def _run(self):
        failures = 0
        job = self.jobs.get()
        try:
            while job is not None and not self.closed:
                with self.open_server() as worker:
                    self.worker = worker
                    while job is not None and not self.closed:
                        job = self._next(job)
                        if job is None:
                            break
                        ticket, game, request = job
                        try:
                            move = worker.choose(request)
                        except Exception:
                            if self.closed:
                                break
                            log.exception("Legend search failed, keeping Mira policy")
                            failures += 1
                            self.results((ticket, game, request, None))
                            if failures >= self.GIVE_UP_AFTER:
                                self.dead = True
                                return
                            job = self.jobs.get()
                            if failures % self.RESTART_SERVER_AFTER == 0:
                                break  # the inference server may be what died
                            continue
                        failures = 0
                        if move:
                            self.results((ticket, game, request, move))
                        else:
                            log.info("Legend skipped position with unmatched simulator options: %s",
                                     getattr(worker, "missing", None))
                        job = self.jobs.get()
                self.worker = None
        except Exception:
            log.exception("Legend server unavailable")
            self.dead = True
            if job is not None:
                self.results((*job, None))
        finally:
            self.worker = None
