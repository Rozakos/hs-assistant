"""Attack-search tests, built from positions that actually came up.

Several of these are replays of real coaching mistakes. They are here so the
same wrong call cannot be made twice.

    python -m unittest discover tests
"""

from __future__ import annotations

import unittest

from hs_assistant.solver import Attacker, Defender, FACE, solve_attacks


def minion(name: str, attack: int, face: bool = True, health: int = 1) -> Attacker:
    return Attacker(name=name, attack=attack, can_attack_face=face, health=health)


def enemy(name: str, attack: int, health: int, taunt: bool = False,
          shield: bool = False) -> Defender:
    return Defender(name=name, attack=attack, health=health, taunt=taunt,
                    divine_shield=shield)


class TestOpenBoard(unittest.TestCase):
    def test_all_attackers_go_face(self):
        result = solve_attacks(
            [minion("A", 3), minion("B", 3), minion("C", 3)], [], enemy_health=9
        )
        self.assertEqual(result.face_damage, 9)
        self.assertTrue(result.lethal)
        self.assertTrue(all(s.target == FACE for s in result.swings))

    def test_one_short_is_not_lethal(self):
        result = solve_attacks([minion("A", 3), minion("B", 3)], [], enemy_health=7)
        self.assertEqual(result.face_damage, 6)
        self.assertFalse(result.lethal)

    def test_burst_damage_closes_the_gap(self):
        """A hero power the caller already committed to counts, but never
        invents a swing -- the clicks stay exactly what the search proved."""
        result = solve_attacks(
            [minion("A", 3), minion("B", 3)], [], enemy_health=7, burst_damage=1
        )
        self.assertTrue(result.lethal)
        self.assertEqual(len(result.swings), 2)

    def test_armor_counts_as_health(self):
        result = solve_attacks([minion("A", 5)], [], enemy_health=5 + 3)
        self.assertFalse(result.lethal)


class TestTaunt(unittest.TestCase):
    def test_taunt_walls_the_face(self):
        result = solve_attacks(
            [minion("A", 3)], [enemy("Wall", 0, 10, taunt=True)], enemy_health=3
        )
        self.assertEqual(result.face_damage, 0)
        self.assertFalse(result.lethal)

    def test_killing_the_taunt_opens_the_face_mid_sequence(self):
        """The ordering case: the 3/3 clears the wall, then the 5/5 goes face.
        Summing damage without searching would miss that this is lethal."""
        result = solve_attacks(
            [minion("Small", 3), minion("Big", 5)],
            [enemy("Wall", 2, 2, taunt=True)],
            enemy_health=5,
        )
        self.assertTrue(result.lethal)
        self.assertEqual(result.face_damage, 5)
        targets = {s.attacker: s.target for s in result.swings}
        self.assertEqual(targets["Small"], "Wall")
        self.assertEqual(targets["Big"], FACE)

    def test_scaled_lancer_aura_walls_every_attack(self):
        """The real one. A friendly Scaled Lancer gave the opponent's whole
        board Taunt; lethal was called because only one minion showed [Taunt].
        Every attack got walled and a winning board was thrown away.

        With five Taunts alive and only 9 attack on board, no face damage is
        reachable at all -- the search cannot be talked into it.
        """
        board = [enemy(f"Walled {i}", 3, 4, taunt=True) for i in range(5)]
        result = solve_attacks(
            [minion("A", 3), minion("B", 3), minion("C", 3)], board, enemy_health=6
        )
        self.assertEqual(result.face_damage, 0)
        self.assertFalse(result.lethal)


