"""A simplified Hearthstone engine.

Headless and deterministic: seed it and the same game replays exactly. There is
no UI, no animation and no network, so a game costs microseconds and thousands
of them can be run in parallel.

What is modelled: mana and crystals, draw and fatigue, hand and board limits,
summoning sickness, Rush vs Charge, Taunt, Divine Shield, Lifesteal, Windfury,
dormancy, weapons and durability, battlecries, deathrattles, hero powers and
armor.

What is not: Discover, secrets, auras, silence, transform, positional effects,
overload, and the several hundred cards that need them. The pool in cards.py is
chosen to stay inside that boundary. When a card needs something the engine
lacks, the engine grows -- guessing at it in a card hook is how simulators rot.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from .cards import CardDef, HERO_POWERS, MINION, SPELL, WEAPON

MAX_BOARD = 7
MAX_HAND = 10
MAX_MANA = 10
STARTING_HEALTH = 30
FATIGUE_START = 1


class Hero:
    """The player's own health pool. Kept as an object so damage(), heal() and
    Lifesteal can treat heroes and minions through one interface."""

    __slots__ = ("health", "max_health", "player", "dormant", "taunt", "divine_shield")

    def __init__(self, player: "Player"):
        self.health = STARTING_HEALTH
        self.max_health = STARTING_HEALTH
        self.player = player
        self.dormant = False
        self.taunt = False
        self.divine_shield = False

    @property
    def is_hero(self) -> bool:
        return True


class Minion:
    __slots__ = (
        "card", "attack", "health", "max_health", "taunt", "divine_shield",
        "rush", "charge", "lifesteal", "windfury", "dormant_turns",
        "attacks_this_turn", "summoned_this_turn", "player",
    )

    def __init__(self, card: CardDef, player: "Player"):
        self.card = card
        self.player = player
        self.attack = card.attack
        self.health = card.health
        self.max_health = card.health
        self.taunt = card.taunt
        self.divine_shield = card.divine_shield
        self.rush = card.rush
        self.charge = card.charge
        self.lifesteal = card.lifesteal
        self.windfury = card.windfury
        self.dormant_turns = card.dormant
        self.attacks_this_turn = 0
        self.summoned_this_turn = True

    @property
    def is_hero(self) -> bool:
        return False

    @property
    def dormant(self) -> bool:
        return self.dormant_turns > 0

    @property
    def max_attacks(self) -> int:
        return 2 if self.windfury else 1

    @property
    def can_attack(self) -> bool:
        if self.dormant or self.attack <= 0:
            return False
        if self.attacks_this_turn >= self.max_attacks:
            return False
        if self.summoned_this_turn and not (self.rush or self.charge):
            return False
        return True

    @property
    def can_attack_face(self) -> bool:
        """Rush is not Charge. A Rush minion may hit minions on the turn it
        lands but never the enemy hero."""
        if not self.can_attack:
            return False
        return not (self.summoned_this_turn and self.rush and not self.charge)


@dataclass
class Weapon:
    card: CardDef
    attack: int
    durability: int
    lifesteal: bool = False


class Player:
    def __init__(self, name: str, deck: list[CardDef], hero_class: str):
        self.name = name
        self.hero_class = hero_class
        self.hero = Hero(self)
        self.deck: list[CardDef] = list(deck)
        self.hand: list[CardDef] = []
        self.board: list[Minion] = []
        self.weapon: Weapon | None = None
        self.armor = 0
        self.mana = 0
        self.crystals = 0
        self.fatigue = 0
        self.hero_attacks_this_turn = 0
        self.hero_power_used = False
        self.hero_power = HERO_POWERS.get(hero_class)
        self.hero_attack_bonus = 0
        self.overdrawn = 0
        self.start_of_turn: list = []
        """Hooks queued by cards that resolve later -- 'At the start of your
        next turn, ...'. Sigil effects are a third of this deck, and treating
        them as immediate makes the simulator a different game."""

    @property
    def hero_attack(self) -> int:
        base = self.weapon.attack if self.weapon else 0
        return base + self.hero_attack_bonus

    @property
    def can_hero_attack(self) -> bool:
        return self.hero_attack > 0 and self.hero_attacks_this_turn < 1


# --- actions ----------------------------------------------------------------

@dataclass(frozen=True)
class Action:
    kind: str            # play | attack | hero_power | end
    index: int = -1      # hand index, or board index of the attacker
    target: int = -2     # -1 = enemy hero, >=0 = enemy board index, -2 = none
    friendly_target: bool = False

    def describe(self) -> str:
        if self.kind == "end":
            return "end turn"
        target = "face" if self.target == -1 else (
            f"minion {self.target}" if self.target >= 0 else "")
        return f"{self.kind} {self.index}" + (f" -> {target}" if target else "")


END_TURN = Action("end")


class Game:
    def __init__(
        self,
        deck_a: list[CardDef],
        deck_b: list[CardDef],
        class_a: str = "DEMONHUNTER",
        class_b: str = "HUNTER",
        seed: int | None = None,
    ):
        self.rng = random.Random(seed)
        self.players = [
            Player("A", deck_a, class_a),
            Player("B", deck_b, class_b),
        ]
        self.current = 0
        self.turn = 0
        self.winner: int | None = None
        self.pending_deaths: list[Minion] = []

        for player in self.players:
            self.rng.shuffle(player.deck)

        # The player going second gets an extra card; the Coin is omitted
        # because it would need a card that does not exist in the pool.
        for _ in range(3):
            self.draw(self.players[0])
        for _ in range(4):
            self.draw(self.players[1])

        self.begin_turn()

    # -- cloning ---------------------------------------------------------

    def clone(self) -> "Game":
        """A deep-enough copy to search on.

        Hand-written rather than copy.deepcopy: the afterstate agents copy the
        game once per legal action per decision, so this sits in the hottest
        loop in training. CardDefs are immutable and shared; only mutable
        per-game state is duplicated.
        """
        twin = Game.__new__(Game)
        twin.rng = random.Random()
        twin.rng.setstate(self.rng.getstate())
        twin.current = self.current
        twin.turn = self.turn
        twin.winner = self.winner
        twin.pending_deaths = []
        twin.players = [self._clone_player(p) for p in self.players]
        return twin

    @staticmethod
    def _clone_player(player: Player) -> Player:
        twin = Player.__new__(Player)
        twin.name = player.name
        twin.hero_class = player.hero_class
        twin.deck = list(player.deck)
        twin.hand = list(player.hand)
        twin.armor = player.armor
        twin.mana = player.mana
        twin.crystals = player.crystals
        twin.fatigue = player.fatigue
        twin.hero_attacks_this_turn = player.hero_attacks_this_turn
        twin.hero_power_used = player.hero_power_used
        twin.hero_power = player.hero_power
        twin.hero_attack_bonus = player.hero_attack_bonus
        twin.overdrawn = player.overdrawn
        twin.start_of_turn = list(player.start_of_turn)

        twin.hero = Hero.__new__(Hero)
        twin.hero.health = player.hero.health
        twin.hero.max_health = player.hero.max_health
        twin.hero.player = twin
        twin.hero.dormant = False
        twin.hero.taunt = False
        twin.hero.divine_shield = False

        twin.weapon = (
            Weapon(player.weapon.card, player.weapon.attack,
                   player.weapon.durability, player.weapon.lifesteal)
            if player.weapon else None
        )

        twin.board = []
        for minion in player.board:
            copy = Minion.__new__(Minion)
            copy.card = minion.card
            copy.player = twin
            copy.attack = minion.attack
            copy.health = minion.health
            copy.max_health = minion.max_health
            copy.taunt = minion.taunt
            copy.divine_shield = minion.divine_shield
            copy.rush = minion.rush
            copy.charge = minion.charge
            copy.lifesteal = minion.lifesteal
            copy.windfury = minion.windfury
            copy.dormant_turns = minion.dormant_turns
            copy.attacks_this_turn = minion.attacks_this_turn
            copy.summoned_this_turn = minion.summoned_this_turn
            twin.board.append(copy)
        return twin

    # -- helpers ---------------------------------------------------------

    @property
    def active(self) -> Player:
        return self.players[self.current]

    def opponent_of(self, player: Player) -> Player:
        return self.players[1 - self.players.index(player)]

    @property
    def over(self) -> bool:
        return self.winner is not None

    # -- resources -------------------------------------------------------

    def draw(self, player: Player) -> None:
        if not player.deck:
            player.fatigue += FATIGUE_START
            self.damage(player.hero, player.fatigue, source_player=None)
            return
        card = player.deck.pop()
        if len(player.hand) >= MAX_HAND:
            player.overdrawn += 1
            return
        player.hand.append(card)

    def damage(self, entity, amount: int, source_player: Player | None) -> int:
        """Apply damage, returning how much actually landed.

        The return value is what Lifesteal heals for, so Divine Shield and
        overkill both fall out of it correctly.
        """
        if amount <= 0 or entity.dormant:
            return 0
        if entity.divine_shield:
            entity.divine_shield = False
            return 0

        if entity.is_hero:
            player = entity.player
            absorbed = min(player.armor, amount)
            player.armor -= absorbed
            entity.health -= (amount - absorbed)
            if entity.health <= 0:
                self.winner = 1 - self.players.index(player)
        else:
            entity.health -= amount
            if entity.health <= 0 and entity not in self.pending_deaths:
                self.pending_deaths.append(entity)
        return amount

    def heal(self, entity, amount: int) -> None:
        entity.health = min(entity.max_health, entity.health + amount)

    def summon(self, player: Player, card: CardDef) -> Minion | None:
        if len(player.board) >= MAX_BOARD:
            return None
        minion = Minion(card, player)
        player.board.append(minion)
        return minion

    def resolve_deaths(self) -> None:
        """Clear the board of dead minions and fire deathrattles.

        Loops because a deathrattle can kill something else. Bounded by board
        size, so it terminates.
        """
        while self.pending_deaths:
            dying = self.pending_deaths
            self.pending_deaths = []
            for minion in dying:
                owner = minion.player
                if minion in owner.board:
                    owner.board.remove(minion)
                    if minion.card.deathrattle:
                        minion.card.deathrattle(self, owner, None)

    # -- turn structure --------------------------------------------------

    def begin_turn(self) -> None:
        player = self.active
        self.turn += 1
        player.crystals = min(MAX_MANA, player.crystals + 1)
        player.mana = player.crystals
        player.hero_power_used = False
        player.hero_attacks_this_turn = 0
        player.hero_attack_bonus = 0

        for minion in player.board:
            minion.attacks_this_turn = 0
            minion.summoned_this_turn = False
            if minion.dormant_turns > 0:
                minion.dormant_turns -= 1

        # Queued effects fire before the draw, matching the game's ordering.
        if player.start_of_turn:
            pending, player.start_of_turn = player.start_of_turn, []
            for hook in pending:
                hook(self, player, None)
            self.resolve_deaths()

        self.draw(player)
        self.resolve_deaths()

    def end_turn(self) -> None:
        self.active.hero_attack_bonus = 0
        self.current = 1 - self.current
        if not self.over:
            self.begin_turn()

    # -- legal actions ---------------------------------------------------

    def _enemy_targets(self, player: Player) -> list[int]:
        enemy = self.opponent_of(player)
        return [i for i, m in enumerate(enemy.board) if not m.dormant]

    def _taunts(self, player: Player) -> list[int]:
        enemy = self.opponent_of(player)
        return [i for i, m in enumerate(enemy.board) if m.taunt and not m.dormant]

    def legal_actions(self) -> list[Action]:
        player = self.active
        enemy = self.opponent_of(player)
        actions: list[Action] = [END_TURN]

        # Plays
        for i, card in enumerate(player.hand):
            if card.cost > player.mana:
                continue
            if card.is_minion and len(player.board) >= MAX_BOARD:
                continue
            if card.needs_target:
                targets = self._enemy_targets(player)
                friendly = [j for j, m in enumerate(player.board) if not m.dormant]
                for t in targets:
                    actions.append(Action("play", i, t))
                for t in friendly:
                    actions.append(Action("play", i, t, friendly_target=True))
                if not card.targets_minion:
                    actions.append(Action("play", i, -1))
                continue
            actions.append(Action("play", i))

        # Attacks
        taunts = self._taunts(player)
        legal_targets = taunts if taunts else self._enemy_targets(player)
        for i, minion in enumerate(player.board):
            if not minion.can_attack:
                continue
            for t in legal_targets:
                actions.append(Action("attack", i, t))
            if not taunts and minion.can_attack_face:
                actions.append(Action("attack", i, -1))
        if player.can_hero_attack:
            for t in legal_targets:
                actions.append(Action("attack", -1, t))
            if not taunts:
                actions.append(Action("attack", -1, -1))

        # Hero power
        power = player.hero_power
        if power and not player.hero_power_used and power.cost <= player.mana:
            if power.spell is None:
                actions.append(Action("hero_power"))
            else:
                actions.append(Action("hero_power", target=-1))

        return actions

    # -- applying --------------------------------------------------------

    def step(self, action: Action) -> None:
        if self.over:
            return
        player = self.active

        if action.kind == "end":
            self.end_turn()
            return

        if action.kind == "play":
            self._play(player, action)
        elif action.kind == "attack":
            self._attack(player, action)
        elif action.kind == "hero_power":
            self._hero_power(player)

        self.resolve_deaths()
        if not self.over:
            self._check_hero_deaths()

    def _resolve_target(self, player: Player, action: Action):
        if action.target == -1:
            return self.opponent_of(player).hero
        if action.target < 0:
            return None
        board = player.board if action.friendly_target else self.opponent_of(player).board
        if action.target >= len(board):
            return None
        return board[action.target]

    def _play(self, player: Player, action: Action) -> None:
        card = player.hand.pop(action.index)
        player.mana -= card.cost
        target = self._resolve_target(player, action)

        if card.kind == MINION:
            minion = self.summon(player, card)
            if minion and card.battlecry:
                card.battlecry(self, player, target)
        elif card.kind == WEAPON:
            player.weapon = Weapon(card, card.attack, card.durability, card.lifesteal)
        elif card.kind == SPELL and card.spell:
            card.spell(self, player, target)

    def _attack(self, player: Player, action: Action) -> None:
        target = self._resolve_target(player, action)
        if target is None or target.dormant:
            return

        if action.index == -1:
            attack = player.hero_attack
            lifesteal = bool(player.weapon and player.weapon.lifesteal)
            player.hero_attacks_this_turn += 1
            dealt = self.damage(target, attack, source_player=player)
            if not target.is_hero:
                self.damage(player.hero, target.attack, source_player=None)
            if player.weapon:
                player.weapon.durability -= 1
                if player.weapon.durability <= 0:
                    player.weapon = None
            if lifesteal and dealt:
                self.heal(player.hero, dealt)
            return

        attacker = player.board[action.index]
        attacker.attacks_this_turn += 1
        dealt = self.damage(target, attacker.attack, source_player=player)
        if not target.is_hero:
            self.damage(attacker, target.attack, source_player=None)
        if attacker.lifesteal and dealt:
            self.heal(player.hero, dealt)

    def _hero_power(self, player: Player) -> None:
        power = player.hero_power
        player.mana -= power.cost
        player.hero_power_used = True
        if power.spell:
            power.spell(self, player, None)
        else:
            # Demon Claws: the hero gains attack and swings with it.
            player.hero_attack_bonus += 1

    def _check_hero_deaths(self) -> None:
        for i, player in enumerate(self.players):
            if player.hero.health <= 0:
                self.winner = 1 - i
