"""Exact search over this turn's attacks.

Everything here is deterministic. The point is not to be clever -- it is to
stop *guessing* about the two things that have actually lost games in this
project:

  1. **False lethal.** A lethal was called on the basis that one enemy minion
     showed [Taunt], while a friendly Scaled Lancer was giving the opponent's
     whole board Taunt. Every attack got walled. Enumeration cannot make that
     mistake: a Taunt is either alive in the search state or it is not.
  2. **Rush sent to face.** Three freshly-summoned Rush Raptors were pointed at
     the enemy hero. An illegal move is simply not in the action space here.

The search is a DFS over "which attacker hits what", memoised on the defending
board. Boards cap at seven a side, so the state space is small enough to solve
exactly -- no heuristics, no sampling, no cutoff.

Two objectives, because a turn has two shapes. Lethal is all-or-nothing, so it
maximises face damage and ignores what dies getting there. Every other turn is
about the board, so it maximises trade value with only a mild pull towards the
face. `solve_attacks` runs the first and falls back to the second, which is the
order a player actually thinks in.

Scope is deliberately one turn and attacks only. Spells and battlecries are not
modelled; the caller passes any extra reach it already knows about as
`burst_damage`. That keeps this module honest -- it never claims a lethal it
cannot show the clicks for.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import lru_cache

from .gamestate import BoardMinion, GameState

FACE = "face"

TRADE_WEIGHT = 2
"""How much a point of stats is worth against a point of face damage when no
lethal exists. Two means a clean 3/3-for-nothing trade outweighs six to the
face, which is roughly right while both players still have a deck."""


@dataclass(frozen=True)
class Attacker:
    name: str
    attack: int
    can_attack_face: bool
    """False for a Rush minion on the turn it landed. Not the same as being
    unable to attack at all -- it can still trade."""
    health: int = 1
    divine_shield: bool = False

    @property
    def useful(self) -> bool:
        return self.attack > 0

    @property
    def value(self) -> int:
        return self.attack + self.health

    def survives(self, incoming: int) -> bool:
        return self.divine_shield or incoming < self.health


@dataclass(frozen=True)
class Defender:
    name: str
    attack: int
    health: int
    taunt: bool
    divine_shield: bool

    @property
    def alive(self) -> bool:
        return self.health > 0

    @property
    def value(self) -> int:
        return self.attack + self.health

    def hit(self, damage: int) -> "Defender":
        """Apply damage, honouring Divine Shield.

        A shield absorbs the whole hit regardless of size, so a 10-attack
        minion into a shielded 1/1 accomplishes nothing but popping it.
        """
        if self.divine_shield:
            return replace(self, divine_shield=False)
        return replace(self, health=self.health - damage)


@dataclass(frozen=True)
class Swing:
    attacker: str
    target: str
    note: str = ""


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


def _search(
    attackers: tuple[Attacker, ...],
    defenders: tuple[Defender, ...],
    face_weight: int,
    trade_weight: int,
) -> tuple[int, int, tuple[Swing, ...]]:
    """Maximise `face_weight * face + trade_weight * trade`.

    Taunt is checked *at the moment of each attack*, not up front, so killing
    the last Taunt mid-sequence correctly opens the face for the attackers that
    have not swung yet. That ordering is the whole reason this is a search and
    not a sum.

    Returns (face_damage, trade_score, swings) for the winning branch.
    """

    @lru_cache(maxsize=None)
    def best(index: int, board: tuple[Defender, ...]) -> tuple[int, int, int, tuple[Swing, ...]]:
        if index >= len(attackers):
            return 0, 0, 0, ()

        attacker = attackers[index]
        # Skipping is always legal, and is the right move for a 0-attack minion
        # or a body worth more alive than the trade it can make.
        best_score, best_face, best_trade, best_swings = best(index + 1, board)

        if attacker.useful:
            if attacker.can_attack_face and not _taunts_alive(board):
                _, face, trade, swings = best(index + 1, board)
                face += attacker.attack
                score = face_weight * face + trade_weight * trade
                if score > best_score:
                    best_score, best_face, best_trade = score, face, trade
                    best_swings = (
                        Swing(attacker.name, FACE, f"{attacker.attack} dmg"),
                    ) + swings

            for i, defender in enumerate(board):
                if not defender.alive:
                    continue
                after = defender.hit(attacker.attack)
                killed = not after.alive
                survives = attacker.survives(defender.attack)

                delta = (defender.value if killed else 0)
                if not survives:
                    delta -= attacker.value

                note = (
                    "pops Divine Shield" if defender.divine_shield
                    else "kills it" if killed
                    else f"leaves {after.health} hp"
                )
                if killed and survives:
                    note += ", survives"
                elif not survives:
                    note += ", trades"

                new_board = board[:i] + (after,) + board[i + 1:]
                _, face, trade, swings = best(index + 1, new_board)
                trade += delta
                score = face_weight * face + trade_weight * trade
                if score > best_score:
                    best_score, best_face, best_trade = score, face, trade
                    best_swings = (Swing(attacker.name, defender.name, note),) + swings

        return best_score, best_face, best_trade, best_swings

    _, face, trade, swings = best(0, defenders)
    best.cache_clear()
    return face, trade, swings


def solve_attacks(
    attackers: list[Attacker],
    defenders: list[Defender],
    enemy_health: int,
    burst_damage: int = 0,
) -> Result:
    """Best attack sequence, and whether it is lethal.

    Lethal is checked first and on its own terms: when the hero can be killed,
    nothing that dies on the way matters. Only if that fails does the search run
    again for board value.

    `burst_damage` is damage the caller has already committed to from outside
    the combat step -- a hero power, a burn spell. It counts towards lethal but
    never justifies a swing, so the returned clicks stay exactly what the search
    proved.
    """
    attackers, defenders = tuple(attackers), tuple(defenders)

    face, trade, swings = _search(attackers, defenders, face_weight=1, trade_weight=0)
    if face + burst_damage >= enemy_health:
        return Result(face_damage=face, swings=swings, lethal=True, trade_score=trade)

    face, trade, swings = _search(
        attackers, defenders, face_weight=1, trade_weight=TRADE_WEIGHT
    )
    return Result(face_damage=face, swings=swings, lethal=False, trade_score=trade)


def _to_attacker(minion: BoardMinion) -> Attacker:
    return Attacker(
        name=minion.card.name if minion.card else (minion.card_id or "minion"),
        attack=minion.attack,
        can_attack_face=minion.can_attack_face,
        health=minion.health,
        divine_shield=minion.divine_shield,
    )


def _to_defender(minion: BoardMinion) -> Defender:
    return Defender(
        name=minion.card.name if minion.card else (minion.card_id or "minion"),
        attack=minion.attack,
        health=minion.health,
        taunt=minion.taunt,
        divine_shield=minion.divine_shield,
    )


def solve_state(
    state: GameState,
    hero_attack: int = 0,
    burst_damage: int = 0,
) -> Result:
    """Run the search against the live game state.

    `hero_attack` is passed in rather than read off the state because weapons
    are not tracked yet -- see the note in snapshot.py. Passing 0 simply omits
    the hero from the search, which errs towards *not* claiming a lethal.
    """
    me, them = state.local_player_id, state.opponent_player_id

    attackers = [
        _to_attacker(m) for m in state.board(me) if m.can_attack and not m.dormant
    ]
    if hero_attack > 0:
        # The hero is never Rush-restricted; if it can swing at all it can go
        # face. Health is left at the default because the hero trading with a
        # minion is a decision the player makes, not one worth searching.
        attackers.append(Attacker("Hero", hero_attack, can_attack_face=True))

    # Dormant minions are on the board but not in play: they cannot be attacked
    # and their Taunt walls nothing. Leaving them in would both invent illegal
    # targets and hide lethals behind a Taunt that does not exist.
    defenders = [_to_defender(m) for m in state.board(them) if m.attackable]
    health, armor = state.hero_health(them)

    return solve_attacks(attackers, defenders, health + armor, burst_damage)
