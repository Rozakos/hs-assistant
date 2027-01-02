"""Project visible Power.log entities onto HearthMagician's layout-9 policy.

Only the direct policy runs here. Unobserved simulator features stay zero.
One decision contains plain values so inference never reads a changing GameState.
"""
import hashlib
import json
import logging
import queue
import re
import subprocess
import sys
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from .mira_server import plain_attention
from .plan import Plan, Step

log = logging.getLogger(__name__)

CHECKSUM = "ca867a5a6c9a1360072ed18a6ecc2640512b0b5570cde7432cdb9fe0dcd30376"
CLASSES = "WARRIOR SHAMAN DEATHKNIGHT MAGE PRIEST PALADIN HUNTER ROGUE WARLOCK DEMONHUNTER DRUID".split()
# Retail basic powers use HERO_nn bp IDs. The simulator uses its legacy IDs.
BASIC_POWERS = dict(zip(
    (f"HERO_{i:02}bp" for i in range(1, 10)),
    "CS2_102 CS2_049 CS2_083b CS2_101 DS1h_292 CS2_017 CS2_056 CS2_034 CS1h_001".split(),
))
SPELL_SCHOOLS = ("ARCANE", "FIRE", "FROST", "NATURE", "HOLY", "SHADOW", "FEL")
# Hero and hero power skins (HERO_08c, HERO_09aqhp, CS1h_001_H1) play as the basic card.
SKIN_RE = re.compile(r"^(HERO_\d\d)[a-z]*?(?:(?:bp|hp)(\d?))?$")
LEGACY_SKIN_RE = re.compile(r"^((?:CS2|CS1h|DS1h)_\w+?)_H\d+$")


def model_id(card_id):
    """The ID the simulator and the network know a card by."""
    if match := LEGACY_SKIN_RE.match(card_id):
        return match[1]
    match = SKIN_RE.match(card_id)
    if not match:
        return card_id
    hero, upgraded = match[1], match[2]
    if upgraded is None:  # the hero itself
        return hero
    return BASIC_POWERS.get(hero + "bp", hero + "bp") if not upgraded else f"{hero}bp{upgraded}"


@dataclass
class Decision:
    sample: dict
    steps: list[Step]
    # Entity IDs disambiguate copies even when their features are identical.
    entities: list[int]
    # Where each token is drawn: (zone, position, count), which on the board
    # counts locations, unlike the slot the network is told.
    points: list[tuple[int, int, int]]
    search: dict | None = None

    def plan(self, index):
        plan = Plan(steps=[self.steps[index]],
                    for_turn=self.sample["State"]["Turn"], source="mira")
        action = self.sample["Actions"][index]

        def point(pointer):
            return self.points[pointer-1] if pointer >= 1 else None

        if action["ActionType"] == 4:
            plan._move = point(action["TargetTokenIdx"]), None
            return plan
        source = (0, 0, 1) if action["ActionType"] == 5 else point(action["SourceTokenIdx"])
        plan._move = source, point(action["TargetTokenIdx"])
        return plan


def _counts(ids):
    return [dict(Id=key, Count=count) for key, count in Counter(ids).items() if count > 0]


def _remaining(state, deck):
    remaining = Counter(deck.counts) if deck else Counter()
    remaining.subtract(state.drawn_from_deck(state.local_player_id))
    return remaining


def _sample(state, remaining, dense, tokens, actions):
    return dict(State=dict(Turn=state.turn, Dense128=dense, Tokens=tokens, OwnDeck=_counts(remaining),
                           OppPlayed=_counts(c.card_id for c in state.opponent_revealed_cards())),
                Actions=actions)


