# hs-assistant

A Hearthstone assistant that reads the game's own logs, tracks your deck and the
matchup, and gives you the best line each turn. Advisory only — it never sends
input to the game.

## Read this first

**This is not a screen-scraper.** Hearthstone writes a complete, structured
game-state stream to `Power.log` once a `log.config` file is installed. Every
card ID, zone change, mana crystal, health total and mulligan is in there,
exactly. Anything that looks like it needs OCR is almost certainly already in
the log — check `powerlog.py` and `gamestate.py` before reaching for the
screen. Screen capture exists here as a recording artifact, an optional vision
fallback, and a source of calibration frames — **not** as the state source.

## Environment (this machine)

| Thing | Value |
| --- | --- |
| Hearthstone install | `D:\Blizzard\Hearthstone` (found via the uninstall registry key) |
| Logs | `D:\Blizzard\Hearthstone\Logs\Hearthstone_<timestamp>\` |
| log.config target | `%LOCALAPPDATA%\Blizzard\Hearthstone\log.config` |
| Python | 3.12.10 |
| Deps | `anthropic`, `mss`, `requests`, `Pillow`, stdlib `tkinter` |
| Venv | `.venv/` — needed for `sim/` (`numpy`, `torch` 2.13 CPU, no GPU here) |
| Display | 3440×1440 ultrawide, single monitor |

`Config._find_hearthstone_install()` reads the registry, so the path is not
hardcoded — it works on another machine without edits.

## ⚠️ The log size cap — the most important operational fact

**Hearthstone stops writing logs once they hit a size cap. Silently.** No
rotation, no new file, no error, no process restart. The game keeps running and
the feed simply ends, which looks exactly like the tracker freezing.

This bit us mid-session: `Zone.log` reached ~10 MB and both it and `Power.log`
stopped at the same second. `Zone` was enabled "for cheap sanity checks" and is
*larger than Power.log* while carrying nothing Power doesn't.

Consequences baked into the code:

- `logconfig.SECTIONS` is **`Power`, `Decks`, `LoadingScreen`** only. Do not add
  `Zone` back. Every enabled section eats the same budget.
- `logconfig.is_installed()` requires an **exact** match, not a superset — an
  extra section counts as "not installed" so it gets cleaned up.
- `app._check_log_stalled()` turns the status bar red when Power.log has been
  quiet for 90s during a game, rather than letting the overlay sit on a stale
  board.

The only fix once it happens is a full Hearthstone restart.

## Architecture

```
Decks.log ──► decks.DeckWatcher ──► TrackedDeck ─────────────┐
                                                             │
Power.log ──► logreader.LogTailer ──► powerlog ──► gamestate.GameState
                                                             │
   public statistics ──► meta.MetaStore ──► predict.Predictor ──► Matchup
     (once a day)                                            │
                                                             ▼
                      planner.quick_plan  (solver + effects, ~1 ms)
                                                             │
                                       local Plan, shown at once
                                                             │
        on Ask (or each turn, if set) ──► advisor.Advisor ──► Claude ──► Plan
                                                             ▼
        snapshot.write() ──► state/current.txt      overlay.Overlay + ingame
