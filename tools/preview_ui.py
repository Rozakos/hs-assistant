"""Render the overlay with mock game states and screenshot each one.

    xvfb-run -a -s "-screen 0 1920x1400x24 -dpi 96" python tools/preview_ui.py OUT_DIR

Uses data/cards.json for real card ids (art downloads from HearthstoneJSON).
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import ImageGrab  # noqa: E402

from hs_assistant import cards  # noqa: E402
from hs_assistant.overlay import Overlay  # noqa: E402
from hs_assistant.plan import Plan, Step  # noqa: E402

DECK = [
    ("Arcane Intellect", 2), ("Frostbolt", 2), ("Arcane Missiles", 1), ("Acidic Swamp Ooze", 1),
    ("Fireball", 2), ("Polymorph", 1), ("Water Elemental", 2), ("Azure Drake", 2),
    ("Flamestrike", 2), ("Ragnaros the Firelord", 1), ("Archmage Antonidas", 1),
    ("Alexstrasza", 1), ("Pyroblast", 1), ("Chillwind Yeti", 2), ("Mana Wyrm", 2),
    ("Sorcerer's Apprentice", 2), ("Ice Block", 1), ("Loot Hoarder", 2),
]
OPP_UNSEEN = [("Brawl", "danger", "86%"), ("Grommash Hellscream", "danger", "41%"),
              ("Shield Slam", "threat", "90%"), ("Alexstrasza", "threat", "64%"),
              ("Execute", "normal", "100%"), ("Shield Block", "normal", "55%"),
              ("Armorsmith", "normal", "8%")]
HAND = [
    {"known": "", "held": 7, "kept": True}, {"known": "Execute", "held": 5, "kept": True},
    {"known": "", "held": 4}, {"known": "Armorsmith", "held": 2, "created_by": "Stonehill Defender"},
    {"known": "", "held": 1, "created_by": "Stonehill Defender"}, {"known": "", "held": 0},
    {"coin": True, "held": 6},
]
OPP_PLAYED = ["Fiery War Axe", "Acolyte of Pain", "Whirlwind", "Slam"]


def main(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    db = cards.load()

    def card(name: str):
        found = db.by_name(name)
        if found is None:
            raise SystemExit(f"not in data/cards.json: {name}")
        return found

    ui = Overlay(geometry="460x1300+600+20")
    ui.describe_card = lambda card_id: card_id

    def shot(name: str) -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            ui.root.update()
            if not ui.tiles.busy():
                break
            time.sleep(0.02)
        time.sleep(0.1)
        ui.root.update()
        r = ui.root
        x, y = r.winfo_rootx(), r.winfo_rooty()
        ImageGrab.grab((x, y, x + r.winfo_width(), y + r.winfo_height())).save(out / f"{name}.png")
        print(out / f"{name}.png")

    def deck(remove: tuple[str, ...] = ()):
        rows = []
        for name, count in sorted(DECK, key=lambda d: (card(d[0]).cost, d[0])):
            count -= remove.count(name)
            if count > 0:
                rows.append((card(name).card_id, card(name).short(), count, "normal"))
        return rows, f"Frost Burn Mage  —  {sum(r[2] for r in rows)} left"

    def opponent():
        rows = [("", "STILL TO COME", 0, "caption")]
        rows += [(card(n).card_id, card(n).short(), 1, style, pct) for n, style, pct in OPP_UNSEEN]
        rows.append(("", f"PLAYED ({len(OPP_PLAYED)})", 0, "caption"))
        rows += [(card(n).card_id, card(n).short(), 1, "played") for n in OPP_PLAYED]
        return rows, "Control Warrior (83% sure)"

    vitals = dict(my_hp=22, my_armor=0, opp_hp=18, opp_armor=7, mana=7, crystals=7, my_hand=6,
                  opp_hand=5, my_deck=17, opp_deck=15, my_attack=9, opp_attack=12, opp_secrets=0,
                  turn=7, your_turn=True, my_class="MAGE", opp_class="WARRIOR",
                  in_mulligan=False, weapon="")

    # empty
    ui.set_deck([], "")
    ui.set_opponent_cards([], "")
    ui.set_plan(None, db.by_name)
    ui.set_status("Watching logs", "good")
    ui.set_advice("Waiting for a game.\n\nQueue up in Hearthstone and your deck will load "
                  "automatically.", "dim")
    shot("1-empty")

    # normal turn, with long names and notes
    ui.set_vitals(vitals)
    ui.set_matchup("vs Control Warrior (83% sure)  —  18 +7 hp")
    ui.set_status("Advice for turn 7 (3.1s)", "good")
    ui.set_usage("5210 in, 4800 cached / 212 out")
    ui.set_deck(*deck())
    ui.set_opponent_cards(*opponent())
    ui.set_prediction([("Control Warrior", 72), ("Odd Quest Warrior", 18), ("Big Warrior", 6)])
    ui.set_opponent_hand(HAND)
    normal = Plan(
        summary="Freeze the big threat, trade the Yeti, develop Azure Drake",
        source="claude", mana_spent=7, for_turn=7,
        watch_for=["Brawl", "Shield Slam", "Grommash Hellscream"],
        steps=[
            Step("play", "Frostbolt", "Grommash Hellscream", "freeze it"),
            Step("attack", "Chillwind Yeti", "Acolyte of Pain", "they draw one, still worth it"),
            Step("play", "Azure Drake", "", "draws a card"),
            Step("hero_power", "Fireblast", "face"),
            Step("attack", "Ragnaros the Firelord", "Alexstrasza the Life-Binder, Warden of All",
                 "very long target name stress test here"),
            Step("end_turn", ""),
        ],
    )
    ui.set_plan(normal, db.by_name)
    ui.set_advice("Keep the Flamestrike for their Armorsmith board. Do not overextend into Brawl.")
    ui.set_thinking(True, "Claude is thinking")
    shot("2-turn")
    ui.set_thinking(False)

    # a card drawn, plus a draft
    ui.set_deck(*deck(remove=("Pyroblast", "Frostbolt")))
    draft = Plan(summary="Fireball the Acolyte, then Water Elemental", source="local",
                 provisional=True, mana_spent=8, for_turn=8,
                 steps=[Step("play", "Fireball", "Acolyte of Pain"), Step("play", "Water Elemental")])
    draft._status = "draft"
    ui.set_plan(draft, db.by_name)
    ui.set_vitals({**vitals, "your_turn": False, "mana": 0, "opp_secrets": 2, "my_hp": 9,
                   "weapon": "Fiery War Axe (3/2)"})
    ui.set_advice("", "")
    shot("3-draft-drawn")

    # lethal
    ui.set_deck(*deck(remove=("Pyroblast", "Frostbolt", "Fireball", "Fireball")))
    lethal = Plan(
        summary="Lethal: 18 damage through 7 armour", source="local", lethal=True, mana_spent=10,
        for_turn=9, steps=[
            Step("attack", "Water Elemental", "face", "3 damage"),
            Step("play", "Fireball", "face", "6 damage"),
            Step("play", "Fireball", "face", "6 damage"),
            Step("play", "Frostbolt", "face", "3 damage"),
        ])
    ui.set_plan(lethal, db.by_name)
    ui.set_vitals({**vitals, "opp_hp": 14, "opp_armor": 4, "mana": 10, "crystals": 10,
                   "my_attack": 18, "turn": 9})
    ui.set_status("Quick plan ready", "good")
    shot("4-lethal")

    ui._toggle_collapse()
    shot("5-collapsed-lethal")
    ui.set_plan(normal, db.by_name)
    shot("6-collapsed")
    ui._toggle_collapse()

    # mulligan
    mulligan = Plan(
        summary="Keep the cheap curve, throw back the heavy cards", source="local", for_turn=0,
        steps=[Step("keep", "Mana Wyrm", "", "your best one-drop"),
               Step("keep", "Frostbolt", "", "early removal"),
               Step("toss", "Ragnaros the Firelord", "", "far too slow"),
               Step("toss", "Archmage Antonidas")])
    ui.set_plan(mulligan, db.by_name)
    ui.set_vitals({**vitals, "opp_hp": 30, "opp_armor": 0, "my_hp": 30, "mana": 0, "crystals": 0,
                   "my_attack": 0, "opp_attack": 0, "turn": 0, "my_hand": 4, "opp_hand": 3,
                   "my_deck": 26, "opp_deck": 27, "in_mulligan": True, "your_turn": False})
    ui.set_deck(*deck())
    ui.set_opponent_cards([], "")
    ui.set_prediction([], "Arena: no fixed deck")
    ui.set_opponent_hand([{"held": 0, "kept": True}] * 3 + [{"coin": True}])
    ui.set_matchup("vs Warrior")
    ui.set_status("Game started", "good")
    shot("7-mulligan")

    # a shorter game window, lethal and not, with a full enemy hand
    ui.root.geometry("460x1000+600+20")
    ui.set_vitals(vitals)
    ui.set_plan(normal, db.by_name)
    ui.set_advice("Keep the Flamestrike for their Armorsmith board.")
    ui.set_opponent_cards(*opponent())
    ui.set_prediction([("Control Warrior", 72), ("Odd Quest Warrior", 18)], "")
    ui.set_opponent_hand(HAND + HAND[:3])
    shot("8-1000px")
    ui.set_plan(lethal, db.by_name)
    shot("9-1000px-lethal")

    # the small fallback window, not docked
    ui.root.geometry("380x760+600+20")
    ui.set_vitals(vitals)
    ui.set_plan(normal, db.by_name)
    ui.set_opponent_cards(*opponent())
    shot("10-narrow")

    ui.root.destroy()

    # with Mira: no chat, chance to win, the whole turn, their hand and answers
    ui = Overlay(geometry="460x1300+600+20", on_mira=lambda: None)
    ui.describe_card = lambda card_id: card_id
    ui.set_vitals(vitals)
    ui.set_status("Legend · whole turn checked", "good")
    ui.set_deck(*deck())
    ui.set_opponent_cards(*opponent())
    ui.set_prediction([("Control Warrior", 72), ("Odd Quest Warrior", 18)],
                      "This deck wins 52% of its ladder games")
    guessed = [dict(slot) for slot in HAND]
    guessed[0]["guesses"] = [("Brawl", .41), ("Shield Slam", .2)]
    guessed[2]["guesses"] = [("Shield Slam", .24), ("Execute", .1)]
    ui.set_opponent_hand(guessed)
    ui.set_win([(1, .5), (3, .47), (5, .55), (7, .41), (9, .38), (11, .52), (11, .56), (13, .63)])
    turn = Plan(
        source="mira", for_turn=13, more=True, reply_damage=6.2,
        steps=[Step("play", "Azure Drake", "", "Hand #4, between Chillwind Yeti and Mana Wyrm"),
               Step("attack", "Chillwind Yeti", "enemy Acolyte of Pain"),
               Step("hero_power", "Fireblast", "face")],
        others=[("Play Water Elemental", -.004), ("Play Frostbolt  →  enemy Acolyte of Pain", -.031),
                ("End turn", -.14)],
        replies=[("Brawl", .44), ("Shield Slam", .31), ("Execute", .12)])
    ui.set_plan(turn, db.by_name)
    shot("11-mira-turn")
    ui._toggle_collapse()
    shot("12-mira-collapsed")
    ui._toggle_collapse()
    ui.root.geometry("460x1000+600+20")
    shot("13-mira-1000px")
    ui.root.geometry("380x760+600+20")
    shot("14-mira-narrow")
    ui.root.geometry("460x1000+600+20")
    ui.set_plan(Plan(source="mira", for_turn=13,
                     steps=[Step("pick", "Azure Drake", "", "With Persisting Horror, card 2 of 3")],
                     choices=[("Mana Wyrm", "Well Rested", .31), ("Azure Drake", "Persisting Horror", .6),
                              ("Water Elemental", "", .09)]), db.by_name)
    shot("16-mira-choice")
    ui.set_status("Game lost", "bad")
    ui.set_plan(Plan(
        source="review", summary="Your costliest moves (23 moves checked)",
        steps=[Step("play", "Flamestrike", "", "Turn 5, about 12% worse than: Play Azure Drake"),
               Step("attack", "Chillwind Yeti", "face",
                    "Turn 7, about 6% worse than: Chillwind Yeti  →  enemy Acolyte of Pain")]), db.by_name)
    shot("15-mira-review")
    ui.root.destroy()


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "ui-shots"))
