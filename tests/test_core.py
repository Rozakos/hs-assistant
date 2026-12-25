"""Legal moves, prediction and the instant planner, on small made-up games."""

import random
import time

import pytest

from hs_assistant import effects, meta, planner, predict
from hs_assistant.cards import CardDB
from hs_assistant.gamestate import GameState
from hs_assistant.powerlog import PowerLogParser
from hs_assistant.solver import FACE_ID, Attacker, Defender, solve_attacks

HEAD = "D 12:00:00.0000000 GameState."


def card(i, name, kind="MINION", cost=1, attack=None, health=None, text="", mechanics=(), cls="NEUTRAL"):
    return {"id": f"T_{i}", "dbfId": i, "name": name, "type": kind, "cost": cost, "attack": attack,
            "health": health, "text": text, "mechanics": list(mechanics), "cardClass": cls, "set": "CORE"}


CARDS = CardDB([
    card(1, "Mage Hero", "HERO", 0, cls="MAGE"), card(2, "Warrior Hero", "HERO", 0, cls="WARRIOR"),
    card(3, "Bolt", "SPELL", 2, text="Deal $3 damage."),
    card(4, "Big Fire", "SPELL", 4, text="Deal $6 damage."),
    card(5, "Yeti", cost=4, attack=4, health=5),
    card(6, "Wall", cost=2, attack=0, health=4, text="<b>Taunt</b>", mechanics=["TAUNT"]),
    card(7, "Runner", cost=3, attack=3, health=1, text="<b>Charge</b>", mechanics=["CHARGE"]),
    card(8, "Sweep", "SPELL", 5, text="Destroy all minions."),
    card(9, "Riddle", "SPELL", 1, text="Do something odd to a minion."),
    card(10, "The Coin", "SPELL", 0, text="Gain 1 Mana Crystal this turn only."),
    card(13, "Axe", "WEAPON", 3, attack=3, health=2),
    card(11, "Filler A"), card(12, "Filler B"),
])


class Game:
    """Writes the log lines a real game would, and reads them back."""

    def __init__(self, mana=10, enemy_hp=30, my_hp=30, turn=9):
        self.state, self.parser, self.turn = GameState(CARDS), PowerLogParser(), turn
        self.hand_ids = 0
        self.power("CREATE_GAME", "    GameEntity EntityID=1",
                   "    Player EntityID=2 PlayerID=1 GameAccountId=[hi=1 lo=1]",
                   "        tag=CURRENT_PLAYER value=1", "        tag=HERO_ENTITY value=4",
                   f"        tag=RESOURCES value={mana}",
                   "    Player EntityID=3 PlayerID=2 GameAccountId=[hi=1 lo=2]",
                   "        tag=HERO_ENTITY value=5", "        tag=RESOURCES value=9")
        self.entity(4, 1, 1, "PLAY", CARDTYPE="HERO", HEALTH=30, DAMAGE=30 - my_hp)
        self.entity(5, 2, 2, "PLAY", CARDTYPE="HERO", HEALTH=30, DAMAGE=30 - enemy_hp)

        # The first card shown in a hand is how the tracker knows who we are.
        self.entity(6, 1, 11, "HAND", CARDTYPE="MINION")
        self.tag(6, "ZONE", "GRAVEYARD")

    def feed(self, method, *lines):
        for text in lines:
            for event in self.parser.feed(f"{HEAD}{method}() - {text}"):
                self.state.apply(event)

    def power(self, *lines):
        self.feed("DebugPrintPower", *lines)

    def entity(self, ident, owner, number, zone, **tags):
        shown = f"T_{number}" if number else ""
        self.power(f"FULL_ENTITY - Creating ID={ident} CardID={shown}",
                   f"    tag=ZONE value={zone}", f"    tag=CONTROLLER value={owner}",
                   *(f"    tag={k} value={v}" for k, v in tags.items()))

    def tag(self, entity, name, value):
        self.power(f"TAG_CHANGE Entity={entity} tag={name} value={value} ")

    def hand(self, ident, number, cost, **tags):
        self.hand_ids += 1
        kind = CARDS.by_card_id(f"T_{number}").card_type
        self.entity(ident, 1, number, "HAND", CARDTYPE=kind, COST=cost, ZONE_POSITION=self.hand_ids, **tags)

    def minion(self, ident, owner, number, attack, health, **tags):
        self.entity(ident, owner, number, "PLAY", CARDTYPE="MINION", ATK=attack, HEALTH=health,
                    ZONE_POSITION=ident, **tags)

    def start(self):
        self.tag("GameEntity", "STEP", "MAIN_ACTION")
        self.tag("GameEntity", "TURN", self.turn)
        return self.read()

    def read(self):
        for event in self.parser.flush():
            self.state.apply(event)
        return self.state