```

`app.Assistant` owns all of it and drives one non-blocking `tick()` from the
tkinter event loop. The local plan always shows first. A Claude answer replaces
it only while the board it was asked about is still the board on the table.

## Module map

| File | Responsibility |
| --- | --- |
| `config.py` | Paths, model, capture and overlay settings. Registry lookup for the install dir. `config.json` overrides, then env vars. |
| `logconfig.py` | Writes `log.config`. See the size-cap section above. |
| `cards.py` | HearthstoneJSON card DB → `data/cards.json`, refreshed every 7 days. Lookup by card id, dbfId **and name**. |
| `deckstring.py` | Base64 + varint deckstring decoder, including sideboards. |
| `logreader.py` | Tails a log file, follows session-folder rotation, handles truncation. |
| `powerlog.py` | Line → `Event`. Indentation-sensitive: tag lines attach to the preceding entity block. |
| `gamestate.py` | `Event` → queryable state: zones, mana, health, board, secrets, hand, deck depletion, mulligan. |
| `decks.py` | Parses `Decks.log`; `TrackedDeck.remaining()` does the "cards left" math. |
| `effects.py` | Card text → the effects that are certain (damage, destroy, armour, heal, draw). `complete=False` when any part of the text is not understood. |
| `planner.py` | The instant plan: affordable card combinations × `solver`, scored. Also the mulligan. |
| `meta.py` | Downloads and boils down Firestone's public statistics, at most daily, on its own thread. |
| `predict.py` | Opponent deck guess, per-card chance to be in hand, rows and hand slots for the overlay. |
| `matchup.py` | `Matchup`, and the old rule-based archetype scoring: the fallback when no statistics are available. |
| `claude_cli.py` | Runs the `claude` command as the second route to Claude, on the user's own login. |
| `theme.py` | Overlay colours, fonts and sizes. |
| `importer.py` | Builds `data/archetypes.json` from pasted decklists. Works out signature vs common cards itself. |
| `advisor.py` | Builds the prompt, calls Claude with **structured output**, writes the resulting `Plan`. |
| `solver.py` | Search over this turn's attack orders, weapon included. Lethal first, then trades. See below. |
| `plan.py` | `Plan`/`Step` model + JSON schema. The contract between advisor and UI. |
| `mira.py` | Optional HearthMagician advice: board → network sample, `Decision` (a move) and `Mulligan` requests, and the one long-lived search worker. Needs `tools/hearthmagician/`. See below. |
| `mira_server.py` | Starts HearthMagician's inference server with the attention kernels that work on AMD. |
| `snapshot.py` | Renders state to `state/current.txt`. Powers coach mode and is the debug view of what the model was told. |
| `art.py` | Card tiles from HearthstoneJSON's CDN, cached to `data/tiles/`, downloaded on worker threads. |
| `capture.py` | `mss` screenshots; ring buffer plus per-turn calibration frames. |
| `overlay.py` | Frameless always-on-top tkinter window: plan, deck, opponent, tooltips. |
| `app.py` | Orchestrator; owns the tick loop. |
| `main.py` | Entry point and CLI. |

## Key implementation decisions

- **Local player detection** (`gamestate._maybe_identify_local_player`): the
  opponent's hand entities are created with an empty `CardID`; yours arrive
  fully identified. The first revealed card in hand settles which player you
  are. Don't replace this with account-ID matching — it's more fragile.
- **Hero entity** (`gamestate.hero`): `HERO_ENTITY` arrives as a **tag line
  inside the `Player` block**, not as a later `TAG_CHANGE`. Read it off the
  player entity; the cached id is only a fallback.
- **Deck depletion** (`Entity.from_deck`): an entity is flagged when first seen
  in `DECK`. Only flagged entities count against the decklist, so Discover
  picks and tokens don't wrongly decrement it.
- **Committed vs offered** (`COMMITTED_ZONES`): opponent cards only count as
  "played" from `PLAY`/`GRAVEYARD`/`SECRET`. `SETASIDE` holds Discover options
  — counting those would skew archetype matching with cards they were merely
  shown.
- **Hand order matters**: `describe_state` numbers the hand and marks
  `<-- OUTCAST POSITION`, because Outcast only triggers from the leftmost or
  rightmost card and the model otherwise assumes it can choose.
- **Structured output**: the advisor uses `output_config.format` with
  `plan.PLAN_SCHEMA`. The schema has **no field for alternatives**, so "give me
  one line, not options" is enforced structurally rather than by prompt alone.
  `mana_spent` is explicit so over-spend is visible.
- **Prompt caching**: system prompt is two blocks — instructions and your
  decklist — with `cache_control` on the second. Watch `Advice.cached_tokens`;
  if it stays 0 across turns something is mutating the prefix.
- **Overlay docks to the game** (`app._pump_dock`): snapped to the Hearthstone
  window's edge, matching its height, re-checked every 1.5s. Deliberately
  *beside* and not *on top* — the failure mode of a true in-game overlay is
  covering the card it just told you to click.
- **Non-blocking**: `tick()` never blocks. Claude calls run on a worker thread
  and post back through a queue.

## The combat solver (`solver.py`)

Every expensive coaching mistake in this project was arithmetic, not judgement:
a lethal called through five aura-granted Taunts, Rush minions pointed at the
face. Those are not opinions, so they are no longer left to one.

`solve_state()` searches attack orders with Taunt, Rush, Divine Shield, Reborn,
Poisonous, Lifesteal, Windfury, dormancy, immunity and the hero's weapon
enforced, and its verdict goes into the prompt as `SOLVED COMBAT`. Two
objectives, in order:

1. **Lethal** — `lethal_attacks()`; ignore what dies getting there.
2. **Otherwise** — trade value against face damage, with weights the planner
   sets from both life totals. Break-even trades are declined.

It is a layered search with merged states and a beam: exact on ordinary boards,
and capped so that a full 7 v 7 board cannot stall the overlay. An earlier
version walked attackers in one fixed order and missed kills where the minion
that clears the Taunt came later in the list; `test_core.py` pins that.

Taunt is re-checked *at the moment of each attack*, so killing the last Taunt
mid-sequence correctly opens the face for attackers that have not swung yet.
That ordering is why it is a search and not a sum.

## Legal moves come from the game

`GameState.DebugPrintOptions()` in Power.log is Hearthstone's own list of what
may be played or attacked with, the legal targets, and the reason for each
refusal. `GameState.options` holds it from when it is printed until the next
change, and while it is there it **overrides** anything we worked out from tags.
Compared over three recorded games it caught real mistakes: fresh Rush minions
were shown as unable to attack.

A read can end in the middle of that list, so the parser keeps a block open
until the next one starts (`PowerLogParser.flush` emits without closing).

## The instant plan (`planner.py`)

Rules that keep it honest:

- **Lethal is only announced when every point is certain**: board, weapon,
  Charge, and burn whose text `effects.py` fully understands.
- What could spoil a kill counts against it: healing from Lifesteal Taunts, any
  Deathrattle on a Taunt that is not plainly harmless (`solver.risky_death`),
  Charge minions that spare heroes, a frozen hero. With a secret or a guarding
  minion in play it says "enough damage to win, unless ..." instead of LETHAL.
  `test_core.py` replays every kill found on random boards under plain rules
  and searches small boards exhaustively for missed ones.
- A targeted card it cannot read is not played for you. It is named under
  "Judge yourself".
- Costs are the live `COST` tag, never the printed cost.
- It replans on every change, so a random result or a draw just gives a new
  plan. Median 1 ms, worst 67 ms over 121 positions from real games.

## Mira (`mira.py`, `tools/hearthmagician/`)

- `decision()` / `mulligan()` build a request; `Policy.judge()` scores it (move,
  chance to win, their hand) in ~30 ms; the search worker then returns a turn,
  which `Decision.line()` turns into a `Plan`. `app._mira_now()` is the one test
  for "is this answer still about the board on the table".
- **Show the network's chance to win, not the search's.** Against eight recorded
  matches the search was far too optimistic (mean .67 where the network said .53).
  Differences between searched moves are fine.
- A fact missing from our sample costs accuracy silently. Adding the real ones
  (mana cap, tribes, earlier plays, deaths, effects) took the log loss of the
  chance to win from .72 to .65. Slots the trained layout lists as unused must stay 0.
- The review compares the move sent (`powerlog` event `sent`) with the last search
  *before* the state changes. A move the search never looked at counts as unknown.
- Quests and timed auras sit in the SECRET zone without being secrets: use
  `state.secrets()` / `state.quests()`, never the zone.
- A choice is announced seconds before its cards appear; draw only once
  `state.choice_shown` is set (`ChoiceCardMgr … BEGIN`).
- Placing a minion in the simulator sets off what entering play does, so Coach.cs
  places the whole board first and writes the numbers afterwards.
- Hearthstone fills the window height at every shape; a window narrower than 16:9
  loses the sides. Measure offsets in window heights from the centre.
- With `mira_device` "auto", two Python processes that open the GPU in the same
  second can make one fall back to the processor.

## Predicting the opponent (`predict.py`)

Every published list of their class is weighed by how often it is played and
how well it explains the cards seen so far. Only cards that **started in their
deck** count (`Entity.original`), so Discovered and created cards cannot mislead
it. The same weights give each card's chance to be in hand, from the copies
left, their hidden hand cards and their deck size.

Measured on Standard by hiding a real list and revealing some of its cards
(the hidden list itself was left out of the data):

| Cards seen | Right deck first | In the top three |
| --- | --- | --- |
| 0 | 50% | 83% |
| 2 | 75% | 90% |
| 4 | 83% | 96% |
| 8 | 91% | 98% |

Arena has no decks to guess, so it shows how common each card is there.
Statistics: [Firestone](https://www.firestoneapp.com/) (`static.zerotoheroes.com`).
Cached in `data/meta/`, at most one download a day per mode.

## The simulator (`sim/`)

A headless, deterministic Hearthstone for self-play training. No graphics, no
network — a game costs microseconds, so thousands run in parallel.

| File | Responsibility |
| --- | --- |
| `sim/game.py` | Engine: mana, fatigue, Taunt/Rush/Charge, Divine Shield, Lifesteal, Windfury, dormancy, weapons, battlecries, deathrattles, hero powers, armor. Plus `clone()`. |
| `sim/cards.py` | Card defs as data + effect primitives. Two decklists. |
| `sim/agents.py` | `RandomAgent`, `GreedyAgent` — the baselines to beat. |
| `sim/arena.py` | Parallel match runner. `python -m sim.arena --games 20000` |
| `sim/importer.py` | Auto-imports playable cards from the real DB; reports per-deck coverage. |
| `sim/features.py` | Position → 39-float vector, always from one player's perspective. |
| `sim/decks.py` | Real decklists from HSReplay + per-deck coverage report. |
| `sim/_receiver.py` | One-shot localhost endpoint for getting scraped data out of the browser. |
| `sim/learn.py` | Self-play training. `python -m sim.learn --deck-a void_dh --deck-b face_hunter` |

**Throughput: ~3,600 games/sec on 12 workers.** Data generation is not the
bottleneck; card coverage is.

### Afterstate evaluation

The action space changes shape every turn, so a fixed-width policy head does
not fit. Instead the agent applies each legal action to a `clone()`, encodes the
resulting position, and picks the best-scoring one — the TD-Gammon trick. This
puts `clone()` in the hottest loop in training, which is why it is hand-written
rather than `copy.deepcopy`.

### What the card pool actually costs

Measured, not guessed:

- 35,320 cards in the DB, but **60% of card texts appear exactly once**. There
  is no template shortcut — 500 hand-written patterns would cover 22%.
- Only **522** collectible minions are keyword-only; `sim/importer.py`
  auto-imports **131** of them into the pool.
- **The real Void DH deck is 70% playable** (21/30). The gap is six distinct
  cards, needing two engine features: **Discover** and **start-of-turn
  triggers**.

Restricting the pool is not a compromise, it is the only viable path. Run
`python -m sim.importer --deck <file>` to price any decklist before committing.

### Real decklists (`data/meta_decks.json`)

**36 archetypes across all 11 classes**, scraped from HSReplay — full 30-card
lists with games played and win rate, not the 6-8 signature cards in
`archetypes.json`. `python -m sim.decks --list` prints per-deck coverage;
`--coverage <name>` names the exact cards still missing.

Two are implemented end to end:

| Deck | Ladder games | Ladder WR |
| --- | --- | --- |
| Face Hunter | 25,095 | 61.9% |
| Void Demon Hunter | 24,072 | 59.8% |

Everything else needs card work — most sit at 0-3 of 30.

**How the scrape works**, because the obvious routes all fail:
`list_decks_by_win_rate` returns 202 indefinitely, `/api/v1/decks/<id>/` needs
auth, and the deck pages are client-rendered so the HTML is empty. The data is
reachable in the **React fiber** on each deck row (`memoizedProps.cards`), which
is why the extraction walks `__reactFiber$`. Getting it out of the browser also
needs care: tool output truncates at ~1.4 KB and silently drops slices, and an
https page cannot `fetch()` or `sendBeacon()` to `http://127.0.0.1` (mixed
content). A **form POST is a top-level navigation and is allowed** — hence
`sim/_receiver.py`, a one-shot localhost endpoint.

