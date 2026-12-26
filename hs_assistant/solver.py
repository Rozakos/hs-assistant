"""Search over this turn's attacks.

Two things have lost games in this project: a lethal called through Taunts, and
Rush minions sent at the face. Neither is a matter of opinion, so neither is
left to one. Illegal attacks are simply not in the search.

The search walks sequences of attacks. Every attacker may go next, in any
order, because order matters: the small minion has to clear the Taunt *before*
the big one can go face. Positions that end up the same are merged, and only
the most promising ones are kept when a board gets huge, so a full board still
answers in milliseconds.

Two objectives, because a turn has two shapes. Lethal is all-or-nothing, so it
maximises face damage and ignores what dies getting there. Every other turn is
about the board, so it maximises trade value with a mild pull towards the face.

Scope is one turn and attacks only. Damage from cards is passed in by the
caller as `burst_damage`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from .cards import Card, clean_card_text
from .gamestate import BoardMinion, GameState

FACE = "face"
FACE_ID = -1

TRADE_WEIGHT = 2
"""How much a point of stats is worth against a point of face damage when no
lethal exists. Two means a clean 3/3-for-nothing trade outweighs six to the
face, which is roughly right while both players still have a deck."""

BEAM = 160
"""Positions kept per step. Normal boards never reach it, so the answer is
exact; it only bites on two nearly full boards of different minions."""


@dataclass(frozen=True)
class Attacker:
    name: str
    attack: int
    can_attack_face: bool
    """False for a Rush minion on the turn it landed. Not the same as being
    unable to attack at all -- it can still trade."""
    health: int = 1
    divine_shield: bool = False
    swings: int = 1
    poisonous: bool = False
    lifesteal: bool = False
    is_hero: bool = False
    ident: int = 0

    @property
    def useful(self) -> bool:
        return self.attack > 0 and self.swings > 0

    @property
    def value(self) -> int:
        return self.attack + self.health

    def survives(self, incoming: int) -> bool:
        return incoming <= 0 or self.divine_shield or incoming < self.health

    def after(self, incoming: int, poisoned: bool = False) -> "Attacker":
        """The attacker once it has swung and taken the hit back."""
        shield, health = self.divine_shield, self.health
        if incoming > 0:
            if shield:
                shield = False
            else:
                health = 0 if poisoned and not self.is_hero else health - incoming
        return replace(
            self, health=health, divine_shield=shield,
            swings=self.swings - 1 if health > 0 else 0,
        )


@dataclass(frozen=True)
class Defender:
    name: str
    attack: int
    health: int
    taunt: bool
    divine_shield: bool
    poisonous: bool = False
    reborn: bool = False
    ident: int = 0
    lifesteal: bool = False
    """Hits back and heals its hero for it."""
    risky: bool = False
    """Its death may do something that gets in the way, such as leave a Taunt."""

    @property
    def alive(self) -> bool:
        return self.health > 0

    @property
    def value(self) -> int:
        return self.attack + self.health

    def hit(self, damage: int, poisonous: bool = False) -> "Defender":
        """Apply damage, honouring Divine Shield and Reborn.

        A shield absorbs the whole hit regardless of size, so a 10-attack
        minion into a shielded 1/1 accomplishes nothing but popping it. A
        Reborn minion comes straight back with 1 health -- and its Taunt.
        """
        if damage <= 0:
            return self
        if self.divine_shield:
            return replace(self, divine_shield=False)
        health = 0 if poisonous else self.health - damage
        if health <= 0 and self.reborn:
            return replace(self, health=1, reborn=False)
        return replace(self, health=health)


@dataclass(frozen=True)
class Swing:
    attacker: str
    target: str
    note: str = ""
    attacker_id: int = 0
    target_id: int = 0


@dataclass(frozen=True)
class Result:
    face_damage: int
    swings: tuple[Swing, ...]
    lethal: bool = False
    trade_score: int = 0

    def describe(self) -> str:
        if not self.swings:
            return "no attacks worth making"
        return "; ".join(
            f"{s.attacker} -> {s.target}" + (f" ({s.note})" if s.note else "")
            for s in self.swings
        )


def _taunts_alive(defenders: tuple[Defender, ...]) -> bool:
    return any(d.alive and d.taunt for d in defenders)


def _swing_note(attacker: Attacker, defender: Defender, after: Defender, survives: bool) -> str:
    killed = not after.alive
    note = (
        "pops Divine Shield" if defender.divine_shield
        else "kills it" if killed
        else "comes back with 1 hp" if defender.reborn and not after.reborn
        else f"leaves {after.health} hp"
    )
    if attacker.is_hero:
        return note + (f", you take {defender.attack}" if defender.attack > 0 else "")
    if killed and survives:
        note += ", survives"
    elif not survives:
        note += ", trades"
    return note


def _search(
    attackers: tuple[Attacker, ...],
    defenders: tuple[Defender, ...],
    face_weight: float,
    trade_weight: float,
    hero_cost: float = 0.5,
    beam: int = BEAM,
    certain: bool = False,
) -> tuple[int, int, tuple[Swing, ...]]:
    """Best (face damage, trade score, swings) for the given weights.

    Face damage is net of what lifesteal defenders heal back. With `certain`,
    nothing risky is killed, so the result holds whatever Deathrattles do.
    """
    # State -> (score, face, trade, swings). Two routes to the same position
    # keep only the better one, which is what makes trying every order cheap.
    layer = {(attackers, defenders): (0.0, 0, 0.0, ())}
    best = (0.0, 0, 0.0, ())

    while layer:
        following: dict = {}
        for (mine, theirs), (_score, face, trade, swings) in layer.items():
            walled = _taunts_alive(theirs)
            tried: set[Attacker] = set()
            for i, attacker in enumerate(mine):
                if not attacker.useful:
                    continue
                twin = replace(attacker, name="", ident=0)
                if twin in tried:  # identical minions: one of them is enough
                    continue
                tried.add(twin)

                if attacker.can_attack_face and not walled:
                    moved = mine[:i] + (replace(attacker, swings=attacker.swings - 1),) + mine[i + 1:]
                    hit = face + attacker.attack
                    entry = (
                        face_weight * hit + trade_weight * trade, hit, trade,
                        swings + (Swing(attacker.name, FACE, f"{attacker.attack} dmg",
                                        attacker.ident, FACE_ID),),
                    )
                    _keep(following, (moved, theirs), entry)

                for j, defender in enumerate(theirs):
                    if not defender.alive or (walled and not defender.taunt):
                        continue
                    if (
                        attacker.is_hero and not attacker.divine_shield
                        and defender.attack >= attacker.health
                    ):
                        continue  # our hero would die swinging
                    after = defender.hit(attacker.attack, attacker.poisonous)
                    if certain and defender.risky and (
                        not after.alive or after.reborn != defender.reborn
                    ):
                        continue
                    healed = (
                        defender.attack if defender.lifesteal and not attacker.divine_shield else 0
                    )
                    left = face - max(0, healed)
                    survives = attacker.is_hero or (
                        attacker.survives(defender.attack)
                        and not (defender.poisonous and defender.attack > 0
                                 and not attacker.divine_shield)
                    )
                    delta: float = 0
                    if not after.alive:
                        delta += defender.value
                    elif defender.reborn and not after.reborn:
                        delta += defender.value - 1 - defender.attack / 2
                    if attacker.is_hero:
                        delta -= hero_cost * max(0, defender.attack)
                    elif not survives:
                        delta -= attacker.value
                    gained = trade + delta

                    moved = mine[:i] + (attacker.after(defender.attack, defender.poisonous),) + mine[i + 1:]
                    board = theirs[:j] + (after,) + theirs[j + 1:]
                    entry = (
                        face_weight * left + trade_weight * gained, left, gained,
                        swings + (Swing(attacker.name, defender.name,
                                        _swing_note(attacker, defender, after, survives),
                                        attacker.ident, defender.ident),),
                    )
                    _keep(following, (moved, board), entry)

        for entry in following.values():
            if entry[0] > best[0]:
                best = entry
        if len(following) > beam:
            ranked = sorted(following.items(), key=lambda kv: _promise(kv, face_weight), reverse=True)
            following = dict(ranked[:beam])
        layer = following

    return best[1], int(best[2]), best[3]


def _keep(states: dict, key: tuple, entry: tuple) -> None:
    current = states.get(key)
    if current is None or entry[0] > current[0]:
        states[key] = entry


def _promise(item: tuple, face_weight: float) -> float:
    """Rough upper bound, so half-finished kills are not thrown away early."""
    (mine, theirs), entry = item
    left = sum(a.attack * a.swings for a in mine if a.useful)
    wall = sum(d.health + (3 if d.divine_shield else 0) for d in theirs if d.alive and d.taunt)
    return entry[0] + face_weight * max(0, left - wall)


def lethal_attacks(
    attackers: list[Attacker], defenders: list[Defender], enemy_health: int
) -> Result | None:
    """The attacks that surely kill the hero, or None. Only Taunts matter."""
    attackers = tuple(a for a in attackers if a.useful)
    reach = sum(a.attack * a.swings for a in attackers if a.can_attack_face)
    if reach < enemy_health:
        return None
    walls = tuple(d for d in defenders if d.alive and d.taunt)
    # Big minions first gives the plainest order when several work.
    ordered = tuple(sorted(attackers, key=lambda a: a.attack, reverse=True))
    face, trade, swings = _search(ordered, walls, face_weight=1, trade_weight=0, certain=True)
    if face < enemy_health:
        return None
    return Result(face_damage=face, swings=swings, lethal=True, trade_score=trade)


def solve_attacks(
    attackers: list[Attacker],
    defenders: list[Defender],
    enemy_health: int,
    burst_damage: int = 0,
    face_weight: float = 1,
    trade_weight: float = TRADE_WEIGHT,
    hero_cost: float = 0.5,
    beam: int = 64,
) -> Result:
    """Best attack sequence, and whether it is lethal.

    Lethal is checked first and on its own terms: when the hero can be killed,
    nothing that dies on the way matters. Only if that fails does the search
    run again for board value.

    `burst_damage` is damage the caller has already committed to from outside
    the combat step -- a hero power, a burn spell. It counts towards lethal but
    never justifies a swing.
    """
    kill = lethal_attacks(attackers, defenders, enemy_health - burst_damage)
    if kill is not None:
        return kill

    face, trade, swings = _search(
        tuple(a for a in attackers if a.useful),
        tuple(d for d in defenders if d.alive),
        face_weight, trade_weight, hero_cost, beam,
    )
    return Result(face_damage=face, swings=swings, lethal=False, trade_score=trade)


def spares_heroes(card: Card | None) -> bool:
    """Printed as unable to hurt a hero, whatever its keywords say."""
    text = clean_card_text(card.text) if card and card.text else ""
    # "It can't attack heroes" is about another minion.
    return bool(re.search(r"(?<!It )can't attack heroes|instead of damaging heroes", text, re.I))


def to_attacker(minion: BoardMinion) -> Attacker:
    return Attacker(
        name=minion.card.name if minion.card else (minion.card_id or "minion"),
        attack=minion.attack,
        can_attack_face=minion.can_attack_face and not spares_heroes(minion.card),
        health=minion.health,
        divine_shield=minion.divine_shield or minion.immune,
        swings=minion.attacks_left,
        poisonous=minion.poisonous,
        lifesteal=minion.lifesteal,
        ident=minion.entity_id,
    )


_HARMLESS = re.compile(r"^(draw|add|shuffle|discover|get)\b[^.]*\.?$", re.I)


def risky_death(minion: BoardMinion) -> bool:
    """Could this minion's death spoil a kill? Yes, unless its text says not."""
    if not minion.deathrattle:
        return False
    text = clean_card_text(minion.card.text) if minion.card and minion.card.text else ""
    match = re.search(r"Deathrattle:\s*(.*)", text, re.I | re.S)
    # No printed text means another card gave it one.
    return match is None or not _HARMLESS.match(match[1].strip())