def steps(plan):
    return [(s.action, s.card, s.target) for s in plan.steps]


# -- combat --------------------------------------------------------------------


def test_lethal_does_not_depend_on_who_clears_the_taunt():
    wall = [Defender("Wall", 0, 2, True, False, ident=9)]
    pair = [Attacker("Small", 2, True, health=1, ident=1), Attacker("Big", 5, True, health=5, ident=2)]
    for attackers in (pair, pair[::-1]):
        assert solve_attacks(attackers, wall, 5).lethal


def test_new_rush_minion_may_trade_but_not_go_face():
    game = Game()
    game.minion(10, 1, 5, 4, 5, RUSH=1, EXHAUSTED=1, ATTACKABLE_BY_RUSH=1)
    game.minion(20, 2, 6, 0, 4)
    attacker = game.start().board(1)[0]
    assert attacker.can_attack and attacker.no_face


# -- the game's own list of moves ------------------------------------------------


def options(game, *rows):
    game.feed("DebugPrintOptions", "id=7", "  option 0 type=END_TURN mainEntity= error=INVALID errorParam=", *rows)


def test_a_card_the_game_refuses_is_never_suggested():
    game = Game()
    game.hand(30, 5, 4, ATK=4, HEALTH=5)
    state = game.start()
    assert ("play", "Yeti", "") in steps(planner.quick_plan(state))
    options(game, "  option 1 type=POWER mainEntity=[entityName=Yeti id=30 zone=HAND zonePos=1 cardId=T_5 player=1] "
                  "error=REQ_MINION_CAP errorParam=")
    game.read()
    assert steps(planner.quick_plan(game.state)) == [("end_turn", "", "")]


def test_half_a_move_list_is_finished_on_the_next_read():
    game = Game()
    game.hand(30, 5, 4)
    game.hand(31, 3, 2)
    game.start()
    row = ("  option {} type=POWER mainEntity=[entityName=X id={} zone=HAND zonePos=1 cardId=T_5 player=1] "
           "error=NONE errorParam=")
    options(game, row.format(1, 30))
    assert set(game.read().options) >= {30}
    game.feed("DebugPrintOptions", row.format(2, 31))
    assert set(game.read().options) >= {30, 31}


# -- planner -------------------------------------------------------------------


def test_burn_finishes_the_game():
    game = Game(mana=6, enemy_hp=9)
    game.hand(30, 3, 2)
    game.hand(31, 4, 4)
    plan = planner.quick_plan(game.start())
    assert plan.lethal and plan.source == "local"
    assert steps(plan) == [("play", "Bolt", "face"), ("play", "Big Fire", "face")]


def test_no_lethal_claimed_without_the_mana_or_through_an_immune_hero():
    game = Game(mana=5, enemy_hp=9)
    game.hand(30, 3, 2)
    game.hand(31, 4, 4)
    assert not planner.quick_plan(game.start()).lethal
    game = Game(mana=6, enemy_hp=9)
    game.hand(30, 3, 2)
    game.hand(31, 4, 4)
    game.tag(5, "IMMUNE", 1)
    assert not planner.quick_plan(game.start()).lethal