def _pick(state, deck, choice, dense, tokens, pointers, points):
    """One candidate per card a Discover offers, encoded as the network saw them in training."""
    dense[105] = 1
    source = choice.entity
    source_id = source.entity_id if source else None
    offering = state.entities.get(source_id)
    source_card = model_id((offering.card_id if offering else "") or (source.card_id if source else ""))
    mana = state.mana(state.local_player_id)[0]
    actions, steps = [], []
    for slot, ref in enumerate(choice.choices):
        entity = state.entities[ref.entity_id]
        card = state.card_for(entity)
        if card is None:
            return None  # a hidden card: nothing to judge

        def has(*names):
            return any(entity.int_tag(name) or name in card.mechanics for name in names)

        def stat(name, printed):
            return max(0, entity.int_tag(name, printed or 0))

        cost = stat("COST", card.cost)
        attack, health = (card.attack or 0, card.health or 0)
        attrs = [0.] * 56
        attrs[:12] = [cost/10, cost <= mana, attack/10, health/10, has("TAUNT"), has("DIVINE_SHIELD"),
                      has("DEATHRATTLE"), card.card_type == "SPELL", card.card_type == "MINION",
                      card.card_type in ("WEAPON", "LOCATION"),
                      min(99, stat("ATK", attack))/10, min(99, stat("HEALTH", health))/10]
        attrs[12:19] = [has(name) for name in ("RUSH", "CHARGE", "LIFESTEAL", "POISONOUS", "REBORN")] + [
            has("WINDFURY", "MEGA_WINDFURY"), has("BATTLECRY")]
        school = entity.tag("SPELL_SCHOOL")
        attrs[19] = (int(school) if school.isdigit() else
                     SPELL_SCHOOLS.index(school) + 1 if school in SPELL_SCHOOLS else 0) / 8
        tokens.append(dict(CardId=model_id(entity.card_id), Zone=8, Slot=min(slot, 7), Attrs=attrs))
        points.append((8, slot, len(choice.choices)))
        pointers.setdefault(ref.entity_id, len(tokens))
        steps.append(Step("pick", card.name, "", f"Card {slot+1} of {len(choice.choices)}"))
        actions.append(dict(ActionType=4, SourceTokenIdx=pointers.get(source_id, -1), TargetTokenIdx=len(tokens),
                            SourceCardId=source_card, TargetCardId=tokens[-1]["CardId"], Position=-1, ChooseOne=-1,
                            HasTarget=True, TargetIsOwnHero=False, TargetIsEnemyHero=False,
                            IsMinionPlayWithBoard=False))
    return Decision(_sample(state, _remaining(state, deck), dense, tokens, actions), steps, list(pointers), points)


