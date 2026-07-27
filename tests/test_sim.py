"""Engine rules tests.

A trained agent is only as trustworthy as the rules it trained against, and a
rules bug is invisible from the win rate -- the agent simply learns to exploit
it. These pin the mechanics that matter most for play decisions.

    python -m unittest discover tests
"""

from __future__ import annotations

import unittest

from sim.cards import CARDS, CardDef, MINION, damage_face, summon
from sim.game import Action, Game, Minion, Player


def make_game(**kw) -> Game:
    filler = [CARDS["Reinforcement Rallier"]] * 30
    return Game(list(filler), list(filler), seed=kw.pop("seed", 1), **kw)


def put(game: Game, side: int, card: CardDef, awake: bool = True) -> Minion:
    minion = game.summon(game.players[side], card)
    if awake:
        minion.summoned_this_turn = False
        minion.dormant_turns = 0
    return minion


class TestRushAndCharge(unittest.TestCase):
    def test_rush_cannot_hit_face_on_arrival(self):
        game = make_game()
        raptor = put(game, 0, CARDS["Ravenous Raptor"], awake=False)
        raptor.dormant_turns = 0
        self.assertTrue(raptor.can_attack)
        self.assertFalse(raptor.can_attack_face)

    def test_charge_can_hit_face_on_arrival(self):
        game = make_game()
        rider = put(game, 0, CARDS["Wolf Rider"], awake=False)
        rider.dormant_turns = 0
        self.assertTrue(rider.can_attack_face)

    def test_rush_can_hit_face_next_turn(self):
        game = make_game()
        raptor = put(game, 0, CARDS["Ravenous Raptor"])
        self.assertTrue(raptor.can_attack_face)

    def test_face_is_not_offered_to_a_fresh_rush_minion(self):
        game = make_game()
        game.current = 0
        put(game, 0, CARDS["Ravenous Raptor"], awake=False).dormant_turns = 0
        faces = [
            a for a in game.legal_actions()
            if a.kind == "attack" and a.target == -1
        ]
        self.assertEqual(faces, [])


class TestTaunt(unittest.TestCase):
    def test_taunt_removes_face_and_other_minions_as_targets(self):
        game = make_game()
        game.current = 0
        put(game, 0, CARDS["Ravenous Felhunter"])
        put(game, 1, CARDS["Stone Guard"])          # taunt
        put(game, 1, CARDS["Reinforcement Rallier"])
        attacks = [a for a in game.legal_actions() if a.kind == "attack"]
        self.assertTrue(attacks)
        self.assertTrue(all(a.target == 0 for a in attacks))


class TestDormant(unittest.TestCase):
    def test_dormant_minion_cannot_attack_or_be_attacked(self):
        game = make_game()
        game.current = 0
        put(game, 0, CARDS["Ravenous Felhunter"])
        seed = put(game, 1, CARDS["Hound Dreadseed"], awake=False)
        self.assertTrue(seed.dormant)

        targets = [a.target for a in game.legal_actions() if a.kind == "attack"]
        self.assertNotIn(0, targets)   # the dormant minion
        self.assertIn(-1, targets)     # face is still open

    def test_dormant_taunt_does_not_wall(self):
        """Serpent Dreadseed has Taunt but sleeps three turns. A sleeping Taunt
        protects nothing -- getting this wrong hides every lethal."""
        game = make_game()
        game.current = 0
        put(game, 0, CARDS["Ravenous Felhunter"])
        put(game, 1, CARDS["Serpent Dreadseed"], awake=False)
        faces = [a for a in game.legal_actions()
                 if a.kind == "attack" and a.target == -1]
        self.assertTrue(faces)

    def test_dormancy_ticks_down_on_your_turn(self):
        game = make_game()
        seed = put(game, 0, CARDS["Crow Dreadseed"], awake=False)
        self.assertEqual(seed.dormant_turns, 1)
        game.current = 0
        game.end_turn()   # to opponent
        game.end_turn()   # back to us
        self.assertEqual(seed.dormant_turns, 0)
        self.assertFalse(seed.dormant)

    def test_damage_does_not_touch_a_dormant_minion(self):
        game = make_game()
        seed = put(game, 1, CARDS["Hound Dreadseed"], awake=False)
        before = seed.health
        self.assertEqual(game.damage(seed, 5, source_player=game.players[0]), 0)
        self.assertEqual(seed.health, before)


