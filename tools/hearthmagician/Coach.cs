using System.Text.Json;
using SabberStoneCore.Actions;
using SabberStoneCore.Config;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Tasks.PlayerTasks;

internal static partial class TurnValueExperiment
{
    // Local stdin only. A new search and trace for each observed position.
    private record CoachToken(string CardId, int Zone, double[] Attrs, int Age, int Attacks, int Slot = 0);
    private record CoachMove(int ActionType, int SourceTokenIdx, int TargetTokenIdx, int ChooseOne);
    private record CoachBoard(long Id, int Turn, string[] Classes, CoachToken[] Tokens, string[] Remaining,
        int EnemyDeck, int Played, CoachMove[] Actions, bool First = true, CoachPlay[] Plays = null, CoachQuest[] Quests = null,
        CoachWeapon[] Weapons = null, CoachShuffled[] Shuffled = null, CoachSecret[] Secrets = null, int Prefer = -1, bool Dump = false);
    // Ours by name; of the opponent's only the class shows.
    private record CoachSecret(string Card, string Class, bool Own);
    private record CoachWeapon(string Card, int Attack, int Durability, bool Own);
    private record CoachShuffled(string Maker, int Count);
    // A quest, timed aura or objective: each counts its progress up to a total.
    private record CoachQuest(string Card, int Progress, int Total, bool Own, bool Used);
    private record CoachPlay(string Card, int Turn, bool Own, bool Original);

    private static int CoachLoop(ImportedDeck[] decks, ExperimentMeta meta,
        Func<string, string, int, string, PlaySession> start)
    {
        // One answer line per request line, carrying the request's id (-1 if unreadable).
        while (Console.ReadLine() is { } line)
        {
            long id = -1;
            try
            {
                var board = JsonSerializer.Deserialize<CoachBoard>(line);
                id = board.Id;
                ImportedDeck Pick(int side) => decks.First(d =>
                    d.Hero.Class.ToString().Equals(board.Classes[side], StringComparison.OrdinalIgnoreCase));
                var own = Pick(0);
                var enemy = Pick(1);
                var session = start(enemy.Label, own.Label, 2, "legend");
                var result = CoachSearch(board, session, meta);
                Console.WriteLine("COACH " + JsonSerializer.Serialize(new
                {
                    id, result.index, result.position, result.mode, result.missing,
                    result.win, result.root, result.moves, result.line, result.replies, result.damage, result.death,
                    result.state
                }));
            }
            catch (Exception e)
            {
                Console.Error.WriteLine(e);
                Console.WriteLine("COACH " + JsonSerializer.Serialize(new { id, error = e.Message }));
            }
        }
        return 0;
    }

    private record CoachStep(int type, int source, int target, int choose, int position);

    // moves: chance to win after each move the search compared, over the same sampled worlds. line: the whole turn.
    // replies: cards the opponent played in the simulated answers, with the share of answers; damage, death: to our hero.
    private record CoachReply(int index, int position, string mode, string missing = null)
    {
        public double? win { get; init; }
        public double? root { get; init; }
        public Dictionary<int, double> moves { get; init; }
        public CoachStep[] line { get; init; }
        public object[][] replies { get; init; }
        public double damage { get; init; }
        public double death { get; init; }
        public object state { get; init; }  // with Dump: what the engine itself would show the network, to compare with ours
    }

    private sealed partial class AutoStoneSeatPolicy
    {
        // What is left in the own deck: the network judges every position with it.
        internal void CoachDeck(IEnumerable<string> cards) => explicitOwnDeck = cards.GroupBy(c => c).ToDictionary(g => g.Key, g => g.Count());
        internal BotAction[] CoachLine => cachedPlan?.Moves;
        internal object CoachRoot => LastRoot?.State;

        // One simulated answer: what was played and what it did to us. Filled by the hook in AutoStoneReplyHands.cs.
        internal sealed class CoachAnswer { public readonly HashSet<string> Cards = []; public int Before = -1, After; public bool Dead; }
        internal readonly Dictionary<(int Root, string Line, int Draw), CoachAnswer> CoachAnswers = [];

