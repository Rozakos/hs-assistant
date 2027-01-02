"""An instant plan for the turn, worked out on this machine.

No network and no key: it tries the affordable combinations of cards, applies
the effects it can read with certainty, runs the combat search on the result
and scores the position left behind. A kill is only announced when every point
of damage in it is certain.

It does not understand every card. What it cannot judge it says so, instead of
guessing, and Claude can be asked for a second opinion.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, replace
from itertools import product

from . import effects
from .cards import Card, clean_card_text
from .gamestate import GameState, HandCard
from .matchup import Matchup
from .plan import Plan, Step
from .solver import (
    FACE_ID, Attacker, Defender, Result, combatants, lethal_attacks, solve_attacks,
    spares_heroes,
)

BUDGET = 0.06
"""Seconds before it settles for the best line found so far."""
CARD_WORTH = 2.2
"""What a card is worth kept in hand, in points of stats."""
FULL_CHECKS = 14


@dataclass(frozen=True)
class Play:
    """A card or hero power we could use."""

    hand: HandCard
    reading: effects.Reading
    kind: str
    """MINION | SPELL | WEAPON | HERO_POWER | LOCATION | HERO"""
    coin: bool = False

    @property
    def name(self) -> str:
        return self.hand.name

    @property
    def cost(self) -> int:
        return self.hand.cost

    def targeted(self) -> effects.Effect | None:
        for effect in self.reading.effects:
            if effect.kind in ("damage", "destroy") and effect.scope in effects.TARGETED:
                return effect
        return None


@dataclass
class Line:
    plays: tuple[Play, ...]
    targets: dict[int, int]
    """hand entity id -> target entity id (FACE_ID for the enemy hero)."""
    combat: Result
    score: float
    lethal: bool = False
    doubt: str = ""
    """What could still stop a kill that adds up."""


# Enemy minions that may shield, heal or wall their hero in reply.
_GUARD = re.compile(
    r"your hero (is|can|takes?)|can't take|only take|prevent|"
    r"(whenever|after)[^.]*(damage|attack|dies|heal)[^.]*"
    r"\b(armor|restore|summon|immune|your hero|health)\b",
    re.I,
)


class _Table:
    """Everything about the position that does not change while searching."""

    def __init__(self, state: GameState):
        self.state = state
        me, them = state.local_player_id, state.opponent_player_id
        self.attackers, self.defenders = combatants(state)
        self.immune = state.hero_immune(them)
        if self.immune:
            self.attackers = [replace(a, can_attack_face=False) for a in self.attackers]
        health, armor = state.hero_health(them)
        self.enemy_hp = health + armor
        self.my_health, self.my_armor = state.hero_health(me)
        self.mana = state.mana(me)[0]
        self.board = [m for m in state.board(me)]
        self.enemy_board = state.board(them)
        self.untouchable = {m.entity_id for m in self.enemy_board if m.elusive}
        self.room = max(0, 7 - len(self.board))
        self.spell_power = state.spell_power(me)
        hero = state.hero(me)
        self.hero_id = hero.entity_id if hero else 0
        # A new weapon gives no attack to a frozen hero or one that has swung.
        self.hero_done = hero is not None and (
            hero.int_tag("NUM_ATTACKS_THIS_TURN") > 0 or hero.int_tag("FROZEN") > 0
        )
        self.my_immune = state.hero_immune(me)
        guards = [m.card.name for m in self.enemy_board
                  if m.card and _GUARD.search(clean_card_text(m.card.text or ""))]
        secret = bool(state.secrets(them))
        self.doubt = "their secret" if secret else guards[0] if guards else ""
        weapon = state.weapon(me)
        self.weapon_attack = weapon.attack if weapon else 0
        # What hits us next turn if nothing changes, minion by minion.
        self.threat = {m.entity_id: m.attack for m in self.enemy_board
                       if not m.dormant and not m.frozen}
        their_weapon = state.weapon(them)
        self.weapon_threat = their_weapon.attack if their_weapon else 0
        self.my_hand = len(state.hand(me))

    def damage(self, effect: effects.Effect, play: Play) -> int:
        extra = self.spell_power if effect.spell_damage and play.kind == "SPELL" else 0
        return effect.amount + extra


# -- applying cards -----------------------------------------------------------


def _may_go_face(play: Play) -> bool:
    return play.hand.charge and not spares_heroes(play.hand.card)


def _weapon_swings(play: Play) -> int:
    windfury = play.hand.card is not None and "WINDFURY" in play.hand.card.mechanics
    return min(2, max(1, play.hand.health)) if windfury else 1


def _hit(defenders: list[Defender], ident: int, amount: int, destroy: bool = False) -> list[Defender]:
    out = []
    for d in defenders:
        if d.ident == ident:
            if destroy:
                d = replace(d, health=1, reborn=False, divine_shield=False) if d.reborn else replace(d, health=0)
            else:
                d = d.hit(amount)
        out.append(d)
    return out


def _hero_gain(effect: effects.Effect, play: Play) -> int:
    return max(0, play.hand.attack) if effect.amount < 0 else effect.amount


def _arm(table: _Table, attackers: list[Attacker], gain: int) -> list[Attacker]:
    """Attack for our hero this turn, if it can still swing."""
    if gain <= 0 or table.hero_done:
        return attackers
    if any(a.is_hero for a in attackers):
        return [replace(a, attack=a.attack + gain) if a.is_hero else a for a in attackers]
    return attackers + [
        Attacker("Your hero", gain, not table.immune, health=max(1, table.my_health + table.my_armor),
                 is_hero=True, divine_shield=table.my_immune, ident=table.hero_id)
    ]


def _apply(table: _Table, plays: tuple[Play, ...], targets: dict[int, int]):
    """Position after the cards, before the attacks."""
    attackers, defenders = list(table.attackers), list(table.defenders)
    # Stealthed enemies cannot be picked, but area damage still finds them.
    burn, armor, heal, draws = 0, 0, 0, 0
    for play in plays:
        for effect in play.reading.effects:
            if effect.kind == "armor":
                armor += effect.amount
            elif effect.kind == "heal":
                heal += effect.amount
            elif effect.kind == "draw":
                draws += effect.amount
            elif effect.kind == "hero_attack":
                attackers = _arm(table, attackers, _hero_gain(effect, play))
            elif effect.kind == "destroy":
                defenders = _hit(defenders, targets.get(play.hand.entity_id, 0), 0, destroy=True)
            elif effect.kind == "damage":
                amount = table.damage(effect, play)
                if effect.scope in effects.TARGETED:
                    target = targets.get(play.hand.entity_id, 0)
                    if target == FACE_ID:
                        burn += 0 if table.immune else amount
                    else:
                        defenders = _hit(defenders, target, amount)
                elif effect.scope == effects.ENEMY_HERO:
                    burn += 0 if table.immune else amount
                else:
                    defenders = [d.hit(amount) for d in defenders]
                    if effect.scope == effects.ALL_ENEMIES:
                        burn += 0 if table.immune else amount
                    if effect.scope == effects.ALL_MINIONS:
                        attackers = [
                            a if a.is_hero
                            else replace(a, divine_shield=False) if a.divine_shield
                            else replace(a, health=a.health - amount,
                                         swings=a.swings if a.health > amount else 0)
                            for a in attackers
                        ]
        if play.kind == "MINION" and (play.hand.charge or play.hand.rush):
            attackers.append(
                Attacker(play.name, play.hand.attack, _may_go_face(play) and not table.immune,
                         health=max(1, play.hand.health), ident=play.hand.entity_id)
            )
        if play.kind == "WEAPON" and not table.hero_done:
            rest = [a for a in attackers if not a.is_hero]
            bonus = sum(a.attack for a in attackers if a.is_hero) - table.weapon_attack
            attackers = rest + [
                Attacker("Your hero", play.hand.attack + max(0, bonus), not table.immune,
                         health=max(1, table.my_health + table.my_armor), is_hero=True,
                         divine_shield=table.my_immune, swings=_weapon_swings(play),
                         ident=table.hero_id)
            ]
    return attackers, [d for d in defenders if d.alive], burn, armor, heal, draws


def _target_choices(table: _Table, play: Play, want_face: bool) -> list[int]:
    effect = play.targeted()
    if effect is None:
        return [0]
    legal = set(play.hand.targets)
    choices: list[int] = []
    face_ok = effect.kind == "damage" and effect.scope == effects.ANY and not table.immune
    hero = table.state.hero(table.state.opponent_player_id)
    if face_ok and legal and hero is not None and hero.entity_id not in legal:
        face_ok = False
    minions = [
        d for d in table.defenders
        if (d.ident in legal if legal else d.ident not in table.untouchable)
    ]
    if want_face:
        if face_ok:
            choices.append(FACE_ID)
        return choices + [d.ident for d in minions if d.taunt]
    amount = table.damage(effect, play)

    def worth(d: Defender) -> float:
        if effect.kind == "destroy":
            return d.value
        if d.divine_shield:
            return 1
        return d.value - 0.3 * max(0, amount - d.health) if d.health <= amount else amount * 0.6

    best = sorted(minions, key=worth, reverse=True)[:3]
    choices += [d.ident for d in best]
    if face_ok:
        choices.append(FACE_ID)
    return choices


# -- scoring ------------------------------------------------------------------


def _body(attack: int, health: int, taunt: bool = False, shield: bool = False) -> float:
    if health <= 0:
        return 0.0
    return attack + health + (1.0 if taunt else 0) + (attack * 0.6 if shield else 0)


def _score(table: _Table, plays: tuple[Play, ...], after, combat: Result, clear_risk: tuple[float, int]) -> float:
    attackers, defenders, burn, armor, heal, draws = after
    lost, dead, chipped = set(), set(), {}
    for swing in combat.swings:
        if "trades" in swing.note:
            lost.add(swing.attacker_id)
        if swing.target_id != FACE_ID:
            if "kills it" in swing.note:
                dead.add(swing.target_id)
            elif "leaves" in swing.note:
                chipped[swing.target_id] = int(swing.note.split("leaves ")[1].split()[0])

    face = combat.face_damage + burn
    left = max(1, table.enemy_hp - face)
    face_value = 0.55 if left > 18 else 0.8 if left > 10 else 1.3
    score = face * face_value

    mine: list[tuple[int, int]] = []
    walls = 0
    for minion in table.board:
        swung = next((a for a in attackers if a.ident == minion.entity_id), None)
        health = swung.health if swung else minion.health
        if minion.entity_id in lost or health <= 0:
            continue
        score += _body(minion.attack, health, minion.taunt, minion.divine_shield)
        mine.append((minion.attack, health))
        if minion.taunt and not minion.dormant:
            walls += health
    used_mana = 0
    for play in plays:
        used_mana += play.cost
        if play.coin:
            score -= 1.4
            continue
        if play.kind != "HERO_POWER":
            score -= CARD_WORTH
        if play.kind == "MINION":
            if play.hand.entity_id not in lost:
                taunt = play.hand.card is not None and "TAUNT" in play.hand.card.mechanics
                shield = play.hand.card is not None and "DIVINE_SHIELD" in play.hand.card.mechanics
                score += _body(play.hand.attack, play.hand.health, taunt, shield)
                mine.append((play.hand.attack, play.hand.health))
                walls += play.hand.health if taunt else 0
            if play.hand.card is not None and (play.hand.card.text or ""):
                score += 1.0 + play.cost * 0.25  # its text is worth something
        elif play.kind == "WEAPON":
            score += play.hand.attack * max(0, play.hand.health - 1) * 0.8 - table.weapon_attack
        elif not play.reading.effects:
            score += 1.0 + play.cost * 1.5
        elif not play.reading.complete:
            score += 0.6 + play.cost * 0.4

    alive = [d for d in defenders if d.ident not in dead]
    for d in alive:
        score -= 1.12 * _body(d.attack, chipped.get(d.ident, d.health), d.taunt, d.divine_shield)

    # Do we live through their next turn?
    alive_ids = {d.ident for d in alive}
    reachable = {d.ident for d in table.defenders}
    incoming = table.weapon_threat + sum(
        attack for ident, attack in table.threat.items()
        if ident in alive_ids or ident not in reachable
    )
    armor_gain, healed = armor, min(heal, max(0, 30 - table.my_health))
    hp = table.my_health + table.my_armor + armor_gain + healed
    hits = sum(
        next((d.attack for d in defenders if d.ident == s.target_id), 0)
        for s in combat.swings if s.attacker_id == table.hero_id and s.target_id != FACE_ID
    )
    hp -= hits
    through = max(0, incoming - walls)
    if hp <= 0:
        return -999.0
    if through >= hp:
        score -= 30 + (through - hp)
    else:
        score -= through * (0.9 if hp <= 12 else 0.3)
    score += (armor_gain + healed) * (0.9 if hp <= 15 else 0.35)
    score += min(draws, max(0, 10 - table.my_hand)) * 2.6

    # Running into a board clear they probably hold.
    chance, amount = clear_risk
    if chance and len(mine) >= 3:
        score -= 0.45 * chance * sum(a + h for a, h in mine[1:] if h <= amount)

    # Floating mana is a lost turn, a little.
    return score + 0.35 * min(used_mana, table.mana)


# -- searching ----------------------------------------------------------------


def _collect(table: _Table) -> tuple[list[Play], Play | None, list[str]]:
    """What can be used, the Coin apart, and names we cannot judge."""
    plays, coin, unsure = [], None, []
    for hand in table.state.hand_cards(table.state.local_player_id):
        if hand.card is None:
            continue
        if hand.name == "The Coin":
            coin = Play(hand, effects.Reading(), "SPELL", coin=True)
            continue
        if hand.playable is False and hand.reason != REASON_MANA:
            continue
        if hand.cost > table.mana + 1:
            continue
        play = Play(hand, effects.read(hand.card), hand.card.card_type)
        known_target = play.targeted() is not None
        if play.kind == "SPELL" and not play.reading.effects and hand.needs_target:
            unsure.append(play.name)
            continue
        if known_target and not _target_choices(table, play, False) and play.kind == "SPELL":
            continue  # nothing to aim it at
        plays.append(play)

    power, cost, used = table.state.hero_power(table.state.local_player_id)
    if power is not None and not used and cost <= table.mana + (1 if coin else 0):
        entity_id = 0
        option = None
        for entity in table.state._entities_in("PLAY", table.state.local_player_id):
            if entity.card_type == "HERO_POWER":
                entity_id = entity.entity_id
                option = (table.state.options or {}).get(entity_id)
        if option is None or option.ok or option.error == "REQ_ENOUGH_MANA":
            hand = HandCard(entity_id, power, cost, 0, 0, 99,
                            targets=tuple(option.targets) if option else ())
            plays.append(Play(hand, effects.read(power), "HERO_POWER"))
    return plays, coin, unsure


REASON_MANA = "not enough mana"


def _subsets(plays: list[Play], mana: int, room: int, coin: Play | None):
    """Every affordable combination, as (plays, total cost)."""
    found: list[tuple[tuple[Play, ...], int]] = [((), 0)]
    limit = mana + (1 if coin else 0)
    for play in plays:
        for chosen, cost in list(found):
            if cost + play.cost > limit or len(found) >= 1500:
                continue
            if play.kind == "WEAPON" and any(p.kind == "WEAPON" for p in chosen):
                continue
            if play.kind == "MINION" and sum(p.kind == "MINION" for p in chosen) >= room:
                continue
            found.append((chosen + (play,), cost + play.cost))
    for chosen, cost in found:
        yield ((coin,) + chosen, cost) if cost > mana and coin else (chosen, cost)


def _reach(table: _Table, play: Play) -> int:
    """Most face damage this card could add, for ruling lines out quickly."""
    damage = sum(
        table.damage(e, play) for e in play.reading.effects
        if e.kind == "damage" and e.scope in (effects.ANY, effects.ENEMY_HERO, effects.ALL_ENEMIES)
    )
    if play.kind == "MINION" and _may_go_face(play):
        damage += play.hand.attack
    if play.kind == "WEAPON" and not table.hero_done:
        damage += play.hand.attack * _weapon_swings(play)
    if not table.hero_done:
        swings = max([a.swings for a in table.attackers if a.is_hero], default=1)
        damage += swings * sum(_hero_gain(e, play) for e in play.reading.effects if e.kind == "hero_attack")
    return damage


def _find_lethal(table: _Table, plays: list[Play], coin: Play | None, deadline: float) -> Line | None:
    if table.immune:
        return None
    board = sum(a.attack * a.swings for a in table.attackers if a.can_attack_face)
    # Only cards that add damage or remove a Taunt can matter here.
    walls = any(d.taunt for d in table.defenders)
    useful = [
        p for p in plays
        if _reach(table, p) > 0
        or (walls and (p.targeted() is not None
                       or any(e.scope in effects.AREA for e in p.reading.effects)
                       or (p.kind == "MINION" and p.hand.rush)))
    ]
    if board + sum(_reach(table, p) for p in useful) < table.enemy_hp:
        return None
    reborn = {d.ident for d in table.defenders if d.reborn}
    lines = sorted(_subsets(useful, table.mana, table.room, coin), key=lambda x: (len(x[0]), x[1]))
    for chosen, _cost in lines:
        if board + sum(_reach(table, p) for p in chosen) < table.enemy_hp:
            continue
        if time.perf_counter() > deadline:
            return None
        ids = [p.hand.entity_id for p in chosen]
        options = [_target_choices(table, p, True) or [0] for p in chosen]
        for combo in product(*options):
            targets = dict(zip(ids, combo))
            attackers, defenders, burn, *_ = _apply(table, chosen, targets)
            left = {d.ident for d in defenders if d.reborn or d.ident not in reborn}
            if any(d.risky and d.ident not in left for d in table.defenders):
                continue  # a card would set off a Deathrattle we cannot vouch for
            if burn >= table.enemy_hp:
                return Line(chosen, targets, Result(0, ()), 999.0, not table.doubt, table.doubt)
            combat = lethal_attacks(attackers, defenders, table.enemy_hp - burn)
            if combat is not None:
                return Line(chosen, targets, combat, 999.0, not table.doubt, table.doubt)
    return None


def _quick_value(table: _Table, chosen: tuple[Play, ...]) -> float:
    value = 0.0
    for play in chosen:
        if play.coin:
            value -= 1.4
            continue
        value += play.cost * 1.6 - (0 if play.kind == "HERO_POWER" else 0.8)
        if play.targeted() is not None or any(e.scope in effects.AREA for e in play.reading.effects):
            value += 2 if table.defenders else -4
        if play.kind == "MINION":
            value += (play.hand.attack + play.hand.health) * 0.4
    return value


def _find_best(table: _Table, plays: list[Play], coin: Play | None, risk, deadline: float) -> Line:
    ranked = sorted(
        _subsets(plays, table.mana, table.room, coin),
        key=lambda x: _quick_value(table, x[0]), reverse=True,
    )
    # Doing nothing is always on the table, so a bad line can lose to it.
    candidates = ranked[:FULL_CHECKS] + [((), 0)]
    best: Line | None = None
    for chosen, _cost in candidates:
        ids = [p.hand.entity_id for p in chosen]
        options = [_target_choices(table, p, False) or [0] for p in chosen]
        for combo in list(product(*options))[:18]:
            if best is not None and time.perf_counter() > deadline:
                return best
            targets = dict(zip(ids, combo))
            after = _apply(table, chosen, targets)
            combat = solve_attacks(
                after[0], after[1], 10_000,
                face_weight=0.6 if table.enemy_hp > 18 else 0.9 if table.enemy_hp > 10 else 1.4,
                trade_weight=1.1,
                hero_cost=0.9 if table.my_health <= 12 else 0.35,
                beam=36,
            )
            score = _score(table, chosen, after, combat, risk)
            if best is None or score > best.score:
                best = Line(chosen, targets, combat, score)
    return best


# -- writing it down ----------------------------------------------------------

_ORDINAL = {1: "1st", 2: "2nd", 3: "3rd", 4: "4th", 5: "5th", 6: "6th", 7: "7th"}


def _names(table: _Table) -> tuple[dict[int, str], dict[int, str]]:
    """Names by entity, and where it stands when a name appears twice."""
    names, spots = {FACE_ID: "face"}, {}
    for board in (table.board, table.enemy_board):
        labels = [m.card.name if m.card else m.card_id for m in board]
        for i, (minion, label) in enumerate(zip(board, labels), start=1):
            names[minion.entity_id] = label
            if labels.count(label) > 1:
                spots[minion.entity_id] = f"{_ORDINAL.get(i, i)} from left"
    return names, spots


def _write(table: _Table, line: Line, unsure: list[str], matchup: Matchup | None) -> Plan:
    names, spots = _names(table)
    first, attack_now, later = [], [], []
    actors = {}  # step -> (who acts, on whom), by entity
    for play in line.plays:
        target = line.targets.get(play.hand.entity_id, 0)
        note = f"{play.cost} mana"
        effect = play.targeted()
        if play.coin:
            note = "+1 mana this turn"
        elif effect is not None and target:
            amount = table.damage(effect, play)
            note = "destroys it" if effect.kind == "destroy" else f"{amount} dmg"
            if target in spots:
                note += f", {spots[target]}"
        elif play.hand.needs_target and play.kind == "MINION":
            note = "pick its target"
        step = Step(
            action="hero_power" if play.kind == "HERO_POWER"
            else "equip" if play.kind == "WEAPON" else "play",
            card=play.name, target=names.get(target, "") if effect and target else "", note=note,
        )
        actors[id(step)] = play.hand.entity_id, target or None
        early = (
            play.coin or effect is not None or play.kind == "WEAPON"
            or play.hand.rush or play.hand.charge
            or any(e.kind in ("damage", "draw", "hero_attack") for e in play.reading.effects)
            or (play.kind == "SPELL")
        )
        (first if early else later).append((0 if play.coin else 1, step))

    for swing in line.combat.swings:
        note = swing.note
        for ident, whose in ((swing.attacker_id, "yours"), (swing.target_id, "theirs")):
            if ident in spots:
                note += f"; {whose} {spots[ident]}"
        attack_now.append(Step("attack", swing.attacker, swing.target, note))
        actors[id(attack_now[-1])] = swing.attacker_id, swing.target_id

    steps = [s for _k, s in sorted(first, key=lambda x: x[0])] + attack_now + [s for _k, s in later]
    spent = sum(p.cost for p in line.plays if not p.coin)
    face = line.combat.face_damage

    if line.lethal:
        summary = "LETHAL: kill them this turn"
    elif line.doubt:
        summary = f"Enough damage to win, unless {line.doubt} stops it"
    elif not steps:
        steps = [Step("end_turn", note="hold your cards")]
        summary = "Nothing here I am sure of" if unsure else "Nothing worth doing, end the turn"
    else:
        available = table.mana + any(p.coin for p in line.plays)
        parts = [f"use {spent} of {available} mana"] if available else []
        if face > 0:
            parts.append(f"{face} to face")
        kills = sum("kills it" in s.note for s in line.combat.swings)
        if kills:
            parts.append(f"{kills} trade" + ("s" if kills > 1 else ""))
        summary = ", ".join(parts).capitalize() or "Small turn"
    if unsure and not line.lethal and not line.doubt:
        summary += ". Judge yourself: " + ", ".join(dict.fromkeys(unsure[:3]))

    watch = []
    if len(table.state.secrets(table.state.opponent_player_id)):
        watch.append("their secret")
    if matchup is not None and not line.lethal:
        watch += [f"{e.card.name} {round(e.chance * 100)}%" for e in matchup.likely
                  if e.danger and e.chance >= 0.12][:3]
    plan = Plan(summary=summary, steps=steps, watch_for=watch, mana_spent=spent,
                for_turn=table.state.turn, source="local", lethal=line.lethal)
    source, target = actors.get(id(steps[0]), (0, None))
    if target == FACE_ID:
        target = next((e.entity_id for e in table.state._entities_in("PLAY", table.state.opponent_player_id)
                       if e.card_type == "HERO"), None)
    plan._first = source, target
    return plan


# -- mulligan -----------------------------------------------------------------


def _mulligan_table(state: GameState, my_deck, store) -> dict:
    """card name -> [times kept, wins], for our deck type or our Arena class."""
    if store is None:
        return {}
    kind = state.game_kind
    if kind == "arena":
        return (store.get("arena", state.hero_class(state.local_player_id)) or {}).get("mulligan", {})
    data = store.get(kind) or {}
    lists = data.get("classes", {}).get(state.hero_class(state.local_player_id), [])
    if my_deck is None or not lists:
        return {}
    mine = {my_deck.cards[c].name: n for c, n in my_deck.counts.items() if c in my_deck.cards}
    size = sum(mine.values()) or 1

    def overlap(entry) -> int:
        return sum(min(n, entry[2].get(name, 0)) for name, n in mine.items())

    closest = max(lists, key=overlap)
    if overlap(closest) / size < 0.6:
        return {}
    sides = data.get("mulligan", {}).get(closest[0], {})
    return sides.get("coin" if len(state.mulligan_hand()) >= 4 else "play") or next(iter(sides.values()), {})


def mulligan_plan(state: GameState, my_deck=None, store=None) -> Plan | None:
    offered = state.mulligan_hand()
    if not offered or any(c is None for c in offered):
        return None
    table = _mulligan_table(state, my_deck, store)
    kept = sum(k for k, _w in table.values())
    average = sum(w for _k, w in table.values()) / kept if kept else 0
    going_second = len(offered) >= 4

    steps, seen, keeps, measured = [], set(), 0, 0
    for card in offered:
        cost = card.cost if card.cost is not None else 9
        sample = table.get(card.name)
        if sample and sample[0] >= 100:
            measured += 1
            rate = sample[1] / sample[0]
            keep = rate >= average + (0.0 if cost <= 3 else 0.01)
            note = f"{rate * 100:.0f}% wins with it, usual {average * 100:.0f}%"
        else:
            keep = cost <= (3 if going_second else 2)
            note = "cheap, early play" if keep else "too slow to keep"
        if keep and card.name in seen and cost > 2:
            keep, note = False, "one copy is enough"
        seen.add(card.name)
        keeps += keep
        steps.append(Step("keep" if keep else "toss", card.name, "", note))
    basis = (
        "from real games" if measured == len(offered)
        else "partly from real games" if measured else "by cost only"
    )
    return Plan(summary=f"Keep {keeps} of {len(offered)} ({basis})", steps=steps,
                for_turn=state.turn, source="local")


# -- entry point --------------------------------------------------------------


def quick_plan(state: GameState, matchup: Matchup | None = None, my_deck=None, store=None) -> Plan | None:
    """The best line this module can prove, or None when it is not our move."""
    if not state.in_game or state.game_over or state.local_player_id is None:
        return None
    if state.in_mulligan:
        return mulligan_plan(state, my_deck, store)
    if not state.is_local_turn():
        return None

    started = time.perf_counter()
    table = _Table(state)
    if table.enemy_hp <= 0:
        return None
    plays, coin, unsure = _collect(table)
    for entity in state._entities_in("PLAY", state.local_player_id):
        if entity.card_type == "LOCATION" and entity.int_tag("EXHAUSTED") == 0:
            card = state.card_for(entity)
            if card is not None:
                unsure.append(card.name)

    line = _find_lethal(table, plays, coin, started + BUDGET / 2)
    if line is None:
        risk = (0.0, 0)
        for entry in (matchup.likely if matchup else []):
            if entry.danger == "clear" and entry.chance > risk[0]:
                amount = max((e.amount for e in effects.read(entry.card).effects
                              if e.scope in effects.AREA), default=5)
                risk = (entry.chance, amount)
        line = _find_best(table, plays, coin, risk, started + BUDGET)
    return _write(table, line, unsure, matchup)