def decision(state, deck=None):
    if not (state.in_game and not state.game_over and state.game_kind == "standard"
            and state.is_local_turn() and not state.in_mulligan and (state.options or state.choice)):
        return None
    choice, options = state.choice, state.options or {}
    if choice and (choice.value != "1-1" or len(choice.choices) < 2):
        return None
    me, enemy = state.local_player_id, state.opponent_player_id
    players = (me, enemy)
    if not all(state.hero(p) and state.hero_health(p)[0] > 0 for p in players):
        return None

    dense = [0.] * 128
    dense[1] = min(state.turn, 30) / 10
    tokens, pointers, labels, points = [], {}, {}, []

    # Minions and locations share one row on screen.
    rows = [sorted((e for e in state._entities_in("PLAY", p) if e.card_type in ("MINION", "LOCATION")),
                   key=lambda e: e.int_tag("ZONE_POSITION", 99)) for p in players]
    places = {e.entity_id: (place, len(row)) for row in rows for place, e in enumerate(row)}

    def add(entity, zone, slot, label):
        attrs = [0.] * 56
        card_id = model_id(entity.card_id)
        if zone == 3 and ("_COIN" in card_id or card_id.startswith("COIN_")):
            card_id = "GAME_005"
        tokens.append(dict(CardId=card_id, Zone=zone, Slot=slot, Attrs=attrs))
        place = places.get(entity.entity_id)
        if zone in (4, 5) and place:
            points.append((zone, *place))
        else:
            points.append((zone, slot, state.hand_size(me) if zone == 3 else 1))
        pointers[entity.entity_id] = len(tokens)  # 1-based, CLS occupies index zero
        labels[entity.entity_id] = label
        return attrs

    def ready(entity):
        option = options.get(entity.entity_id)
        return bool(option and option.ok)

    boards = [state.board(p) for p in players]
    for side, player in enumerate(players):
        hero = state.hero(player)
        hp, armor = state.hero_health(player)
        mana, crystals = state.mana(player)
        weapon = state.weapon(player)
        power, cost, used = state.hero_power(player)
        attrs = add(hero, side + 1, 0, "face" if side else "Your hero")
        attrs[:7] = [hp/10, armor/10, hero.int_tag("HEALTH")/10, hero.int_tag("ATK")/10,
                     hero.int_tag("FROZEN"), hero.int_tag("IMMUNE"), ready(hero)]
        if weapon:
            attrs[7:9] = [weapon.attack/10, weapon.durability/5]
        attrs[9:15] = [cost/10, bool(power and not used and (side or mana >= cost)),
                       (crystals if side else mana)/10, crystals/10,
                       state.deck_count(player)/30, state.hand_size(player)/10]
        attrs[17] = len(state.secrets(player))/5
        cls = state.hero_class(player).upper().replace(" ", "")
        if cls in CLASSES:
            dense[42 + side*11 + CLASSES.index(cls)] = 1
    player_entity = state.entities.get(state.players[me].entity_id)
    if player_entity:
        dense[33] = player_entity.int_tag("FIRST_PLAYER")
        dense[100] = min(player_entity.int_tag("NUM_CARDS_PLAYED_THIS_TURN"), 15)/5

    for slot, item in enumerate(state.hand_cards(me)):
        entity = state.entities[item.entity_id]
        card = item.card
        if not card:
            return None
        cost = item.cost
        dense[18] += min(cost, 10)/10
        attrs = add(entity, 3, slot, card.name)
        printed = card.cost if card.cost is not None else cost
        attrs[:3] = [min(15, cost)/10, max(-5, min(10, printed-cost))/5, cost <= state.mana(me)[0]]
        attrs[9:13] = [slot/10, item.attack/10, item.health/10, entity.int_tag("DURABILITY")/5]
        attrs[13:18] = [card.card_type == kind for kind in ("MINION", "SPELL", "WEAPON", "LOCATION", "HERO")]
        attrs[18:21] = [entity.int_tag(tag, int(tag in card.mechanics)) for tag in ("TAUNT", "DIVINE_SHIELD", "RUSH")]

    for side, board in enumerate(boards):
        dense[6 + side] = len(board)
        for slot, unit in enumerate(board):
            entity = state.entities[unit.entity_id]
            name = unit.card.name if unit.card else unit.card_id
            attrs = add(entity, 4 + side, slot, name)
            attrs[:6] = [unit.attack/10, unit.health/10, unit.taunt, unit.divine_shield,
                         unit.frozen, entity.int_tag("DEATHRATTLE")]
            attrs[7:11] = [entity.int_tag(tag) for tag in ("LIFESTEAL", "POISONOUS", "REBORN", "WINDFURY")]
            attrs[14:18] = [unit.health < unit.max_health, unit.max_health/10, 0, unit.dormant]
            attrs[20] = min(15, entity.int_tag("COST", (unit.card.cost if unit.card else 0) or 0))/10
            attrs[24] = state._attacks_left(entity)/4 if unit.can_attack else 0
            attrs[28], attrs[30], attrs[31] = unit.stealth, unit.charge, unit.rush
            dense[8 + side] += unit.attack/5
            dense[10 + side] += unit.health/5
            dense[12 + side] += unit.health/5 if unit.taunt else 0
            dense[14 + side] += unit.divine_shield
            dense[25 + side] += attrs[20]
            dense[27 + side] += attrs[5]
            if side and not unit.frozen and not unit.dormant:
                dense[32] += unit.attack/5
            elif not side and unit.can_attack:
                dense[30] += attrs[24]*4/5
                dense[31 if unit.can_attack_face else 29] += unit.attack*attrs[24]*4/5

    for side, row in enumerate(rows):
        slot = len(boards[side])  # the simulator lists locations after minions
        for entity in (e for e in row if e.card_type == "LOCATION"):
            card = state.card_for(entity)
            attrs = add(entity, 4 + side, slot, card.name if card else "Location")
            health = entity.int_tag("HEALTH")
            attrs[1] = (health - entity.int_tag("DAMAGE"))/10
            attrs[15] = health/10
            attrs[20] = min(15, entity.int_tag("COST", (card.cost if card else 0) or 0))/10
            attrs[21] = entity.int_tag("EXHAUSTED")
            slot += 1
        if any(e.card_type == "LOCATION" for e in row):
            # Layout 8+: once a location is in the row, the slot also says where each one stands.
            for e in row:
                token = tokens[pointers[e.entity_id]-1]
                token["Slot"] += 8 * (places[e.entity_id][0] + 1)

    for side, player in enumerate(players):
        for entity in state._entities_in("PLAY", player):
            if entity.card_type != "HERO_POWER":
                continue
            card = state.card_for(entity)
            attrs = add(entity, 6 + side, 0, card.name if card else "Hero power")
            attrs[0] = 1
            attrs[8] = state.hero_power(player)[1]/10
            attrs[9] = entity.int_tag("EXHAUSTED")
            attrs[14] = ready(entity)

    if choice:
        return _pick(state, deck, choice, dense, tokens, pointers, points)

    actions, steps = [], []
    for source, option in options.items():
        if not option.ok or source not in pointers:
            continue
        entity = state.entities[source]
        if entity.controller != me:
            continue
        zone = tokens[pointers[source]-1]["Zone"]
        kind = {1: 2, 3: 0, 4: 1, 6: 3}.get(zone)
        location = entity.card_type == "LOCATION" and entity.zone == "PLAY"
        if location:
            kind = 8
        if kind is None or (kind in (1, 2) and not option.targets):
            continue
        card = state.card_for(entity)
        choose_one = bool(card and "CHOOSE_ONE" in card.mechanics)
        if choose_one and kind == 3:
            continue
        # Each half of a Choose One card is a move of its own. Without halves
        # the game does both at once.
        halves = ([(i, sub) for i, sub in enumerate(option.subs, 1) if sub.ok] if choose_one and option.subs
                  else [(0 if choose_one else -1, option)])
        moves = []
        for half, offer in halves:
            targets = offer.targets if offer.has_target_list else [None]
            # A minion whose battlecry has nothing to hit is still playable.
            if not targets and kind == 0 and entity.card_type != "SPELL":
                targets = [None]
            chosen = ""
            if half > 0:
                offered = state.entities.get(offer.entity_id)
                found = state.card_for(offered) if offered else None
                chosen = f"Choose {found.name if found else ('left', 'right')[min(half, 2) - 1]}"
            moves += [(half, chosen, target) for target in targets]
        for half, chosen, target in moves:
            if target is not None and target not in pointers:
                continue
            dest = pointers.get(target, -1)
            target_name = labels.get(target, "")
            if dest > 2 and points[dest-1][0] in (4, 5):
                owner = "your" if points[dest-1][0] == 4 else "enemy"
                target_name = f"{owner} {target_name} #{points[dest-1][1]+1}"
            note = ""
            if zone in (3, 4):
                position = points[pointers[source]-1][1] + 1
                note = f"Hand #{position}" if zone == 3 else f"Board #{position}"
            note = ", ".join(filter(None, (chosen, note)))
            steps.append(Step("play" if location else ("play", "attack", "attack", "hero_power")[kind],
                              labels[source], target_name, note))
            actions.append(dict(ActionType=kind, SourceTokenIdx=pointers[source], TargetTokenIdx=dest,
                                SourceCardId=tokens[pointers[source]-1]["CardId"],
                                TargetCardId=tokens[dest-1]["CardId"] if target else "",
                                Position=-1, ChooseOne=half, HasTarget=target is not None,
                                TargetIsOwnHero=dest == 1, TargetIsEnemyHero=dest == 2, IsMinionPlayWithBoard=False))
    if not actions:
        return None
    if 0 in state.options and state.options[0].ok:
        steps.append(Step("end_turn"))
        actions.append(dict(ActionType=5, SourceTokenIdx=-1, TargetTokenIdx=-1,
                            SourceCardId="", TargetCardId="", Position=-1, ChooseOne=-1,
                            HasTarget=False, TargetIsOwnHero=False, TargetIsEnemyHero=False,
                            IsMinionPlayWithBoard=False))
    remaining = _remaining(state, deck)
    sample = _sample(state, remaining, dense, tokens, actions)
    result = Decision(sample, steps, list(pointers), points)
    # Decline search where the snapshot cannot reproduce major public effects.
    if (len(actions) > 1 and sum(remaining.values()) == state.deck_count(me)
            and all(n >= 0 for n in remaining.values())
            and all(not state.weapon(p) and not state.secrets(p) for p in players)
            and not any(e.card_type == "LOCATION" and e.zone == "PLAY" for e in state.entities.values())):
        result.search = dict(
            Turn=state.turn, Classes=[state.hero_class(p).upper().replace(" ", "") for p in players],
            Remaining=list(remaining.elements()), EnemyDeck=state.deck_count(enemy),
            Played=round(dense[100]*5), Actions=actions,
            Tokens=[dict(token, Attrs=list(map(float, token["Attrs"])),
                         Age=state.entities[uid].int_tag("NUM_TURNS_IN_PLAY", 2),
                         Attacks=state.entities[uid].int_tag("NUM_ATTACKS_THIS_TURN"))
                    for uid, token in zip(pointers, tokens)],
        )
    return result