        private static string CoachKey(IEnumerable<BotAction> path) => string.Join(",", path);

        private void CoachObserve(SearchLane lane, int draw, FairBotState before, PlayerTask task, FairBotState after)
        {
            var key = (lane.RootIndex, CoachKey(lane.Path), draw);
            if (!CoachAnswers.TryGetValue(key, out var answer)) CoachAnswers[key] = answer = new();
            int Life(FairBotState state)
            {
                var hero = Seat(state.FingerprintGame, actor).Hero;
                return hero.Health + hero.Armor;
            }
            if (answer.Before < 0) answer.Before = Life(before);
            answer.After = Life(after);
            answer.Dead = after.IsTerminal && answer.After <= 0;
            if (task is PlayCardTask && task.Source?.Card.Id is { } id) answer.Cards.Add(id);
        }

        // The answers to the chosen line, or to other lines with the same first move.
        internal List<CoachAnswer> CoachAnswersTo(int root)
        {
            string line = cachedPlan == null ? null : CoachKey(cachedPlan.Moves);
            var same = CoachAnswers.Where(x => x.Key.Root == root).ToArray();
            var exact = same.Where(x => x.Key.Line == line).ToArray();
            return (exact.Length > 0 ? exact : same).Select(x => x.Value).ToList();
        }
    }

    // Cards shuffled into our deck during the match, which we have not seen. A spell that did it does it again, so the
    // right kind of card comes back; anything else gets a plain minion, to keep the draws and the fatigue right.
    private static void CoachShuffle(Game game, CoachShuffled added)
    {
        var deck = game.Player1.DeckZone;
        var before = deck.ToHashSet();
        if (TryCard(added.Maker) is { Type: CardType.SPELL, Power.PowerTask: { } task } card && added.Maker == "CATA_136")
        {
            for (int i = 0; i < 6 && deck.Count - before.Count < added.Count; i++)
                task.Process(game, game.Player1, Entity.FromCard(game.Player1, card), null, new TaskStack());
            game.ProcessTasks();
        }
        foreach (var extra in deck.Where(c => !before.Contains(c)).Skip(added.Count).ToArray())
            game.Player1.SetasideZone.Add(deck.Remove(extra));
        for (int i = deck.Count - before.Count; i < added.Count; i++)
            Entity.FromCard(game.Player1, Cards.FromId("CS2_182"), zone: deck);
    }