class TestCombat(unittest.TestCase):
    def test_divine_shield_absorbs_one_hit_entirely(self):
        game = make_game()
        guard = put(game, 1, CARDS["Shielded Scout"])
        dealt = game.damage(guard, 10, source_player=game.players[0])
        self.assertEqual(dealt, 0)
        self.assertFalse(guard.divine_shield)
        self.assertEqual(guard.health, guard.max_health)

    def test_attacker_takes_retaliation(self):
        game = make_game()
        game.current = 0
        mine = put(game, 0, CARDS["Ravenous Felhunter"])   # 5/3
        theirs = put(game, 1, CARDS["Stone Guard"])        # 2/6
        game.step(Action("attack", 0, 0))
        self.assertEqual(theirs.health, 1)
        self.assertEqual(mine.health, 1)

    def test_armor_absorbs_before_health(self):
        game = make_game()
        target = game.players[1]
        target.armor = 4
        game.damage(target.hero, 6, source_player=game.players[0])
        self.assertEqual(target.armor, 0)
        self.assertEqual(target.hero.health, 28)

    def test_lethal_sets_the_winner(self):
        game = make_game()
        game.players[1].hero.health = 3
        game.damage(game.players[1].hero, 3, source_player=game.players[0])
        self.assertEqual(game.winner, 0)


class TestDeathrattlesAndBattlecries(unittest.TestCase):
    def test_deathrattle_fires_on_death(self):
        game = make_game()
        cinder = put(game, 1, CARDS["Sizzling Cinder"])   # DR: 2 to enemy face
        before = game.players[0].hero.health
        game.damage(cinder, 5, source_player=game.players[0])
        game.resolve_deaths()
        self.assertNotIn(cinder, game.players[1].board)
        self.assertEqual(game.players[0].hero.health, before - 2)

    def test_battlecry_runs_on_play(self):
        game = make_game()
        game.current = 0
        player = game.players[0]
        player.hand = [CARDS["Vicious Voidscale"]]        # BC: summon Void Soul
        player.mana = 10
        game.step(Action("play", 0))
        names = [m.card.name for m in player.board]
        self.assertIn("Vicious Voidscale", names)
        self.assertIn("Void Soul", names)


class TestResources(unittest.TestCase):
    def test_fatigue_escalates(self):
        game = make_game()
        player = game.players[0]
        player.deck.clear()
        start = player.hero.health
        game.draw(player)
        game.draw(player)
        game.draw(player)
        self.assertEqual(start - player.hero.health, 1 + 2 + 3)

    def test_playing_a_card_spends_mana(self):
        game = make_game()
        game.current = 0
        player = game.players[0]
        player.hand = [CARDS["Ravenous Felhunter"]]       # costs 5
        player.mana = 7
        game.step(Action("play", 0))
        self.assertEqual(player.mana, 2)

    def test_unaffordable_cards_are_not_offered(self):
        game = make_game()
        game.current = 0
        player = game.players[0]
        player.hand = [CARDS["Ravenous Felhunter"]]
        player.mana = 2
        self.assertEqual([a for a in game.legal_actions() if a.kind == "play"], [])

    def test_weapon_loses_durability_and_breaks(self):
        game = make_game()
        game.current = 0
        player = game.players[0]
        player.hand = [CARDS["Axe of Cenarius"]]          # 3/2 lifesteal
        player.mana = 10
        game.step(Action("play", 0))
        self.assertEqual(player.weapon.durability, 2)
        game.step(Action("attack", -1, -1))
        self.assertEqual(player.weapon.durability, 1)
        game.players[0].hero_attacks_this_turn = 0
        game.step(Action("attack", -1, -1))
        self.assertIsNone(player.weapon)

    def test_lifesteal_weapon_heals_the_hero(self):
        game = make_game()
        game.current = 0
        player = game.players[0]
        player.hero.health = 20
        player.hand = [CARDS["Axe of Cenarius"]]
        player.mana = 10
        game.step(Action("play", 0))
        game.step(Action("attack", -1, -1))
        self.assertEqual(player.hero.health, 23)


