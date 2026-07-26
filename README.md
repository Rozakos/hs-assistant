# hs-assistant

An overlay that watches your Hearthstone game, tracks your deck and the
matchup, and asks Claude for the best play each turn.

It reads the game's own log files — not the screen — so the card names, mana,
health and board state it works from are exact rather than guessed. It only
ever suggests; it never sends input to the game.

## Setup

```powershell
pip install -r requirements.txt

# 1. Tell Hearthstone to write its game logs (one time)
python main.py --install-logs

# 2. Restart Hearthstone — it only reads log.config at startup

# 3. Confirm everything is wired up
python main.py --check
```

For API mode you also need an Anthropic API key:

```powershell
setx ANTHROPIC_API_KEY "sk-ant-..."   # then reopen the terminal
```

No key? Run coach mode instead — see below.

## Running

```powershell
python main.py            # API mode: Claude writes the plan each turn
python main.py --no-api   # coach mode: no key needed, no API calls
```

The panel docks itself to the edge of the Hearthstone window and matches its
height, so it sits beside the board rather than over it. Drag it by the header
to move it, `–` collapses it, `✕` closes it.

Queue for a game and it picks up your deck automatically. What you get:

- **This turn** — the play as numbered steps with card art. Attacks show
  `minion → target` in red, plays in white, damage arithmetic on the right.
- **Your deck** — what's left, decrementing as you draw.
- **Opponent** — the matched archetype, split into *still to come* (threats in
  red) and *already played* (faded).
- **Hover any row** for the card's full rules text.

The text box takes a specific question — *"do I have lethal?"* — when you want
something other than the default line.

### Coach mode

`--no-api` runs the entire tracker with no key and no API calls. Every state
change writes `state/current.txt`; anything that writes `state/plan.json` drives
the step panel. Use it to verify the tracker before spending tokens — and keep
using it afterwards as the debug view of exactly what the model was told.

## Options

```powershell
python main.py --no-api              # coach mode, no API key needed
python main.py --effort low          # faster suggestions, slightly worse lines
python main.py --effort xhigh        # slower, best lines
python main.py --model claude-sonnet-5
python main.py --refresh-cards       # after a new set releases
python main.py --import-decks <file> # rebuild archetypes from decklists
python main.py --replay <Power.log>  # parse a saved log and dump the state
```

Anything you set in `config.json` (next to `main.py`) persists. Useful knobs:
`use_api`, `effort`, `auto_advise`, `min_seconds_between_calls`,
`overlay_dock` (`left`/`right`/`none`), `capture_calibration`,
`vision_fallback`.

## If the overlay freezes mid-game

**Hearthstone stops writing logs once they hit a size cap — silently.** No
rotation, no error; the feed just ends and the tracker sits on a stale board.
The status bar turns red and tells you when this happens. The only fix is a
full Hearthstone restart.

This project's `log.config` deliberately enables only `Power`, `Decks` and
`LoadingScreen` for that reason. **Don't add `Zone`** — it's bigger than
Power.log, carries nothing Power doesn't, and halves how long you can play
before the cap hits.

## Cost

Your decklist and the coaching instructions are cached, so after the first turn
each request only pays for the board state — a few hundred tokens in, a few
hundred out. `vision_fallback` attaches a screenshot to every request and costs
substantially more; it is off by default and you almost certainly don't need it.

The token counter in the bottom-right of the overlay shows the last request's
usage, including how much was served from cache.

## Keeping archetype detection current

`data/archetypes.json` ships with the 30 Standard archetypes as of 2026-07-17,
built from HSReplay's own signature cores. That's what powers the *"likely still
to come"* prediction — the cards an archetype runs that you haven't seen yet.

The meta rotates, so refresh it periodically. Paste decklists (the
`### Name / # Class: X / <deckstring>` blocks HSReplay and most deck sites
export) into a file and run:

```powershell
python main.py --import-decks decks.txt
```

The importer decodes each deckstring and works out which cards actually
discriminate between archetypes: a card in exactly one archetype of its class
scores 2 points, a card in some but not all scores 1, and a card every
archetype of that class runs is **dropped**. That last rule is the point —
hand-written lists tend to include staples, which makes every archetype match
every opponent.

## Is this allowed?

It sits in the same category as Hearthstone Deck Tracker and similar tools: it
reads the log files Blizzard added `log.config` support for, and it gives you
information and advice. You still make and click every play yourself. Adding
input automation would put it in a different category entirely — don't.

## Development

See `CLAUDE.md` for architecture, module responsibilities, design decisions and
the current status list.