    // The live position as a game of our own. skip: what the simulator lacks for it.
    private static (Game Game, Dictionary<int, int> Pointers, string Skip) CoachBuild(CoachBoard board, ImportedDeck own,
        ImportedDeck enemy, int seed, ExperimentMeta meta)
    {
        var config = new GameConfig
        {
            Player1HeroClass = own.Hero.Class, Player2HeroClass = enemy.Hero.Class,
            Player1HeroCard = own.Hero, Player2HeroCard = enemy.Hero,
            Player1Deck = [], Player2Deck = [], StartPlayer = 1, RandomSeed = seed,
            FormatType = FormatType.FT_STANDARD, PoolFormat = GenerationFormat.Standard,
            SkipMulligan = true, History = true, Logging = false, EnableCorpses = true
        };
        ExperimentMeta.UseManifest(config, meta.Manifest);
        var game = new Game(config);
        game.StartGame();
        game.Turn = board.Turn;
        var players = new[] { game.Player1, game.Player2 };
        foreach (var p in players)
        {
            foreach (var c in p.HandZone.ToArray()) p.SetasideZone.Add(p.HandZone.Remove(c));
            p.Hero.Damage = 0;
            p.Hero[GameTag.FATIGUE] = 0;
            p[GameTag.FATIGUE] = 0;
        }
        if (!board.First) game.FirstPlayer = game.Player2;
        game.BeginLiveSnapshotHistory();
        // Kindred and the like look at what each player played on their last turn. Before the hand: it changes costs.
        foreach (var (who, ours, turn) in new[] { (game.Player1, true, board.Turn - 2), (game.Player2, false, board.Turn - 1) })
        {
            var last = (board.Plays ?? []).Where(x => x.Own == ours && x.Turn == turn).Select(x => TryCard(x.Card)).OfType<Card>().ToList();
            who.RestoreCardsPlayedPreviousTurn(last);
            who.NumElementalsPlayedLastTurn = last.Count(c => c.IsRace(Race.ELEMENTAL));
        }
        var rng = new Random(seed);
        foreach (var id in board.Remaining.OrderBy(_ => rng.Next()))
            Entity.FromCard(game.Player1, Cards.FromId(id), zone: game.Player1.DeckZone);
        foreach (var added in board.Shuffled ?? []) CoachShuffle(game, added);
        // Only counts are public. The fair search samples replies with the prediction head.
        int enemyHand = (int)Math.Round(board.Tokens[1].Attrs[14] * 10);
        for (int i = 0; i < board.EnemyDeck + enemyHand; i++)
            Entity.FromCard(game.Player2, enemy.Main[i % enemy.Main.Length],
                zone: i < enemyHand ? game.Player2.HandZone : game.Player2.DeckZone);

        // The board first: entering it sets off cards, and the numbers written below must be the last word.
        var placed = new Minion[board.Tokens.Length];
        bool Location(CoachToken t) => t.Zone is 4 or 5 && TryCard(t.CardId)?.Type == CardType.LOCATION;
        for (int i = 0; i < placed.Length; i++)
        {
            if (board.Tokens[i].Zone is not (4 or 5) || Location(board.Tokens[i])) continue;
            placed[i] = (Minion)Add(players[board.Tokens[i].Zone - 4], board.Tokens[i].CardId, Zone.PLAY);
            foreach (var p in players)  // a Colossal brings its parts again
                foreach (var extra in p.BoardZone.Where(m => !placed.Contains(m)).ToArray())
                    p.SetasideZone.Add(p.BoardZone.Remove(extra));
        }
        foreach (var body in placed.Where(m => m?.Card.ColossalAppendageIds != null))
            foreach (var part in placed.Where(m => m != null && m.Controller == body.Controller && body.Card.ColossalAppendageIds.Contains(m.Card.Id)))
                part[GameTag.CREATOR] = part[GameTag.DISPLAYED_CREATOR] = body.Id;

        // Between the minions: the slot holds 8 * (place in the row + 1).
        var locations = new Dictionary<int, BoardObject>();
        foreach (var (t, i) in board.Tokens.Select((t, i) => (t, i)).Where(x => Location(x.t)).OrderBy(x => x.t.Slot))
        {
            var row = players[t.Zone - 4];
            var place = (BoardObject)Entity.FromCard(row, Cards.FromId(t.CardId));
            row.BoardZone.Add(place, Math.Clamp(t.Slot / 8 - 1, 0, row.BoardZone.SlotCount));
            locations[i] = place;
        }

        var pointers = new Dictionary<int, int>();
        for (int i = 0; i < board.Tokens.Length; i++)
        {
            var t = board.Tokens[i];
            int Stat(int index) => (int)Math.Round(t.Attrs[index] * 10);
            bool Flag(int index) => t.Attrs[index] != 0;
            var p = players[t.Zone is 2 or 5 or 7 ? 1 : 0];
            IPlayable item;
            if (t.Zone <= 2)
            {
                item = p.Hero;
                item[GameTag.HEALTH] = Stat(2);
                p.Hero.Damage = Stat(2) - Stat(0);
                p.Hero.Armor = Stat(1);
                p.Hero.IsFrozen = Flag(4);
                p[GameTag.CORPSES] = Stat(16);
                game.SyncLiveGlobalProgress(p, (int)Math.Round(t.Attrs[19] * 4), 0, (int)Math.Round(t.Attrs[20] * 5), 0, 0, 0, null, Stat(26), null);
                p.BaseMana = Stat(12);
                p.UsedMana = Math.Max(0, Stat(12) - Stat(11));
                p.TemporaryMana = Math.Max(0, Stat(11) - Stat(12));
                int swing = Stat(3);
                if ((board.Weapons ?? []).FirstOrDefault(w => w.Own == (p == game.Player1)) is { } held)
                {
                    if (TryCard(held.Card) is not { } card || Entity.FromCard(p, card) is not Weapon weapon)
                        return (null, null, "weapon " + held.Card);
                    p.Hero.AddWeapon(weapon);
                    weapon.AttackDamage = held.Attack;
                    weapon.Durability = held.Durability;
                    swing -= held.Attack;
                }
                if (p == game.Player1 && Stat(3) > 0)
                {
                    // More than the weapon: from a Hero Power or a card, this turn only.
                    if (swing > 0) SabberStoneCore.Enchants.Effects.Attack_N(swing).ApplyTo(p.Hero, true);
                    p.Hero.IsExhausted = !Flag(6);  // it has attacked already
                }
            }
            else if (t.Zone == 3)
            {
                item = Add(p, t.CardId, Zone.HAND);
                game.SyncLiveHandCost(item, Stat(0));
                if (item is Minion)
                {
                    item[GameTag.ATK] = Stat(10);
                    item[GameTag.HEALTH] = Stat(11);
                }
            }
            else if (locations.TryGetValue(i, out var place))
            {
                item = place;
                int uses = (int)Math.Round(t.Attrs[1] * 5), full = Math.Max(uses, place.Card.Health);
                place[GameTag.HEALTH] = full;
                place[GameTag.DAMAGE] = full - uses;
                place.Location.UsesCompleted = full - uses;
                place.IsExhausted = Flag(21);
                place[GameTag.EXHAUSTED] = Flag(21) ? 1 : 0;
                place[GameTag.LOCATION_ACTION_COOLDOWN] = t.Attacks;
            }
            else if (t.Zone <= 5)
            {
                var m = placed[i];
                item = m;
                // Created asleep when the card says so, but the one in the game may be awake.
                if (!Flag(17) && m.IsDormant)
                {
                    SabberStoneCore.Actions.DormantRules.MarkAwake(m);
                    m.LeaveDormant();
                }
                m[GameTag.ATK] = Stat(0);
                m[GameTag.HEALTH] = Stat(15);
                m.Damage = Stat(15) - Stat(1);
                m.HasTaunt = Flag(2);
                m.HasDivineShield = Flag(3);
                m.IsFrozen = Flag(4);
                game.SyncLiveMinionReadiness(m, !Flag(24), t.Age, t.Attacks);
            }
            else
            {
                if (p.Hero.HeroPower.Card.Id != t.CardId) Power(p, t.CardId);
                item = p.Hero.HeroPower;
                item.IsExhausted = Flag(9);
                game.SyncLiveHandCost(item, Stat(8));
            }
            pointers[item.Id] = i + 1;
        }
        foreach (var quest in board.Quests ?? [])
        {
            var owner = players[quest.Own ? 0 : 1];
            var spell = TryCard(quest.Card) is { } card ? Entity.FromCard(owner, card) as Spell : null;
            if (spell is { IsAura: true }) spell = AuraSpellRules.Install(spell);
            else if (spell != null && ObjectiveRules.IsObjective(spell)) spell = ObjectiveRules.Install(spell);
            else if (spell == null || !QuestRules.Install(spell)) return (null, null, "quest " + quest.Card);
            spell.QuestProgress = quest.Progress;
            spell[GameTag.QUEST_PROGRESS_TOTAL] = quest.Total;
            spell[GameTag.EXHAUSTED] = quest.Used ? 1 : 0;
            if (spell.IsAura) AuraSpellRules.Resume(spell);  // shows the turns left
        }
        foreach (var secret in board.Secrets ?? [])
        {
            var owner = players[secret.Own ? 0 : 1];
            // The search takes the opponent's away; the network only sees how many there are.
            var card = TryCard(secret.Card) ?? Cards.All.FirstOrDefault(c => c.IsSecret && c.Implemented && c.Collectible
                && c.Class.ToString() == secret.Class && !owner.SecretZone.HasSameCard(c));
            if (card != null && Entity.FromCard(owner, card) is Spell waiting && SigilRules.IsSigil(waiting))
            {
                // Arms itself as when cast, then waits where everyone can see it.
                waiting.Power?.PowerTask?.Process(game, owner, waiting, null, new TaskStack());
                if (waiting.ActivatedTrigger == null) waiting.Power?.Trigger?.Activate(waiting);
                if (!SigilRules.Install(owner, waiting)) return (null, null, "sigil " + secret.Card);
                continue;
            }
            if (secret.Card != "" && card is not { IsSecret: true }) return (null, null, "secret " + secret.Card);
            if (card == null || owner.SecretZone.IsFull) continue;
            var spell = (Spell)Entity.FromCard(owner, card, zone: owner.SecretZone);
            if (secret.Own) spell.Power?.Trigger?.Activate(spell);
        }
        game.Player1.NumCardsPlayedThisTurn = board.Played;
        // Both players' cards of earlier turns. Each gets an entity number of its own: the opponent's are counted by it.
        var past = game.HistoryFacts;
        int entity = 1_000_000;
        foreach (var play in board.Plays ?? [])
            if (TryCard(play.Card) is { } card)
            {
                int who = players[play.Own ? 0 : 1].Id;
                long id = past.Sequence;
                past.Append(new ManaSpentFact(id, play.Turn, who, who, ++entity, 0, 0, HistoryPaymentKind.Play, id));
                past.Append(new CardPlayedFact(past.Sequence, play.Turn, who, who, entity, past.Definition(card), card, play.Original, id, 0));
                // Started and completed: the engine notes both, and the network counts both.
                if (card.Type == CardType.SPELL) foreach (var step in new[] { HistoryCastOutcome.Started, HistoryCastOutcome.Completed })
                    past.Append(new SpellCastFact(past.Sequence, play.Turn, who, who, entity, past.Definition(card), card, play.Original, past.Sequence,
                        HistoryCastKind.Player, step));
                past.Append(new CardPlayCompletedFact(past.Sequence, play.Turn, who, who, id));
            }
        game.SyncLiveTurnHistory();
        // What we saw already includes the help of the others on the board, which they give again here.
        game.AuraUpdate();
        for (int i = 0; i < placed.Length; i++)
            if (placed[i] is { } m)
            {
                int attack = (int)Math.Round(board.Tokens[i].Attrs[0] * 10), health = (int)Math.Round(board.Tokens[i].Attrs[1] * 10);
                // Writing sets the own part, reading adds the help.
                m.AttackDamage = attack;
                if (m.AttackDamage != attack) m.AttackDamage = 2 * attack - m.AttackDamage;
                int damage = m.Damage, full = health + damage;
                if (m.Health != health) { m[GameTag.HEALTH] = full; if (m.Health != health) m[GameTag.HEALTH] = full + health - m.Health; }
                if (m.Damage != damage) m.Damage = damage;
            }
        return (game, pointers, null);
    }