### Approximated cards

Face Hunter's list is real but several effects are simplified. The rule
followed: **keep cost, stats and card economy exact, approximate only the
effect, and use `nothing()` rather than guess.** Tracking is a draw rather than
a Discover; Beast Tripwire does not shuffle its copies back; Confront the
Tol'vir is flat split damage instead of replaying your 1-drops; Underbelly
Network is modelled as the body it makes because Locations do not exist in the
engine. All are noted inline.

### Known fidelity gap — measured

Void DH beats Face Hunter **74.7%** with *both* seats played by the trained
model (960 games). On ladder Face Hunter is the more successful deck (61.9% vs
59.8%), so the true head-to-head is nowhere near that.

The first suspicion was the Greedy baseline — it scores trades above face damage
and so plays aggro decks as midrange. That is real, and any win rate measured
*against Greedy* says more about Greedy than about the decks. But it is not the
cause here: the number barely moved when both sides used the trained model.

**The cause is the approximated cards, and it is almost all on one side.** Face
Hunter's engine is exactly what got simplified — Beast Tripwire shuffling two
more copies in, Confront the Tol'vir replaying every 1-drop, Quel'dorei Fletcher
making Steady Shot free, Niri doubling 1-cost minions, and Tame Pet reduced to a
literal no-op. Void DH lost far less in translation.