class TestRush(unittest.TestCase):
    def test_fresh_rush_minions_cannot_go_face(self):
        """Three freshly-summoned 2/1 Rush Raptors were once pointed at the
        enemy hero for a 'lethal' at 6. Rush is not Charge."""
        raptors = [minion(f"Ravenous Raptor {i}", 2, face=False) for i in range(3)]
        result = solve_attacks(raptors, [], enemy_health=6)
        self.assertEqual(result.face_damage, 0)
        self.assertFalse(result.lethal)

    def test_rush_takes_a_good_trade(self):
        """Rush cannot go face, but a favourable trade is still worth taking."""
        result = solve_attacks(
            [minion("Rusher", 4, face=False, health=5)],
            [enemy("Blocker", 3, 3)],
            enemy_health=30,
        )
        self.assertEqual(len(result.swings), 1)
        self.assertEqual(result.swings[0].target, "Blocker")
        self.assertIn("survives", result.swings[0].note)

    def test_break_even_trade_is_declined(self):
        """Two 2/1 Rush bodies for a 2/4 is exactly even on stats. Holding the
        bodies is better: next turn they can trade *and* go face."""
        raptors = [minion(f"Raptor {i}", 2, face=False) for i in range(2)]
        result = solve_attacks(
            raptors, [enemy("Blocker", 2, 4, taunt=True)], enemy_health=30
        )
        self.assertEqual(result.swings, ())
        self.assertEqual(result.trade_score, 0)

    def test_losing_trade_is_declined(self):
        result = solve_attacks(
            [minion("Raptor", 2, face=False)],
            [enemy("Fatty", 5, 8, taunt=True)],
            enemy_health=30,
        )
        self.assertEqual(result.swings, ())

    def test_rush_clears_the_taunt_so_the_hero_can_swing(self):
        result = solve_attacks(
            [minion("Raptor", 2, face=False), minion("Hero", 4)],
            [enemy("Wall", 1, 2, taunt=True)],
            enemy_health=4,
        )
        self.assertTrue(result.lethal)
        targets = {s.attacker: s.target for s in result.swings}
        self.assertEqual(targets["Raptor"], "Wall")
        self.assertEqual(targets["Hero"], FACE)


class TestLethalBeatsValue(unittest.TestCase):
    def test_lethal_is_taken_over_a_much_better_trade(self):
        """When the hero dies, nothing that dies on the way matters. A 6/6
        going face for exact lethal must beat throwing it at a juicy 8/8."""
        result = solve_attacks(
            [minion("Closer", 6, health=6)],
            [enemy("Juicy", 8, 8)],
            enemy_health=6,
        )
        self.assertTrue(result.lethal)
        self.assertEqual(result.swings[0].target, FACE)

    def test_no_lethal_falls_back_to_the_trade(self):
        """Same board, one more point of enemy health. Now value wins."""
        result = solve_attacks(
            [minion("Closer", 6, health=6)],
            [enemy("Chunky", 2, 4)],
            enemy_health=7,
        )
        self.assertFalse(result.lethal)
        self.assertEqual(result.swings[0].target, "Chunky")


class TestDivineShield(unittest.TestCase):
    def test_shield_absorbs_the_whole_hit(self):
        result = solve_attacks(
            [minion("Big", 10)],
            [enemy("Guard", 1, 1, taunt=True, shield=True)],
            enemy_health=1,
        )
        self.assertEqual(result.face_damage, 0)
        self.assertFalse(result.lethal)

    def test_pop_the_shield_then_kill_it(self):
        result = solve_attacks(
            [minion("Chip", 1), minion("Killer", 4), minion("Closer", 6)],
            [enemy("Guard", 1, 2, taunt=True, shield=True)],
            enemy_health=6,
        )
        self.assertTrue(result.lethal)
        targets = {s.attacker: s.target for s in result.swings}
        self.assertEqual(targets["Closer"], FACE)


class TestDegenerate(unittest.TestCase):
    def test_no_attackers(self):
        result = solve_attacks([], [], enemy_health=1)
        self.assertFalse(result.lethal)
        self.assertEqual(result.swings, ())

    def test_zero_attack_minion_never_swings(self):
        result = solve_attacks([minion("Doomsayer", 0)], [], enemy_health=30)
        self.assertEqual(result.swings, ())

    def test_full_boards_terminate(self):
        """Seven a side is the worst case the game allows. It must solve
        instantly, not merely eventually."""
        attackers = [minion(f"A{i}", 3) for i in range(7)]
        defenders = [enemy(f"D{i}", 2, 3, taunt=True) for i in range(7)]
        result = solve_attacks(attackers, defenders, enemy_health=30)
        self.assertEqual(result.face_damage, 0)


if __name__ == "__main__":
    unittest.main()