    // A win this turn with every card and the Hero Power, which the engine's own quick check (attacks only) does not see.
    // Each line found is played again with other dice before it counts.
    private static (BotAction[] Line, int Nodes, LethalOutcome Outcome) CoachWin(Game game, string[] remaining, int ms)
    {
        var fair = TryV7Simulation(() => FairBotState.Create(game, game.CurrentPlayer.PlayerId, 1, DeckStyle.Control,
            new FairOptions { TrackOwnDeck = true, MaterializeOwnDeckTriggers = true, RemoveOpponentSecrets = false, ShowOwnCarriedCards = true, ShowPublicCaptures = true,
                ExplicitOwnDeck = remaining.GroupBy(c => c).ToDictionary(g => g.Key, g => g.Count()) }));
        if (fair?.CanExpand != true || !LethalBound.Plausible(fair.Facts)) return (null, 0, LethalOutcome.None);
        var watch = System.Diagnostics.Stopwatch.StartNew();
        int nodes = 0;
        var seen = new HashSet<string>();
        var open = new Stack<(FairBotState State, BotAction[] Line, BotAction Next)>();
        // The same moves from here, minions on the far right; null when one of them is not possible.
        BotAction[] Replay(IEnumerable<BotAction> line, int dice, out bool won)
        {
            var state = dice == 0 ? fair : fair.WithArtificialSeed(dice);
            var done = new List<BotAction>();
            won = false;
            foreach (var step in line)
            {
                var move = state.Actions.Where(a => a.Type == step.Type && a.Source == step.Source && a.Target == step.Target
                    && a.ChooseOne == step.ChooseOne && a.ChoicesText == step.ChoicesText).MaxBy(a => a.Position);
                if (move == null) return null;
                var from = state;
                state = TryV7Simulation(() => from.Apply(move));
                if (state == null) return null;
                done.Add(move);
                if (state.Facts.Own.PlayState != PlayState.WON) { if (state.CanExpand) continue; return null; }
                won = true;
                break;
            }
            return [.. done];
        }
        // The engine replays a line four times, against every secret that fits. Many lines are tried here, so a lucky one
        // would get through that now and then: it must also hold on twelve other rolls.
        BotAction[] Sure(IEnumerable<BotAction> moves)
        {
            if (Replay(moves, 0, out bool won) is not { } line || !won) return null;
            var check = LethalJob.Verify(fair, line, 400);
            while (!check.IsDone) check.StepNode();
            if (check.Result.Outcome != LethalOutcome.Found) return null;
            for (int dice = 101; dice <= 112; dice++) if (Replay(line, dice, out won) == null || !won) return null;
            return line;
        }
        // Where a minion stands rarely decides a kill: only the far right is tried.
        void Open(FairBotState state, BotAction[] line)
        {
            var moves = LethalJob.ImmediateActions(state).Where(a => a.Type != PlayerTaskType.END_TURN).ToArray();
            if (line.Length < 20) foreach (var a in moves.GroupBy(a => (a.Type, a.Source, a.Target, a.ChooseOne)).Select(g => g.MaxBy(a => a.Position)).Reverse())
                open.Push((state, line, a));
        }
        Open(fair, []);
        while (open.Count > 0)
        {
            if (watch.ElapsedMilliseconds > ms) return (null, nodes, LethalOutcome.Incomplete);
            var (from, line, next) = open.Pop();
            nodes++;
            var state = TryV7Simulation(() => from.Apply(next));
            if (state == null) continue;
            var facts = state.Facts;
            BotAction[] now = [.. line, next];
            if (facts.Own.PlayState == PlayState.WON)
            {
                if (Sure(now) is not { } sure) continue;
                // Leave out every move the win does not need.
                for (int i = sure.Length - 2; i >= 0; i--)
                    if (Sure(sure.Where((_, n) => n != i)) is { } shorter) sure = shorter;
                return (sure, nodes, LethalOutcome.Found);
            }
            if (facts.Own.PlayState != PlayState.PLAYING || !state.CanExpand || facts.Turn != fair.Facts.Turn
                || facts.CurrentPlayerId != facts.Own.PlayerId || !LethalBound.Plausible(facts) || !seen.Add(CoachKey(facts))) continue;
            Open(state, now);
        }
        return (null, nodes, LethalOutcome.None);
    }

