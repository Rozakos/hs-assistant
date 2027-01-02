"""What a card certainly does the moment you play it.

Only effects that can be read off the text without judgement are modelled:
plain damage, area damage, destroy, armor, healing, draw. Anything
conditional ("if", "for each", Combo, random targets, Discover) is reported as
unsure, so the planner never counts it towards a kill.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from functools import lru_cache

from .cards import Card, clean_card_text

ANY = "any"
MINION = "minion"
ENEMY_MINION = "enemy_minion"
ENEMY_HERO = "enemy_hero"
ALL_ENEMIES = "all_enemies"
ALL_ENEMY_MINIONS = "all_enemy_minions"
ALL_MINIONS = "all_minions"

TARGETED = {ANY, MINION, ENEMY_MINION}
AREA = {ALL_ENEMIES, ALL_ENEMY_MINIONS, ALL_MINIONS}


@dataclass(frozen=True)
class Effect:
    kind: str
    """damage | destroy | armor | heal | draw | hero_attack"""
    amount: int = 0
    """-1 for hero_attack: as much as the minion's own attack."""
    scope: str = ""
    spell_damage: bool = False
    """Printed as $N: Spell Damage adds to it."""


@dataclass(frozen=True)
class Reading:
    effects: tuple[Effect, ...] = ()
    complete: bool = True
    """False when the card does something on play that is not modelled."""
    draws_hand_away: bool = False


# Words that make an effect depend on something we cannot see or predict.
_UNSURE = re.compile(
    r"\b(if|for each|random|randomly|discover|unless|instead|equal to|"
    r"twice|repeat|either|choose|split|up to|other than|adjacent|next to|"
    r"undamaged|damaged|frozen|its|costs?)\b",
    re.I,
)
# Text behind these does not happen on play.
_LATER = re.compile(
    r"^(deathrattle|at the (start|end)|after|whenever|when|while|spellburst|"
    r"inspire|frenzy|overkill|honorable kill|secret|quest|infuse|corrupt|combo|"
    r"outcast|kindred|finale|overheal|manathirst|quickdraw|excavate|"
    r"start of game|passive|aura|your|each turn|imbue)\b",
    re.I,
)

_DAMAGE = re.compile(
    r"^(?:and )?deal (?P<d>\$?)(?P<n>\d+) damage"
    r"(?: to (?P<to>the enemy hero|all enemy minions|all enemies|all minions|"
    r"an enemy minion|a minion|a character|an enemy))?$",
    re.I,
)
_DESTROY = re.compile(r"^destroy (an enemy minion|a minion)$", re.I)
_ARMOR = re.compile(r"^(?:gain |\+\$?[ad]?)(\d+) armor$", re.I)
# Hero Powers are printed as "+$a1 Attack this turn."
_HERO_ATTACK = re.compile(
    r"^(?:give your hero )?(?:\+\$?a?(?P<n>\d+)|(?P<own>this minion's)) attack this turn$", re.I)
_HEAL = re.compile(r"^restore #?(\d+) health(?: to your hero)?$", re.I)
_DRAW = re.compile(r"^draw (a|\d+) (?:cards?|minions?|spells?|weapons?)$", re.I)

_SCOPE = {
    None: ANY,
    "a character": ANY,
    "an enemy": ANY,
    "the enemy hero": ENEMY_HERO,
    "all enemy minions": ALL_ENEMY_MINIONS,
    "all enemies": ALL_ENEMIES,
    "all minions": ALL_MINIONS,
    "an enemy minion": ENEMY_MINION,
    "a minion": MINION,
}

_KEYWORDS = re.compile(
    r"^(taunt|rush|charge|divine shield|stealth|windfury|mega-windfury|lifesteal|"
    r"poisonous|reborn|elusive|tradeable|spell damage \+\d+|overload:? \(?\d+\)?|"
    r"colossal \+\d+|echo|twinspell|dormant.*|magnetic|forge.*|miniaturize|"
    r"gigantify|starship piece|venomous|immune while attacking)$",
    re.I,
)


@lru_cache(maxsize=4096)
def _read(card_type: str, text: str) -> Reading:
    text = clean_card_text(text).replace("\u00a0", " ")
    if not text:
        return Reading()
    # A quoted text or a Reward belongs to a later moment, not to this play.
    now = re.sub(r"\bReward:.*|[\"\u201c].*?[\"\u201d]", "", text, flags=re.I | re.S)
    if now != text:
        return replace(_read(card_type, now), complete=False)

    if card_type == "HERO_POWER":
        text = re.sub(r"^Hero Power\s*", "", text, flags=re.I)

    if card_type in ("MINION", "WEAPON", "HERO"):
        # Only the Battlecry happens now; everything else is on the body.
        match = re.search(r"Battlecry(?: and Deathrattle)?:\s*(.*)", text, re.I)
        if not match:
            return Reading()
        text = match[1]

    effects: list[Effect] = []
    complete = True
    for raw in re.split(r"[.!]\s*|\n", text):
        sentence = raw.strip().strip(",")
        if not sentence or _LATER.match(sentence):
            continue
        # "Taunt, Rush" style keyword lists carry no effect on play.
        if all(_KEYWORDS.match(p.strip()) for p in sentence.split(",")):
            continue
        # "Deal 3 damage to a minion and draw a card" is two clauses.
        clauses = re.split(r"\s+and\s+(?=(?:deal|draw|gain|restore|destroy)\b)", sentence, flags=re.I)
        for clause in clauses:
            effect = None if _UNSURE.search(clause) else _clause(clause.strip())
            if effect is None:
                complete = False
            else:
                effects.append(effect)
    return Reading(tuple(effects), complete)


def _clause(clause: str) -> Effect | None:
    match = _DAMAGE.match(clause)
    if match:
        to = match["to"].lower() if match["to"] else None
        return Effect("damage", int(match["n"]), _SCOPE[to], bool(match["d"]))
    match = _DESTROY.match(clause)
    if match:
        return Effect("destroy", scope=ENEMY_MINION if "enemy" in match[1].lower() else MINION)
    match = _ARMOR.match(clause)
    if match:
        return Effect("armor", int(match[1]))
    match = _HERO_ATTACK.match(clause)
    if match and (match["own"] or clause[0] == "+" or "hero" in clause.lower()):
        return Effect("hero_attack", -1 if match["own"] else int(match["n"]))
    match = _HEAL.match(clause)
    if match:
        return Effect("heal", int(match[1]))
    match = _DRAW.match(clause)
    if match:
        return Effect("draw", 1 if match[1].lower() == "a" else int(match[1]))
    return None


def read(card: Card | None) -> Reading:
    """The certain, immediate effects of playing `card`."""
    if card is None:
        return Reading(complete=False)
    if card.card_type == "LOCATION":
        return Reading(complete=False)
    return _read(card.card_type, card.text or "")