class TestDelayedEffects(unittest.TestCase):
    """Sigils give up a turn of tempo for a bigger effect later. Resolving
    them immediately makes the simulator a materially different game."""

    def test_sigil_does_not_resolve_on_the_turn_it_is_played(self):
        game = make_game()
        game.current = 0
        player = game.players[0]
        player.hand = [CARDS["Sigil of the Seas"]]
        player.mana = 5
        game.step(Action("play", 0))
        self.assertEqual(player.board, [])
        self.assertEqual(len(player.start_of_turn), 1)

    def test_sigil_resolves_at_the_start_of_your_next_turn(self):
        game = make_game()
        game.current = 0
        player = game.players[0]
        player.hand = [CARDS["Sigil of the Seas"]]
        player.mana = 5
        game.step(Action("play", 0))
        game.end_turn()   # opponent
        game.end_turn()   # back to us
        self.assertEqual([m.card.name for m in player.board], ["Naga Monstrosity"])
        self.assertEqual(player.start_of_turn, [])

    def test_delayed_damage_can_kill(self):
        game = make_game()
        game.current = 0
        player = game.players[0]
        game.players[1].hero.health = 4
        player.hand = [CARDS["Sigil of Cinder"]]          # 6 split damage
        player.mana = 5
        game.step(Action("play", 0))
        self.assertIsNone(game.winner)
        game.end_turn()
        game.end_turn()
        self.assertEqual(game.winner, 0)

    def test_queued_effects_survive_a_clone(self):
        game = make_game()
        game.current = 0
        player = game.players[0]
        player.hand = [CARDS["Sigil of the Seas"]]
        player.mana = 5
        game.step(Action("play", 0))
        twin = game.clone()
        self.assertEqual(len(twin.players[0].start_of_turn), 1)
        twin.players[0].start_of_turn.clear()
        self.assertEqual(len(game.players[0].start_of_turn), 1)


class TestDiscoverAndGenerated(unittest.TestCase):
    def test_discover_puts_one_card_in_hand(self):
        game = make_game()
        game.current = 0
        player = game.players[0]
        player.hand = [CARDS["Illidari Studies"]]
        player.mana = 5
        game.step(Action("play", 0))
        self.assertEqual(len(player.hand), 1)

    def test_infestation_generates_two_stingers(self):
        game = make_game()
        game.current = 0
        player = game.players[0]
        player.hand = [CARDS["Infestation"]]
        player.mana = 5
        game.step(Action("play", 0))
        self.assertEqual([c.name for c in player.hand],
                         ["Gorishi Stinger", "Gorishi Stinger"])

    def test_portal_summons_for_the_opponent(self):
        game = make_game()
        game.current = 0
        player = game.players[0]
        player.hand = [CARDS["First Portal to Argus"]]
        player.mana = 5
        game.step(Action("play", 0))
        self.assertEqual(player.board, [])
        self.assertEqual([m.card.name for m in game.players[1].board],
                         ["Argus Demon"])


class TestClone(unittest.TestCase):
    """The afterstate agents copy the game once per candidate action. If a
    clone shares state with its parent, search silently corrupts the real
    game and every training sample is garbage."""

    def test_clone_is_independent(self):
        game = make_game()
        game.current = 0
        put(game, 0, CARDS["Ravenous Felhunter"])
        twin = game.clone()

        twin.players[0].hero.health = 1
        twin.players[0].board[0].health = 1
        twin.players[0].hand.append(CARDS["Void Blast"])
        twin.summon(twin.players[1], CARDS["Wolf Rider"])

        self.assertEqual(game.players[0].hero.health, 30)
        self.assertEqual(game.players[0].board[0].health, 3)
        self.assertEqual(len(game.players[1].board), 0)
        self.assertNotEqual(len(game.players[0].hand), len(twin.players[0].hand))

    def test_clone_preserves_the_position(self):
        game = make_game()
        game.current = 0
        put(game, 0, CARDS["Vicious Voidscale"])
        put(game, 1, CARDS["Stone Guard"])
        twin = game.clone()
        self.assertEqual(
            [a.describe() for a in game.legal_actions()],
            [a.describe() for a in twin.legal_actions()],
        )

    def test_stepping_a_clone_leaves_the_original_alone(self):
        game = make_game()
        game.current = 0
        put(game, 0, CARDS["Ravenous Felhunter"])
        before = game.players[1].hero.health
        twin = game.clone()
        twin.step(Action("attack", 0, -1))
        self.assertEqual(game.players[1].hero.health, before)
        self.assertEqual(twin.players[1].hero.health, before - 5)


if __name__ == "__main__":
    unittest.main()