def test_removal_opens_the_way_through_a_taunt():
    game = Game(mana=2, enemy_hp=4)
    game.hand(30, 3, 2)
    game.minion(10, 1, 5, 4, 5)
    game.minion(20, 2, 6, 0, 3, TAUNT=1)
    plan = planner.quick_plan(game.start())
    assert plan.lethal
    assert steps(plan) == [("play", "Bolt", "Wall"), ("attack", "Yeti", "face")]


def test_a_charge_minion_counts_and_real_costs_are_used():
    game = Game(mana=1, enemy_hp=3)
    game.hand(30, 7, 1, ATK=3, HEALTH=1, CHARGE=1)  # printed cost 3, now 1
    plan = planner.quick_plan(game.start())
    assert plan.lethal and plan.mana_spent == 1


def test_an_unreadable_targeted_card_is_left_to_the_player():
    game = Game(mana=1)
    game.hand(30, 9, 1)
    state = game.start()
    options(game, "  option 1 type=POWER mainEntity=[entityName=Riddle id=30 zone=HAND zonePos=1 cardId=T_9 player=1] "
                  "error=NONE errorParam=",
            "    target 0 entity=[entityName=X id=5 zone=PLAY zonePos=0 cardId=T_2 player=2] error=NONE errorParam=")
    plan = planner.quick_plan(game.read())
    assert "Riddle" in plan.summary and all(s.card != "Riddle" for s in plan.steps)
    assert state is game.state


def test_only_certain_effects_are_read():
    assert effects.read(CARDS.by_name("Bolt")).effects[0].amount == 3
    assert not effects.read(CARDS.by_name("Riddle")).effects


@pytest.mark.parametrize("seed", range(6))
def test_plans_are_affordable_legal_and_quick(seed):
    rng = random.Random(seed)
    for _ in range(12):
        mana = rng.randint(1, 10)
        game = Game(mana=mana, enemy_hp=rng.randint(3, 30), my_hp=rng.randint(3, 30))
        costs = {}
        for i in range(rng.randint(0, 9)):
            number = rng.choice([3, 4, 5, 6, 7, 8])
            entry = CARDS.by_card_id(f"T_{number}")
            game.hand(30 + i, number, entry.cost, ATK=entry.attack or 0, HEALTH=entry.health or 0,
                      **{m: 1 for m in entry.mechanics})
            costs[entry.name] = entry.cost
        for i in range(rng.randint(0, 6)):
            game.minion(10 + i, 1, 5, rng.randint(1, 6), rng.randint(1, 6))
        for i in range(rng.randint(0, 6)):
            game.minion(20 + i, 2, 6, rng.randint(0, 6), rng.randint(1, 8), TAUNT=rng.randint(0, 1))
        state = game.start()
        began = time.perf_counter()
        plan = planner.quick_plan(state)
        assert time.perf_counter() - began < 1.0  # generous: test machines are busy
        assert sum(costs[s.card] for s in plan.steps if s.action == "play") <= mana
        attacks = [s for s in plan.steps if s.action == "attack" and s.card == "Yeti"]
        assert len(attacks) <= len(state.board(1))


def test_the_text_for_claude_covers_weapons_costs_and_the_guess(store):
    from hs_assistant.advisor import describe_state

    game = Game(mana=3)
    game.hand(30, 5, 2, ATK=4, HEALTH=5)  # printed cost 4
    game.entity(40, 1, 13, "PLAY", CARDTYPE="WEAPON", ATK=3, HEALTH=2)
    game.entity(41, 2, 13, "PLAY", CARDTYPE="WEAPON", ATK=3, HEALTH=1)
    game.feed("DebugPrintGame", "GameType=GT_RANKED", "FormatType=FT_STANDARD")
    state = game.start()
    text = describe_state(state, predict.Predictor(CARDS, store).update(state))
    for expected in ("Your weapon: Axe 3/2", "Opponent weapon: Axe 3/1", "COSTS 2 NOW",
                     "Control Warrior", "LOCAL PLAN", "SOLVED COMBAT"):
        assert expected in text, expected


