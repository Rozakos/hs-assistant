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
something other than the default line.

### Mira (optional local HearthMagician advice)

With HearthMagician installed, check **Auto Mira** for a new suggestion after
each move on your Standard turns. Set `"mira_auto": true` in config.json to start
with it checked. **Mira** also requests one move manually. The first request
loads the model on CPU. The quick plan stays visible while Mira runs, and a confirmed lethal
keeps priority. If the board or legal moves change, the assistant drops the
old answer.

To enable the button on another PC, put the official `ema1301.pt` release in
the trusted HearthMagician checkout's `weights` folder, install its
`requirements.txt` in the assistant's virtual environment, and set
`"hearthmagician_dir": "C:/path/to/HearthMagician"` in `config.json`.
The assistant imports Python code from that checkout and verifies the model
checksum. The offline browser server can be closed.

The first suggestion uses the 37.2.2 direct policy with an approximate encoding
of visible entities and legal targets. It skips unsupported choices and leaves
missing features at zero.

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

With `"mira_legend": true`, the local coach worker can refine that move with
HearthMagician's Legend preset (whole-turn search and 16 sampled replies).
This requires the modified HearthMagician checkout with `exp/Coach.cs` and
the stdin branch in `AutoStonePlay.cs`. Build `exp/Experiment.csproj` in Release
with output `exp/bin/Coach` using the SDK at `%USERPROFILE%\.dotnet\hearthmagician`.
The assistant checks the result against the current position before displaying it.
It shows one move at a time. Search skips weapons, secrets, locations, unmatched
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
Mira does not choose where a minion goes, and does not suggest Choose One cards,
Titan abilities or answers to a Discover. `python tools/preview_marks.py DIR`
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