So: **~25 points of that win rate is missing card text.** Useful as a
calibration on how much approximation costs, and a reminder that a simulator
result is only worth what its worst-modelled card is. Do not read matchup
numbers out of this engine until the effects are real.

`head_to_head()` in `learn.py` runs this check; the trainer prints it
automatically whenever the two decks differ.

## When Claude is called

`use_claude` in `config.json`:

- **`ask`** (default): only when you press Ask or type a question.
- **`auto`**: every turn of yours.
- **`off`**: never. Every change still writes `state/current.txt`, and anything
  that writes `state/plan.json` drives the step panel ("coach mode").

`claude_via` picks the route: `api` (SDK credentials), `claude_code` (the
`claude` command with your own login, which counts against your plan's normal
limits), or `auto`: the API if a credential exists, otherwise `claude_code`.
Older `use_api` / `auto_advise` settings are still understood.

## Status

_Last updated: 2026-12-26._

### Working, verified against real games
- [x] Log pipeline: `log.config` install, tailing, rotation, stall detection
- [x] Card DB (35,320 cards) and deckstring decoding
- [x] Game state: zones, mana, health, board, secrets, hand order, mulligan
- [x] Deck tracking with correct handling of generated cards
- [x] Opponent tracking split into **played** / **known in hand** / **predicted**
- [x] 30 archetypes imported from HSReplay's own signature cores (2026-07-17)
- [x] Structured turn plans rendered as numbered steps with card art
- [x] Card art tiles, aspect-correct, background-downloaded
- [x] Overlay docking, hover tooltips, opponent panel
- [x] Coach mode end-to-end over several full games