    // Two orders of the same moves mostly end here with the same key.
    private static string CoachKey(FairFacts f)
    {
        static string Card(FairCard c) => $"{c.EntityId}:{c.CardId}:{c.Cost}:{c.Attack}:{c.Health}:{c.Exhausted}:{c.Durability}:" +
            string.Join(',', c.Tags.Where(t => t.Value != 0).OrderBy(t => t.Key).Select(t => $"{(int)t.Key}={t.Value}"));
        static string Side(FairPlayer s) => $"{s.Mana}|{Card(s.Hero)}|{s.Hero.Armor}|{s.HeroPower.Exhausted}|{s.Weapon?.Attack}|{s.Weapon?.Durability}|" +
            string.Join(';', s.Board.Concat(s.Locations).Concat(s.Hand).Select(Card));
        return Side(f.Own) + "#" + Side(f.Opponent);
    }

    private static CoachReply CoachSearch(CoachBoard board, PlaySession session, ExperimentMeta meta)
    {
        var (game, pointers, skip) = CoachBuild(board, session.AiDeck, session.HumanDeck, session.Seed, meta);
        if (skip != null) return new(-1, -1, "skip", skip);
        session.Ai.CoachDeck(board.Remaining);
        int Index(PlayerTask task)
        {
            var a = DescribeAutoAction(task, pointers);
            return Array.FindIndex(board.Actions, x => x.ActionType == a.ActionType &&
                x.SourceTokenIdx == a.SourceTokenIdx && x.TargetTokenIdx == a.TargetTokenIdx && x.ChooseOne == a.ChooseOne);
        }
        var legal = Legal(game, 0).Where(t => Index(t) >= 0).ToList();
        // index -1: the simulator cannot reproduce every move the game offers.
        var known = legal.Select(Index).ToHashSet();
        // A few it lacks are no reason to plan nothing, as long as the network does not prefer one of those.
        if (known.Count != board.Actions.Length && (!known.Contains(board.Prefer) || known.Count * 2 < board.Actions.Length))
            return new(-1, -1, "skip", string.Join("; ", board.Actions.Where((_, i) => !known.Contains(i)).Select(x =>
            {
                string Card(int token) => token > 0 ? board.Tokens[token - 1].CardId : "-";
                return $"type {x.ActionType} {Card(x.SourceTokenIdx)} -> {Card(x.TargetTokenIdx)} choose {x.ChooseOne}";
            })));
        // Cards that are not on the table yet have no number here: 0. The app stops the line there.
        int Token(int entity) => entity <= 0 ? -1 : pointers.GetValueOrDefault(entity, 0);
        CoachStep[] Steps(IEnumerable<BotAction> actions) => actions?.Select(a => new CoachStep(a.Type switch
        {
            PlayerTaskType.PLAY_CARD => 0, PlayerTaskType.MINION_ATTACK => 1, PlayerTaskType.HERO_ATTACK => 2,
            PlayerTaskType.HERO_POWER => 3, PlayerTaskType.END_TURN => 5, _ => 4,
        }, Token(a.Source), Token(a.Target), a.ChooseOne, a.Position)).ToArray();

        var kill = CoachWin(game, board.Remaining, 1200).Line;
        if (kill is { Length: > 0 } && legal.FirstOrDefault(t => kill[0].Equals(BotAction.From(t))) is { } strike)
            return new(Index(strike), (strike as PlayCardTask)?.ZonePosition ?? -1, "lethal")
                { win = 1, root = 1, moves = new() { [Index(strike)] = 1 }, line = Steps(kill), replies = [] };

        session.Trace.BeforeDecision(game);
        var chosen = session.Ai.Choose(game, legal, false);
        var note = session.Ai.LastDecision;
        var found = note.Search;
        var moves = new Dictionary<int, double>();
        if (found?.Ev != null)
            for (int i = 0; i < found.Ev.Length; i++)
                if (double.IsFinite(found.Ev[i]) && Index(note.Tasks[i]) is >= 0 and var move)
                    moves[move] = Math.Max(moves.GetValueOrDefault(move, 0), Math.Round(found.Ev[i], 4));

        var line = Steps(session.Ai.CoachLine);

        var answers = found == null ? [] : session.Ai.CoachAnswersTo(found.Chosen);
        int count = Math.Max(1, answers.Count);
        return new(Index(chosen), (chosen as PlayCardTask)?.ZonePosition ?? -1, note.Kind.ToString())
        {
            win = note.Kind == "lethal" ? 1 : found?.Ev is { } ev && double.IsFinite(ev[found.Chosen])
                ? Math.Round(ev[found.Chosen], 4) : null,
            root = Math.Round(session.Ai.LastValue, 4), moves = moves, line = line,
            replies = answers.SelectMany(a => a.Cards).GroupBy(c => c).OrderByDescending(g => g.Count()).Take(6)
                .Select(g => new object[] { g.Key, Math.Round(g.Count() / (double)count, 3) }).ToArray(),
            damage = Math.Round(answers.Sum(a => Math.Max(0, a.Before - a.After)) / (double)count, 1),
            death = Math.Round(answers.Count(a => a.Dead) / (double)count, 3),
            state = board.Dump ? session.Ai.CoachRoot : null,
        };
    }
}