# -- prediction ------------------------------------------------------------------


@pytest.fixture
def store():
    result = meta.MetaStore(CARDS)
    result._data["standard"] = {"classes": {"Warrior": [
        ["Control Warrior", 900, {"Sweep": 2, "Wall": 2, "Filler A": 2}],
        ["Rush Warrior", 100, {"Yeti": 2, "Runner": 2, "Filler B": 2}],
    ]}, "mulligan": {}}
    return result


def opponent(played=(), created=(), hand=4, deck=20):
    game = Game()
    game.feed("DebugPrintGame", "GameType=GT_RANKED", "FormatType=FT_STANDARD")
    for i in range(hand + deck + len(played)):
        game.entity(100 + i, 2, 0, "DECK")
    game.start()
    for i in range(hand):
        game.tag(100 + i, "ZONE", "HAND")
    for i, number in enumerate(played):
        ident = 100 + hand + i
        game.power(f"SHOW_ENTITY - Updating Entity={ident} CardID=T_{number}", "    tag=ZONE value=PLAY",
                   "    tag=CARDTYPE value=MINION", "    tag=CONTROLLER value=2")
    for i, number in enumerate(created):
        game.entity(300 + i, 2, number, "PLAY", CARDTYPE="MINION")
    return game.read()


def test_the_guess_follows_the_cards_they_play(store):
    predictor = predict.Predictor(CARDS, store)
    assert predictor.update(opponent()).guesses[0][0] == "Control Warrior"
    result = predictor.update(opponent(played=[5, 7]))
    assert result.guesses[0][0] == "Rush Warrior" and result.guesses[0][1] > 80
    chances = {e.card.name: e.chance for e in result.likely}
    assert chances["Filler B"] > chances["Yeti"] > chances.get("Sweep", 0)


def test_created_cards_do_not_mislead_the_guess(store):
    result = predict.Predictor(CARDS, store).update(opponent(created=[5, 7]))
    assert result.guesses[0][0] == "Control Warrior"


def test_a_board_clear_they_can_afford_is_flagged(store):
    state = opponent()
    result = predict.Predictor(CARDS, store).update(state)
    sweep = next(e for e in result.likely if e.card.name == "Sweep")
    # 2 copies among 24 hidden cards, 4 of them in hand.
    assert sweep.danger == "clear" and sweep.chance == pytest.approx(0.9 * (1 - (20 / 24) ** 2), abs=0.05)
    rows, _ = predict.opponent_rows(state, result, CARDS)
    assert any(r[1].endswith("Sweep") and r[3] == "danger" and r[4].endswith("%") for r in rows)


def test_no_data_means_no_invented_guess():
    result = predict.Predictor(CARDS, meta.MetaStore(CARDS)).update(opponent())
    assert not result.guesses and not result.likely


def test_downloads_happen_once_and_survive_being_offline(tmp_path, monkeypatch):
    calls = []

    def fetch(self, key):
        calls.append(key)
        if len(calls) > 1:
            raise OSError("offline")
        return {"classes": {"Mage": []}}

    monkeypatch.setattr(meta.MetaStore, "_fetch", fetch)
    first = meta.MetaStore(CARDS, tmp_path)
    first._load("standard")
    again = meta.MetaStore(CARDS, tmp_path)
    again._load("standard")
    assert calls == ["standard"] and again.get("standard")["classes"] == {"Mage": []}
    monkeypatch.setattr(meta, "MAX_AGE", -1)
    stale = meta.MetaStore(CARDS, tmp_path)
    stale._load("standard")
    assert len(calls) == 2 and stale.get("standard") is not None