def to_defender(minion: BoardMinion) -> Defender:
    return Defender(
        name=minion.card.name if minion.card else (minion.card_id or "minion"),
        attack=minion.attack,
        health=minion.health,
        taunt=minion.taunt,
        divine_shield=minion.divine_shield,
        poisonous=minion.poisonous,
        reborn=minion.reborn,
        ident=minion.entity_id,
        lifesteal=minion.lifesteal,
        risky=risky_death(minion),
    )


def combatants(state: GameState, hero_attack: int | None = None) -> tuple[list[Attacker], list[Defender]]:
    """Both sides of this turn's combat as the search wants them."""
    me, them = state.local_player_id, state.opponent_player_id
    attackers = [to_attacker(m) for m in state.board(me) if m.can_attack and not m.dormant]
    if hero_attack is None:
        hero_attack = state.hero_attack(me)
    if hero_attack > 0:
        hero = state.hero(me)
        health, armor = state.hero_health(me)
        attackers.append(
            Attacker("Your hero", hero_attack, True, health=max(1, health + armor),
                     divine_shield=state.hero_immune(me), swings=state.hero_swings(me),
                     is_hero=True, ident=hero.entity_id if hero else 0)
        )
    # Asleep, stealthed and immune minions cannot be attacked and their Taunt
    # stops nothing.
    defenders = [to_defender(m) for m in state.board(them) if m.attackable]
    return attackers, defenders


def solve_state(
    state: GameState, hero_attack: int | None = None, burst_damage: int = 0
) -> Result:
    """Run the search against the live game state."""
    attackers, defenders = combatants(state, hero_attack)
    health, armor = state.hero_health(state.opponent_player_id)
    if state.hero_immune(state.opponent_player_id):
        attackers = [replace(a, can_attack_face=False) for a in attackers]
    return solve_attacks(attackers, defenders, health + armor, burst_damage)