- [x] **Mulligan keep/toss circles drawn on the cards** — measured, verified
      on screen. `geometry.py` + `ingame.py`.
- [x] Dormancy read from the log (`DORMANT` / `UNTOUCHABLE`)
- [x] **Combat solver** — exact enumeration, 19 tests, wired into the prompt
- [x] **Simulator + self-play training** — 49 tests, ~2,400-3,600 games/sec
- [x] **Real decklists** — 36 archetypes, all 11 classes, in `data/meta_decks.json`
- [x] Plan freshness: drafts written during the opponent's turn are labelled
      and greyed rather than passing as final
- [x] Board card text, Rush vs Charge, aura-granted Taunt

- [x] Weapons, live costs, and the game's own list of legal moves
- [x] Instant local plan and mulligan advice, no network needed
- [x] Opponent deck guess, chance per card, hand tracking (turns held, kept,
      what created it)
- [x] Overlay redesign; from log line to screen in about 17 ms (median, Linux
      virtual display, three recorded Arena games)

### Not done
- [ ] The planner does not understand Locations, Titans, Choose One, Discover
      or effects with conditions. It says so rather than guessing.
- [ ] **In-game hand marks.** The fan geometry is fitted (`hand_card_centres`,
      within 3px at hand sizes 4 and 8) but **not verified against a live
      game** — the one attempt was blocked by another window covering the
      board. Run `python main.py --calibrate hand`, confirm ring *n* sits on
      card *n*, then wire it into `_pump_plan`. It is deliberately not in the
      tick loop until that check passes.
- [ ] Live API mode has never run — no key on this machine, so the response
      path (`usage`, `stop_reason`, plan parsing) is written to the SDK
      contract but unexercised. **This is also the fix for mulligan-circle
      latency**: in coach mode the circles only appear once a human writes the
      plan, which is usually after the mulligan has closed.
- [ ] **Card coverage for the other 34 meta decks.** The lists are in
      `data/meta_decks.json`; most sit at 0-3 of 30 implemented.
- [ ] **An aggro-competent baseline agent.** Greedy misplays face decks, which
      makes every measured matchup win rate suspect.
- [ ] **A torch MLP value function.** The linear model plateaus after ~4
      training iterations; capacity, not data, is the limit. `learn.py` already
      emits the `(X, y)` arrays it would need.
