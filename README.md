# hs-assistant

An overlay that watches your Hearthstone game and tells you the best play it can
find, what deck you are probably facing, and what they may be holding.

It reads the game's own log files, not the screen, so the cards, mana, health
and legal moves it works from are exact. It only ever suggests; it never sends
input to the game.

- **Instant plan.** Worked out on your PC within milliseconds of every change,
  with a big LETHAL banner when a kill is certain.
- **Opponent.** Likely deck with a percentage, chance per card to be in their
  hand, how long they have held each card, and everything they have played.
- **Mulligan.** Keep or toss, from this week's results where there are enough.
- **Ask Claude** for a second opinion when a turn is hard. Optional.

## Setup

```powershell
pip install -r requirements.txt

# 1. Tell Hearthstone to write its game logs (one time)
python main.py --install-logs

# 2. Restart Hearthstone — it only reads log.config at startup

# 3. Confirm everything is wired up
python main.py --check
```

Asking Claude is optional. If you use Claude Code on this PC and are logged in,
it works as it is and counts against your plan's normal limits. To use the API
instead:

```powershell
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

## Running

Double-click `start.bat`, or:

```powershell
python main.py            # instant plan; Claude only when you press Ask
python main.py --no-api   # never call Claude
```

The panel docks itself to the edge of the Hearthstone window and matches its
height, so it sits beside the board rather than over it. Drag it by the header
to move it, `–` collapses it, `✕` closes it.

Queue for a game and it picks up your deck automatically. What you get:

- **This turn**: numbered steps with card art, in the order to click them.
- **Opponent**: likely deck, their hand card by card, what may be coming (board
  clears and burst they can afford next turn are marked in red), and what they
  have played.
- **Your deck**: what is left, counting down as you draw.
- **Hover any row** for the card's full text.

"Judge yourself" names cards the instant plan cannot read. Percentages are
estimates from public statistics, not knowledge.

The text box takes a specific question — *"do I have lethal?"* — when you want
something other than the default line. It is there only without Mira, which is not
a language model and has nothing to say to typed questions.

### Mira (optional local HearthMagician advice)

With HearthMagician installed, check **Auto Mira** for a new suggestion after
each move on your Standard turns, and for your opening hand. Set
`"mira_auto": true` in config.json to start with it checked. **Ask Mira** requests
one by hand. The first request loads the model. The quick plan stays visible while
Mira runs, and a confirmed lethal keeps priority. If the board or legal moves
change, the assistant drops the old answer.

What she adds to the panel:

- **Chance to win**, how it moved since your last turn, and its line over the match.
- **The whole turn** as steps, the first one bright. "Then look again" means the
  turn goes on with a card that is not known yet.
- **Other first moves** and how much chance to win each would cost.
- **Where a minion goes**, in words and as a green mark in the gap on the board.
- **They may answer with**: the cards that came up most in her simulated replies,
  and the damage you would take on average.
- **Mira's guess** at the face-down cards in their hand. Modest: over recorded
  matches her first guess was right 15% of the time, one of six 30%.
- **Mulligan** card by card, averaged over the decks that class plays.
- **Match review** at the end: the moves that cost 3% or more. Only moves the
  search looked at are counted.

The chance to win is the network's own estimate. The search's figure runs too high,
so it is used only to compare moves with each other.

To enable the button on another PC, put the official `ema1301.pt` release in
the trusted HearthMagician checkout's `weights` folder, install its
`requirements.txt` in the assistant's virtual environment, and set
`"hearthmagician_dir": "C:/path/to/HearthMagician"` in `config.json`.
The assistant imports Python code from that checkout and verifies the model
checksum. The offline browser server can be closed.

The first suggestion uses the 37.2.2 direct policy on an encoding of what you can
see: both boards, hands, effects, secrets, and what was played before. It skips
unsupported choices and leaves features the log does not show at zero.

**Graphics card.** `"mira_device"` is `"auto"`: Mira uses the graphics card when
torch can, else the processor; `"cpu"` and `"gpu"` force one. `start.bat` prefers
the environment `%LOCALAPPDATA%\mira-gpu` when it exists. To make it for an AMD
RX 9070 XT (about 1.5 GB to download), with this folder's other packages in it too:

    py -3.12 -m venv %LOCALAPPDATA%\mira-gpu
    %LOCALAPPDATA%\mira-gpu\Scripts\pip install anthropic mss requests Pillow numpy
    %LOCALAPPDATA%\mira-gpu\Scripts\pip install "torch[device-gfx1201]==2.12.0+rocm7.14.1" --index-url https://repo.amd.com/rocm/whl-multi-arch/

On the same 39 positions both gave the same answers; direct advice took 0.03 s
instead of 0.15-0.2 s, the search 0.25 s instead of 0.6 s (worst 1.5 s, not 5.7 s).
`mira_server.py` turns off two attention kernels that fail in that build.

Discover and other "pick one" screens get direct advice (no search), and each half
of a Choose One card is a move of its own. Titans are not covered: the simulator
has none, and none are in Standard.

To train the network further on your own card, run `tools/hearthmagician/train.py` inside a separate
HearthMagician checkout with a recipe. It continues from the last saved round after every stop. On an AMD
card turn off the fused attention kernels in the trainer as well (see `hs_assistant/mira_server.py`).

With `"mira_legend": true`, the local coach worker refines that move with
HearthMagician's Legend preset (whole-turn search and sampled replies, twice as
many on a graphics card). Without it there is no turn plan, no other moves, no
answers and no review. This requires the HearthMagician checkout changed as
`tools/hearthmagician/README.md` says. Build `exp/Experiment.csproj` in Release
with output `exp/bin/Coach` using the SDK at `%USERPROFILE%\.dotnet\hearthmagician`.
The assistant checks the result against the current position before displaying it.
Search skips weapons, secrets, locations (quests and auras are fine), unmatched
deck counts and positions whose tracked actions cannot be reproduced. Reconstructed
positions approximate history, buffs and hidden information. The simulator uses
class-matched deck templates and the tracked remaining cards. One worker process
stays running; each position gets its own numbered request and a fresh game. A
search that takes more than 15 seconds (45 for the first one) is dropped and the
process replaced; after five failures in a row Legend stays off until the app is
restarted. Rebuild `exp/bin/Coach` whenever `tools/hearthmagician/Coach.cs`
changes. See `state/app.log` for results and failures.

Marks on the game: a green ring on what to use, a gold arrow and ring on the
target, the card's place in hand, and PLAY when there is nothing to aim at.
On a Discover or other "pick one" screen, a gold frame and PICK mark the card to
take, and every card shows how much Mira prefers it. A green bar between your minions is
where a new one goes. `python tools/preview_marks.py DIR`
renders the marks over a sketch of the board.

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
python main.py --model claude-sonnet-5-6
python main.py --unlimit-logs        # remove Hearthstone's log size cap
python main.py --refresh-cards       # after a new set releases
python main.py --import-decks <file> # rebuild archetypes from decklists
python main.py --replay <Power.log>  # parse a saved log and dump the state
```