class Policy:
    def __init__(self, root: Path, device="auto"):
        import torch
        ready = torch.cuda.is_available()  # also true for an AMD card with the ROCm build
        if device == "gpu" and not ready:
            raise RuntimeError("mira_device is gpu, but this Python has no working GPU build of torch")
        self.device = "cuda" if ready and device != "cpu" else "cpu"
        if self.device == "cuda":
            plain_attention()
        checkpoint = root / "weights/ema1301.pt"
        with checkpoint.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != CHECKSUM:
                raise ValueError("Invalid ema1301 checkpoint checksum")
        exp = str((root / "exp").resolve())
        sys.path.insert(0, exp)
        try:
            import train_autostone as engine
        finally:
            sys.path.remove(exp)
        self.engine = engine
        self.root = root
        self.checkpoint = checkpoint
        self.model, self.vocab = engine.load_checkpoint(checkpoint, self.device)
        self.model.eval()

    def choose(self, request):
        config = self.model.config
        row = self.engine.encode_state(request.sample, self.vocab, config=config)
        batch = self.engine.pack_states([row], self.device, config=config)
        import torch
        with torch.inference_mode():
            logits = self.model(batch)["policy_logits"][0]
            if not torch.isfinite(logits).all():
                raise ValueError("Invalid policy scores")
            return logits.argmax().item()

    def search_server(self):
        from contextlib import contextmanager

        @contextmanager
        def server():
            exp = self.root / "exp"
            gpu = self.device == "cuda"
            args = SimpleNamespace(
                dotnet=Path.home() / ".dotnet/hearthmagician/dotnet.exe",
                worker=exp / "bin/Coach/Experiment.dll", device=self.device, bf16=False, compile=False,
                port=0, server_flags=["--static-weights", "--cpu-threads", "4"],
                decks_info=self.engine.deck_pool_info(exp / "decks/ladder-3722/mix-20261228b/decks.json"),
            )
            sys.path.insert(0, str(exp))
            try:
                from autostone_gpu_server import gpu_spec
                if gpu and not hasattr(self.engine, "_plain_server"):
                    self.engine._plain_server = start = self.engine._server_process
                    # command: python -u autostone_gpu_server.py ...
                    self.engine._server_process = lambda command: start(
                        [*command[:2], str(Path(__file__).with_name("mira_server.py")), *command[2:]])
                rules = self.engine.checkpoint_rules(str(self.checkpoint))
                manager = self.engine.gpu_server(args, self.checkpoint)
            finally:
                sys.path.remove(str(exp))
            with manager as port:
                command = self.engine.worker_command(
                    args, "autostone-play", coach_stdin=1, model=gpu_spec(port, 0), hand_prediction=1,
                    page=self.root / "web/play.html", catalog=self.root / "web/names.zh.json",
                    banner=self.root / "assets/mira-banner.webp", mull_mode="policy",
                    **rules, **self.engine.worker_deck_options(args))
                worker = SearchWorker(command, exp)
                try:
                    yield worker
                finally:
                    worker.close()
        return server()