- [ ] **Discover and start-of-turn triggers** in the engine. Those two features
      plus four card hooks take the real deck from 70% to 100%.
- [ ] Post-game review mode; win-rate tracking per archetype.
- [ ] Other auras. Only "all enemy minions have Taunt" is handled; anything
      else that grants keywords without setting the tag will read wrong.

## Bugs found by playing (all fixed)

1. **Hero entity never resolved** — class and health read as unknown/0.
   `HERO_ENTITY` is a tag line in the `Player` block, not a `TAG_CHANGE`.
2. **Deck watcher missed decks** — only matched `Finding Game With Deck`; real
   logs also use `Deck Contents Received` and `Finished Editing Deck`.
3. **`FULL_ENTITY - Updating [entityName=...]`** (bare bracket, no `Entity=`)
   didn't match the regex and was silently dropped.
4. **Discover options counted as plays** — `SETASIDE` wasn't excluded.
5. **Opponent's hero card polluted archetype matching.**
6. **Class names** — `DEMONHUNTER` rendered as "Demonhunter".
7. **Card art stretched** — 256×59 tiles squashed into a wide row instead of
   aspect-preserving crop.
8. **Overlay ignored its configured position** — `overrideredirect` windows need
   geometry re-applied after realization.
9. **Zone.log killed the log feed** — see the size-cap section.
10. **Mulligan never triggered a snapshot** — `step` wasn't in
    `snapshot.signature()`, so the mulligan phase didn't register as a change.
11. **Dormancy was never tracked.** The log says it outright via the `DORMANT`
    and `UNTOUCHABLE` tags, but nothing read them — the whole Dreadseed package
    read as a live board. A dormant minion cannot attack, be attacked, or be
    targeted, and **its Taunt walls nothing**, so this both invented illegal
    targets and hid lethals behind Taunts that did not exist. Found by the
    solver proposing an attack on a sleeping minion during a replay.

## Coaching mistakes worth not repeating

These are advice errors, not code errors, but they're the ones that cost games:

- **Read the card text before recommending a play.** Killing *Lightshower
  Elemental* healed the opponent 8 (`Deathrattle: Restore 8 Health`) and turned
  a lethal turn into a 4-point swing the wrong way. The DB had the text; it
  wasn't checked. Fixed systemically: board minions now carry rules text.
- **Apply a card's effect consistently, to every minion it touches.** With
  *Scaled Lancer* (`All enemy minions have Taunt`) in play, a lethal was called
  on the basis that only one enemy minion showed `[Taunt]`. The aura was
  reasoned about for the Lancer's own death and ignored for everything else.
  Every attack got walled and the game was lost from a winning board.
  `_grants_enemy_taunt` now handles it, but the lesson generalises: if a card
  says it affects all minions, check what the state says about *all* of them.
- **Rush ≠ Charge.** Rush minions cannot attack face the turn they're played.
  Now surfaced explicitly in the board line.
- **Check `[can't attack]` before writing an attack step.** It's in the state.
- **Check mana before writing the first line**, not after.
- **A plan written during the opponent's turn is a draft.** Against a deck that
  resets the board it will be wrong more often than right — five consecutive
  prepared lethals were invalidated in one game. Re-read the state at turn
  start and commit only then.
- **Don't call a game lost from one wiped board.** A deck that generates
  (Void Souls, Dreadseeds) rebuilds from empty; a concede was recommended at
  5 hp and the position turned into a winning one two turns later.

## Testing

`python main.py --check` verifies install path, log.config, log presence, card
DB and credentials.

`python main.py --replay <Power.log>` parses a saved log and prints final state.

`python -m pytest -q tests` runs everything. `test_ui.py` needs a display (use
`xvfb-run` on Linux) and is skipped without one.

- `test_core.py`: legal moves, solver order, planner, prediction, downloads.
- `test_app.py`: log reading, plan freshness, Claude routes, configuration.
- `test_ui.py`: the overlay. `python tools/preview_ui.py` renders sample states.

Recorded Power.log files contain player names. Never commit one.

## Conventions

- No input automation, ever. Reading logs and suggesting plays keeps this in
  the same category as Hearthstone Deck Tracker; sending clicks does not.
- Everything derived from the log is exact — don't hedge values that came from
  `gamestate.py`.
- Keep `tick()` non-blocking; anything slow goes on a thread.
- Never offer the player alternatives. Weigh branches internally, output the
  winner. The plan schema enforces this.