Anything you set in `config.json` (next to `main.py`) persists. Useful knobs:
`use_claude` (`ask`/`auto`/`off`), `claude_via` (`auto`/`api`/`claude_code`),
`model`, `effort`, `overlay_dock` (`left`/`right`/`none`), `overlay_opacity`,
`capture_enabled` (screen recording, off by default), `vision_fallback`.

## If the overlay freezes mid-game

**Hearthstone stops writing logs once they hit a size cap — silently.** No
rotation, no error; the feed just ends and the tracker sits on a stale board.
The status bar turns red and tells you when this happens. The only fix is a
full Hearthstone restart. `python main.py --unlimit-logs` removes the cap for
good, as Hearthstone Deck Tracker does.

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

## Where the predictions come from

Deck and card statistics are the public ones from
[Firestone](https://www.firestoneapp.com/), an open Hearthstone companion app.
They are downloaded at most once a day and kept in `data/meta/`. Offline, the
last copy is used. For modes without statistics, the older
`data/archetypes.json` takes over; `python main.py --import-decks <file>`
rebuilds that one from pasted decklists.

## Is this allowed?

It sits in the same category as Hearthstone Deck Tracker and similar tools: it
reads the log files Blizzard added `log.config` support for, and it gives you
information and advice. You still make and click every play yourself. Adding
input automation would put it in a different category entirely — don't.

## Development

See `CLAUDE.md` for architecture, module responsibilities, design decisions and
the current status list.
