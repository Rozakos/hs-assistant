"""Card definitions for the simulator.

A card is data plus optional hooks. Most cards are pure data -- stats and
keywords -- and the ones that do something get a small function. That split is
what keeps the set maintainable: adding a vanilla minion is one line, and only
the genuinely weird cards cost real effort.

The pool is deliberately small. Training does not need 35,000 cards, it needs
the ~60 that actually appear in the matchup being learned. Everything here is
the Void Demon Hunter package plus enough neutral filler to make a game.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

MINION = "MINION"
SPELL = "SPELL"
WEAPON = "WEAPON"

# Hook signature: fn(game, player, target) -> None
Hook = Callable[..., None]


@dataclass(frozen=True)
class CardDef:
    name: str
    cost: int
    kind: str = MINION
    attack: int = 0
    health: int = 0
    durability: int = 0

    taunt: bool = False
    rush: bool = False
    charge: bool = False
    divine_shield: bool = False
    lifesteal: bool = False
    windfury: bool = False
    dormant: int = 0
    """Turns asleep after being summoned. Dormant minions cannot attack, be
    attacked, or be targeted, and their Taunt walls nothing."""

    battlecry: Hook | None = None
    deathrattle: Hook | None = None
    spell: Hook | None = None
    needs_target: bool = False
    targets_minion: bool = False
    """True when the target must be a minion -- a spell like Void Blast has no
    legal play into an empty board, and the action enumerator must know that."""

    @property
    def is_minion(self) -> bool:
        return self.kind == MINION


# --- effect primitives ------------------------------------------------------
#
# Written as small factories so card definitions stay declarative. Anything a
# card does that is not covered here needs a real function, which is the honest
# signal that the card is genuinely complex.


def damage(amount: int) -> Hook:
    def apply(game, player, target):
        game.damage(target, amount, source_player=player)
    return apply


def damage_face(amount: int) -> Hook:
    def apply(game, player, target=None):
        game.damage(game.opponent_of(player).hero, amount, source_player=player)
    return apply


def draw(count: int) -> Hook:
    def apply(game, player, target=None):
        for _ in range(count):
            game.draw(player)
    return apply


def summon(name: str, count: int = 1) -> Hook:
    def apply(game, player, target=None):
        for _ in range(count):
            game.summon(player, CARDS[name])
    return apply


def summon_random(*names: str) -> Hook:
    def apply(game, player, target=None):
        game.summon(player, CARDS[game.rng.choice(names)])
    return apply


def summon_for_opponent(name: str, count: int = 1) -> Hook:
    def apply(game, player, target=None):
        for _ in range(count):
            game.summon(game.opponent_of(player), CARDS[name])
    return apply


def gain_armor(amount: int) -> Hook:
    def apply(game, player, target=None):
        player.armor += amount
    return apply


def heal_hero(amount: int) -> Hook:
    def apply(game, player, target=None):
        game.heal(player.hero, amount)
    return apply


def damage_all_minions(amount: int) -> Hook:
    def apply(game, player, target=None):
        for side in game.players:
            for minion in list(side.board):
                if not minion.dormant:
                    game.damage(minion, amount, source_player=player)
    return apply


def sequence(*hooks: Hook) -> Hook:
    def apply(game, player, target=None):
        for hook in hooks:
            hook(game, player, target)
    return apply


def delayed(hook: Hook) -> Hook:
    """'At the start of your next turn, ...'

    Queues onto the player rather than firing now. Sigils are a third of this
    deck and resolving them immediately makes it a materially different game --
    a Sigil is a turn of tempo given up for a bigger effect later.
    """
    def apply(game, player, target=None):
        player.start_of_turn.append(hook)
    return apply


def add_to_hand(name: str, count: int = 1) -> Hook:
    def apply(game, player, target=None):
        for _ in range(count):
            if len(player.hand) < 10:
                player.hand.append(CARDS[name])
    return apply


def discover(*names: str) -> Hook:
    """Discover, approximated as a uniform pick from the listed cards.

    The real mechanic shows three options and the player chooses. Modelling
    that properly means the choice has to enter the action space, which roughly
    triples the branching factor at every Discover. A uniform draw keeps the
    *distribution* of what you end up holding right, which is what the value
    function actually learns from, and costs nothing.
    """
    def apply(game, player, target=None):
        if len(player.hand) < 10:
            player.hand.append(CARDS[game.rng.choice(names)])
    return apply


def damage_all_enemies(amount: int) -> Hook:
    def apply(game, player, target=None):
        enemy = game.opponent_of(player)
        for minion in list(enemy.board):
            if not minion.dormant:
                game.damage(minion, amount, source_player=player)
        game.damage(enemy.hero, amount, source_player=player)
        game.resolve_deaths()
    return apply


def nothing() -> Hook:
    """A card whose real effect the engine cannot express.

    Used where the alternative is a wrong guess. It still costs its mana and
    still occupies a card slot, so the deck's curve and card economy stay
    honest even though the effect is missing.
    """
    def apply(game, player, target=None):
        return
    return apply


def damage_split(total: int) -> Hook:
    """N damage dealt one point at a time to random enemy characters."""
    def apply(game, player, target=None):
        enemy = game.opponent_of(player)
        for _ in range(total):
            pool = [m for m in enemy.board if not m.dormant] + [enemy.hero]
            if not pool:
                return
            game.damage(game.rng.choice(pool), 1, source_player=player)
            game.resolve_deaths()
    return apply


def _register(*defs: CardDef) -> dict[str, CardDef]:
    return {d.name: d for d in defs}


# --- the pool ---------------------------------------------------------------

CARDS: dict[str, CardDef] = {}

CARDS.update(_register(
    # Tokens -------------------------------------------------------------
    CardDef("Silithid Grub", 1, attack=2, health=1, rush=True),
    CardDef("Ravenous Raptor", 1, attack=2, health=1, rush=True),
    CardDef("Naga Monstrosity", 3, attack=3, health=3, taunt=True),
    CardDef("Argus Demon", 1, attack=3, health=1),
    CardDef("Void Demon", 1, attack=2, health=1),

    # Void Soul is a 1-mana SPELL, not a body: "Summon a random 1-Cost Demon.
    # Improve your future Void Souls." The scaling half is not modelled.
    CardDef("Void Soul", 1, kind=SPELL, spell=summon_random("Void Demon", "Argus Demon")),

    # Dreadseeds ---------------------------------------------------------
    CardDef("Hound Dreadseed", 2, attack=4, health=4, dormant=2),
    CardDef("Crow Dreadseed", 1, attack=3, health=3, dormant=1),
    CardDef("Serpent Dreadseed", 3, attack=5, health=5, taunt=True,
            lifesteal=True, dormant=3),

    # Demon Hunter -------------------------------------------------------
    CardDef("Gorishi Stinger", 1, kind=SPELL, spell=sequence(
        damage(2), summon("Silithid Grub")),
        needs_target=True, targets_minion=True),
    CardDef("Void Blast", 2, kind=SPELL, spell=damage(3),
            needs_target=True, targets_minion=True),
    CardDef("Broxigar's Last Stand", 2, kind=SPELL,
            spell=sequence(damage_all_minions(1), draw(1))),
    CardDef("Grim Harvest", 2, kind=SPELL, spell=sequence(
        draw(1),
        summon_random("Hound Dreadseed", "Crow Dreadseed", "Serpent Dreadseed"))),
    CardDef("Press the Advantage", 2, kind=SPELL,
            spell=sequence(damage(1), draw(1), gain_armor(1)),
            needs_target=True),
    CardDef("Eye Beam", 3, kind=SPELL,
            spell=sequence(damage(3), heal_hero(3)),
            needs_target=True, targets_minion=True),
    CardDef("Sigil of the Seas", 1, kind=SPELL,
            spell=delayed(summon("Naga Monstrosity"))),
    CardDef("Sigil of Cinder", 2, kind=SPELL, spell=delayed(damage_split(6))),
    CardDef("Infestation", 2, kind=SPELL, spell=add_to_hand("Gorishi Stinger", 2)),
    CardDef("First Portal to Argus", 0, kind=SPELL,
            spell=summon_for_opponent("Argus Demon")),
    CardDef("Illidari Studies", 1, kind=SPELL, spell=discover(
        "Horn of Feasting", "Doomsday Prepper", "Vicious Voidscale")),
    CardDef("Hive Map", 1, kind=SPELL, spell=discover(
        "Void Blast", "Eye Beam", "Gorishi Stinger", "Flash Flood")),
    CardDef("Vicious Voidscale", 3, attack=3, health=4, taunt=True,
            battlecry=summon("Void Soul"), deathrattle=summon("Void Soul")),
    CardDef("Horn of Feasting", 4, kind=SPELL, spell=summon("Ravenous Raptor", 3)),
    CardDef("Ravenous Felhunter", 5, attack=5, health=3),
    CardDef("Doomsday Prepper", 5, attack=5, health=4),
    CardDef("Flash Flood", 5, kind=SPELL, spell=damage(5),
            needs_target=True, targets_minion=True),
    CardDef("Axe of Cenarius", 3, kind=WEAPON, attack=3, durability=2,
            lifesteal=True),
    CardDef("Stardust Scythe", 4, kind=WEAPON, attack=3, durability=3),

    # --- Face Hunter -----------------------------------------------------
    #
    # The real list from HSReplay -- the most-played deck on ladder. Stats and
    # costs are the printed ones; several effects are approximations, each
    # noted. The rule followed here: keep cost, stats and card economy exact,
    # approximate only the effect, and use nothing() rather than guess.
    CardDef("Hyena", 1, attack=1, health=1, rush=True),
    CardDef("Underbelly Rat", 1, attack=2, health=1, deathrattle=draw(1)),
    CardDef("Wild Beast", 5, attack=5, health=5),
    CardDef("Rock", 1, kind=SPELL, spell=damage(3),
            needs_target=True, targets_minion=True),

    CardDef("Reinforcement Rallier", 1, attack=2, health=2),
    CardDef("Rockskipper", 2, attack=1, health=3,
            battlecry=add_to_hand("Rock")),
    CardDef("Sizzling Cinder", 1, attack=2, health=1,
            deathrattle=damage_split(2)),
    CardDef("Arcane Shot", 1, kind=SPELL, spell=damage(2), needs_target=True),
    CardDef("Wound Prey", 1, kind=SPELL,
            spell=sequence(damage(1), summon("Hyena")), needs_target=True),
    # Discover-from-deck; a draw keeps the card economy right.
    CardDef("Tracking", 1, kind=SPELL, spell=draw(1)),
    # Deathrattle draw is dropped -- weapons have no deathrattle in the engine.
    CardDef("Smuggled Shovel", 1, kind=WEAPON, attack=1, durability=2),
    # Really a Location; modelled as the body it makes.
    CardDef("Underbelly Network", 2, kind=SPELL, spell=summon("Underbelly Rat")),
    # Shuffles two copies of itself back in -- not modelled, so this is a floor.
    CardDef("Beast Tripwire", 4, kind=SPELL, spell=summon("Wild Beast")),
    CardDef("Arcane Tripwire", 3, kind=SPELL, spell=damage_split(5)),
    # Upgrades future Animal Companions, which this deck does not run here.
    CardDef("Tame Pet", 1, kind=SPELL, spell=nothing()),
    # Replays every 1-Cost card played this game; approximated by its usual
    # effect, a chunk of split damage.
    CardDef("Confront the Tol'vir", 5, kind=SPELL, spell=damage_split(4)),
    CardDef("Quel'dorei Fletcher", 1, attack=1, health=3),
    CardDef("Niri of the Crater", 3, attack=2, health=5),
    CardDef("Ranger Captain Alleria", 3, attack=2, health=4, battlecry=draw(1)),
    CardDef("Ranger Initiate Vereesa", 3, attack=2, health=4, battlecry=draw(1)),
    CardDef("Ranger General Sylvanas", 3, attack=2, health=4,
            battlecry=damage_all_enemies(2)),

    # Neutral filler ------------------------------------------------------
    CardDef("Wolf Rider", 3, attack=3, health=1, charge=True),
    CardDef("Stone Guard", 4, attack=2, health=6, taunt=True),
    CardDef("Shielded Scout", 3, attack=3, health=3, divine_shield=True),
))


HERO_POWERS = {
    "DEMONHUNTER": CardDef("Demon Claws", 1, kind=SPELL),
    "HUNTER": CardDef("Steady Shot", 2, kind=SPELL, spell=damage_face(2)),
}


VOID_DEMON_HUNTER = [
    # The real list, read from Decks.log via the deckstring. 29/30 cards are
    # implemented; Broxigar (Start of Game: disappear, kill four Demons to
    # return) needs engine features nothing else in the deck uses, so its slot
    # is a second Hive Map. Everything else is the deck as actually played.
    "Axe of Cenarius",
    "Broxigar's Last Stand", "Broxigar's Last Stand",
    "First Portal to Argus",
    "Grim Harvest", "Grim Harvest",
    "Hive Map", "Hive Map",
    "Horn of Feasting", "Horn of Feasting",
    "Illidari Studies", "Illidari Studies",
    "Infestation", "Infestation",
    "Press the Advantage", "Press the Advantage",
    "Ravenous Felhunter", "Ravenous Felhunter",
    "Sigil of Cinder", "Sigil of Cinder",
    "Sigil of the Seas", "Sigil of the Seas",
    "Stardust Scythe", "Stardust Scythe",
    "Vicious Voidscale", "Vicious Voidscale",
    "Void Blast", "Void Blast",
    "Void Soul", "Void Soul",
]

LEGACY_VOID_DEMON_HUNTER = [
    "Gorishi Stinger", "Gorishi Stinger",
    "Sigil of the Seas", "Sigil of the Seas",
    "Void Blast", "Void Blast",
    "Broxigar's Last Stand", "Broxigar's Last Stand",
    "Grim Harvest", "Grim Harvest",
    "Press the Advantage", "Press the Advantage",
    "Eye Beam", "Eye Beam",
    "Vicious Voidscale", "Vicious Voidscale",
    "Axe of Cenarius", "Axe of Cenarius",
    "Hound Dreadseed", "Hound Dreadseed",
    "Horn of Feasting", "Horn of Feasting",
    "Stardust Scythe", "Stardust Scythe",
    "Serpent Dreadseed", "Serpent Dreadseed",
    "Ravenous Felhunter", "Ravenous Felhunter",
    "Doomsday Prepper", "Doomsday Prepper",
]

FACE_HUNTER = [
    # The real list from HSReplay: 25,095 games at 61.9% -- the most-played
    # deck on ladder, and the one this tracker keeps losing to.
    "Wound Prey", "Wound Prey",
    "Niri of the Crater",
    "Tame Pet", "Tame Pet",
    "Smuggled Shovel", "Smuggled Shovel",
    "Rockskipper", "Rockskipper",
    "Ranger Captain Alleria",
    "Tracking", "Tracking",
    "Arcane Shot", "Arcane Shot",
    "Beast Tripwire", "Beast Tripwire",
    "Reinforcement Rallier", "Reinforcement Rallier",
    "Underbelly Network", "Underbelly Network",
    "Arcane Tripwire", "Arcane Tripwire",
    "Confront the Tol'vir", "Confront the Tol'vir",
    "Ranger Initiate Vereesa",
    "Sizzling Cinder", "Sizzling Cinder",
    "Quel'dorei Fletcher", "Quel'dorei Fletcher",
    "Ranger General Sylvanas",
]

LEGACY_FACE_HUNTER = [
    "Arcane Shot", "Arcane Shot",
    "Reinforcement Rallier", "Reinforcement Rallier",
    "Sizzling Cinder", "Sizzling Cinder",
    "Wolf Rider", "Wolf Rider",
    "Rockskipper", "Rockskipper",
    "Shielded Scout", "Shielded Scout",
    "Stone Guard", "Stone Guard",
    "Reinforcement Rallier", "Rockskipper",
    "Arcane Shot", "Wolf Rider",
    "Sizzling Cinder", "Shielded Scout",
    "Stone Guard", "Wolf Rider",
    "Rockskipper", "Arcane Shot",
    "Reinforcement Rallier", "Sizzling Cinder",
    "Shielded Scout", "Stone Guard",
]