class SearchWorker:
    """Keep the simulator warm. Each input line creates an independent game.

    One request is outstanding at a time and carries an id the worker repeats.
    A process that is late, confused or dead is killed and replaced.
    """

    TIMEOUT = 15.
    FIRST_TIMEOUT = 45.  # a new process also has to start .NET and read the decks

    def __init__(self, command, cwd):
        self.command = command
        self.cwd = cwd
        self.process = None
        self.closed = False
        self.missing = None
        self._lock = threading.Lock()
        self._ident = 0
        self._fresh = True

    def kill(self):
        """Stop for good. Safe from any thread; unblocks a running choose()."""
        with self._lock:
            self.closed = True
            if self.process is not None:
                self.process.kill()

    def close(self):
        """Reap the process. Only from the thread that calls choose()."""
        with self._lock:
            process, self.process = self.process, None
        if process is None:
            return
        process.kill()
        for pipe in (process.stdin, process.stdout):
            try:
                pipe.close()
            except OSError:
                pass  # unsent input to a dead process
        process.wait()

    def _start(self):
        if self.process is not None and self.process.poll() is None:
            return self.process
        self.close()
        with self._lock:
            if self.closed:
                raise RuntimeError("Legend worker is closed")
            self.process = subprocess.Popen(
                self.command, cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self._fresh = True
            return self.process

    def choose(self, request):
        """The searched move, or None when the simulator cannot judge this position."""
        process = self._start()
        self._ident += 1
        limit = self.FIRST_TIMEOUT if self._fresh else self.TIMEOUT
        expired = threading.Event()

        def expire():
            expired.set()
            process.kill()

        timer = threading.Timer(limit, expire)
        timer.daemon = True
        timer.start()
        try:
            process.stdin.write(json.dumps(dict(request.search, Id=self._ident)) + "\n")
            process.stdin.flush()
            move = self._read(process, len(request.steps))
            self._fresh = False
            return move
        except Exception as exc:
            timer.cancel()
            self.close()
            if expired.is_set():
                raise TimeoutError(f"Legend search exceeded {limit:g} seconds") from exc
            raise
        finally:
            timer.cancel()
            timer.join()
            if expired.is_set():
                self.close()  # never give a killed process another position

    def _read(self, process, count):
        diagnostic = ""
        for line in process.stdout:
            if not line.startswith("COACH "):
                if not line.startswith("AUTOSTONE_DECKS"):
                    diagnostic = (diagnostic + line)[-750:]
                continue
            reply = json.loads(line[6:])
            if not isinstance(reply, dict) or "id" not in reply:
                raise RuntimeError("Coach.cs is out of date: rebuild exp/bin/Coach")
            if reply["id"] not in (self._ident, -1):
                continue  # answers an earlier position
            if reply.get("error"):
                raise RuntimeError(f"Legend worker: {reply['error']}")
            self.missing = reply.get("missing")  # what the simulator cannot do here; the replay tool prints it
            index = reply.get("index")
            if (isinstance(index, int) and 0 <= index < count
                    and reply.get("mode") in ("search", "lethal")):
                return reply
            return None
        raise RuntimeError(diagnostic or "Legend worker stopped")


class Legend:
    """Runs searches on one thread, newest position only.

    `results` receives (ticket, game, request, move); move is None on failure.
    """

    RESTART_SERVER_AFTER = 2
    GIVE_UP_AFTER = 5

    def __init__(self, open_server, results):
        self.open_server = open_server
        self.results = results
        self.jobs = queue.SimpleQueue()
        self.closed = False
        self.dead = False
        self.worker = None
        # Not a daemon: leaving the server context is what stops its process.
        self.thread = threading.Thread(target=self._run, name="legend")
        self.thread.start()

    def submit(self, ticket, game, request):
        if not (self.closed or self.dead):
            self.jobs.put((ticket, game, request))

    def close(self):
        """Does not block: the thread tears the server down and exits."""
        self.closed = True
        self.jobs.put(None)
        worker = self.worker
        if worker is not None:
            worker.kill()

    def _next(self, job):
        """Skip positions that a newer one has already replaced."""
        while job is not None and not self.jobs.empty():
            job = self.jobs.get()
        return job

    def _run(self):
        failures = 0
        job = self.jobs.get()
        try:
            while job is not None and not self.closed:
                with self.open_server() as worker:
                    self.worker = worker
                    while job is not None and not self.closed:
                        job = self._next(job)
                        if job is None:
                            break
                        ticket, game, request = job
                        try:
                            move = worker.choose(request)
                        except Exception:
                            if self.closed:
                                break
                            log.exception("Legend search failed, keeping Mira policy")
                            failures += 1
                            self.results((ticket, game, request, None))
                            if failures >= self.GIVE_UP_AFTER:
                                self.dead = True
                                return
                            job = self.jobs.get()
                            if failures % self.RESTART_SERVER_AFTER == 0:
                                break  # the inference server may be what died
                            continue
                        failures = 0
                        if move:
                            self.results((ticket, game, request, move))
                        else:
                            log.info("Legend skipped position with unmatched simulator options")
                        job = self.jobs.get()
                self.worker = None
        except Exception:
            log.exception("Legend server unavailable")
            self.dead = True
            if job is not None:
                self.results((*job, None))
        finally:
            self.worker = None
