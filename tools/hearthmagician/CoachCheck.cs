using System.Collections.Concurrent;
using SabberStoneCore.Enums;
using SabberStoneCore.Model;
using SabberStoneCore.Model.Entities;
using SabberStoneCore.Model.HistoryIndex;
using SabberStoneCore.Tasks.PlayerTasks;

internal static partial class TurnValueExperiment
{
    // coach-check decks=FILE games=N first=N seconds=N: decks play each other; every position is rebuilt the way a live one
    // is, and the moves and numbers of both are compared. Prints what differs, by card.
    public static int CoachCheck(string[] args)
    {
        var options = args.Select(a => a.Split('=', 2)).ToDictionary(a => a[0], a => a[1]);
        int Number(string key, int or) => options.TryGetValue(key, out var text) ? int.Parse(text) : or;
        var meta = ExperimentMeta.Load("black-empire");
        var decks = AutoDeckPool.Load(options["decks"], meta, false).Decks;
        if (options.TryGetValue("wins", out var wins)) return CoachWins(System.Text.Json.JsonSerializer.Deserialize<CoachBoard[]>(File.ReadAllText(wins)), decks, meta, Number("ms", 1500));
        if (options.TryGetValue("boards", out var boards)) return CoachReal(System.Text.Json.JsonSerializer.Deserialize<CoachBoard[]>(File.ReadAllText(boards)), decks, meta);
        int first = Number("first", 0), games = Number("games", 200);
        var until = DateTime.UtcNow.AddSeconds(Number("seconds", 50));
        var found = new ConcurrentDictionary<string, (int Count, string Where)>();
        int played = 0, positions = 0, clean = 0, unsearched = 0;
        void Note(string what, string where) => found.AddOrUpdate(what, (1, where), (_, old) => (old.Count + 1, old.Where));

        Parallel.For(first, first + games, new ParallelOptions { MaxDegreeOfParallelism = Number("workers", 2) }, seed =>
        {
            if (DateTime.UtcNow > until) return;
            var rng = new Random(seed);
            var a = decks[seed % decks.Length];
            var b = decks[rng.Next(decks.Length)];
            string at = "";
            try
            {
                var game = ImportedDeck.CreateGame(a, b, seed, meta);
                for (int step = 0; game.State != State.COMPLETE && game.Turn < 40 && DateTime.UtcNow < until; step++)
                {
                    var legal = Legal(game, step);
                    at = $"{a.Label} / {b.Label} seed {seed} turn {game.Turn} step {step}";
                    var me = game.CurrentPlayer;
                    if (game.Step != Step.BEGIN_MULLIGAN && legal.Count > 1 && legal[0].Controller == me && me.Choice == null)
                    {
                        Interlocked.Increment(ref positions);
                        int wrong = CoachCompare(game, me, legal, me == game.Player1 ? a : b, me == game.Player1 ? b : a, seed, meta, at, Note);
                        if (wrong == 0) Interlocked.Increment(ref clean);
                        if (wrong == 2) Interlocked.Increment(ref unsearched);
                    }
                    var active = legal.Where(t => t is not EndTurnTask).ToList();
                    Apply(game, game.Step == Step.BEGIN_MULLIGAN || active.Count == 0 || rng.Next(3) == 0 ? FastMove(game, legal) : active[rng.Next(active.Count)]);
                }
                Interlocked.Increment(ref played);
            }
            catch (Exception e) { Note("game stopped: " + e.GetType().Name + " " + e.Message.Split('\n')[0], at); }
        });
        Console.WriteLine($"decks {decks.Length} games {played} positions {positions} clean {clean} not searched {unsearched}");
        foreach (var (what, (count, where)) in found.OrderByDescending(x => x.Value.Count)) Console.WriteLine($"{count,6}  {what}   [{where}]");
        return 0;
    }

    // wins=FILE ms=N: looks for a win this turn in every position and prints how long it took.
    private static int CoachWins(CoachBoard[] boards, ImportedDeck[] decks, ExperimentMeta meta, int ms)
    {
        Parallel.For(0, boards.Length, new ParallelOptions { MaxDegreeOfParallelism = 3 }, n =>
        {
            var board = boards[n];
            ImportedDeck Pick(int side) => decks.First(d => d.Hero.Class.ToString().Equals(board.Classes[side], StringComparison.OrdinalIgnoreCase));
            var (game, pointers, skip) = CoachBuild(board, Pick(0), Pick(1), 1, meta);
            if (skip != null) { Console.WriteLine($"{n}: skipped {skip}"); return; }
            var started = System.Diagnostics.Stopwatch.StartNew();
            var (line, nodes, outcome) = CoachWin(game, board.Remaining, ms);
            Console.WriteLine($"{n} turn {board.Turn}: {outcome} {nodes} nodes {started.ElapsedMilliseconds} ms  " + string.Join(" > ", (line ?? []).Select(a =>
                $"{a.Type} {(pointers.TryGetValue(a.Source, out int t) ? Cards.FromId(board.Tokens[t - 1].CardId)?.Name : "")}")));
        });
        return 0;
    }

    // boards=FILE: positions of real matches, as the panel sent them. Prints each move the rebuilt game does not offer.
    private static int CoachReal(CoachBoard[] boards, ImportedDeck[] decks, ExperimentMeta meta)
    {
        var found = new Dictionary<string, (int Count, int At)>();
        int whole = 0, searched = 0;
        for (int n = 0; n < boards.Length; n++)
        {
            var board = boards[n];
            void Note(string what) => found[what] = (found.GetValueOrDefault(what).Count + 1, found.TryGetValue(what, out var old) ? old.At : n);
            ImportedDeck Pick(int side) => decks.First(d => d.Hero.Class.ToString().Equals(board.Classes[side], StringComparison.OrdinalIgnoreCase));
            try
            {
                var (game, pointers, skip) = CoachBuild(board, Pick(0), Pick(1), 1, meta);
                if (skip != null) { Note("skipped: " + skip); continue; }
                var known = Legal(game, 0).Select(t => DescribeAutoAction(t, pointers)).Select(x => (x.ActionType, x.SourceTokenIdx, x.TargetTokenIdx, x.ChooseOne)).ToHashSet();
                var missing = board.Actions.Where(x => !known.Contains((x.ActionType, x.SourceTokenIdx, x.TargetTokenIdx, x.ChooseOne))).ToArray();
                if (missing.Length == 0) whole++;
                if (missing.Length * 2 <= board.Actions.Length) searched++;
                foreach (var what in missing.Select(x => $"type {x.ActionType} {(x.SourceTokenIdx > 0 ? board.Tokens[x.SourceTokenIdx - 1].CardId : "-")}").Distinct()) Note("missing: " + what);
            }
            catch (Exception e) { Note($"failed: {e.GetType().Name} {e.Message.Split('\n')[0]} {e.StackTrace?.Split('\n').FirstOrDefault(l => l.Contains(" in "))?.Split('/').Last().Trim()}"); }
        }
        Console.WriteLine($"positions {boards.Length}, every move known {whole}, enough known to search {searched}");
        foreach (var (what, (count, at)) in found.OrderByDescending(x => x.Value.Count)) Console.WriteLine($"{count,6}  {what}   [position {at}, turn {boards[at].Turn}]");
        return 0;
    }

    private static IEnumerable<CardPlayedFact> PlayedCards(HistoryFacts history)
    {
        var played = new List<CardPlayedFact>();
        foreach (var fact in history.Scan(HistoryKinds<CardPlayedFact>.Mask)) if (fact is CardPlayedFact play) played.Add(play);
        return played;
    }

    // 0: the same. 1: something differs. 2: the live coach would not search it.
    private static int CoachCompare(Game game, Controller me, List<PlayerTask> legal, ImportedDeck own, ImportedDeck enemy,
        int seed, ExperimentMeta meta, string at, Action<string, string> note)
    {
        AutoState View(Game source, Controller who, out Dictionary<int, int> pointers)
        {
            var facts = new V7Observation(1, who.PlayerId, null, null).Observe(source, who, who.Opponent.SecretZone.Count(c => c.IsSecret));
            var (history, hidden) = ReadableAutoHistory(source, who);
            return EncodeAutoState(source, who, facts, CollectOpponentPlays(history, who, hidden), new double[12], 0, out pointers, handTokens: true);
        }
        var state = View(game, me, out var numbers);
        // The live panel sends what stands on the table and our hand: heroes, cards, Hero Powers.
        var holder = new Dictionary<int, int>();
        foreach (var (entity, token) in numbers) holder[token - 1] = entity;
        foreach (var p in new[] { me, me.Opponent })
        {
            int at6 = Array.FindIndex(state.Tokens, t => t.Zone == (p == me ? 6 : 7) && t.CardId == p.Hero.HeroPower.Card.Id);
            if (at6 >= 0) holder.TryAdd(at6, p.Hero.HeroPower.Id);
        }
        var shown = Enumerable.Range(0, state.Tokens.Length).Where(i => state.Tokens[i].Zone is >= 1 and <= 5 ||
            holder.TryGetValue(i, out int id) && game.IdEntityDic[id] is HeroPower).ToArray();
        var place = shown.Select((i, n) => (i, n)).ToDictionary(x => x.i + 1, x => x.n + 1);
        var entities = numbers.Where(x => place.ContainsKey(x.Value)).ToDictionary(x => x.Key, x => place[x.Value]);
        var byToken = entities.ToDictionary(x => x.Value, x => game.IdEntityDic[x.Key]);
        foreach (var (i, id) in holder) if (place.TryGetValue(i + 1, out int n)) byToken.TryAdd(n, game.IdEntityDic[id]);
        CoachMove Move(AutoAction x) => new(x.ActionType, x.SourceTokenIdx, x.TargetTokenIdx, x.ChooseOne);
        var moves = legal.Select(t => Move(DescribeAutoAction(t, entities))).Distinct().ToArray();
        var players = new[] { me, me.Opponent };
        var board = new CoachBoard(0, game.Turn, [.. players.Select(p => p.HeroClass.ToString())],
            [.. shown.Select((i, n) =>
            {
                var t = state.Tokens[i];
                var e = byToken.GetValueOrDefault(n + 1);
                return new CoachToken(t.CardId, t.Zone, [.. t.Attrs.Select(x => (double)x)], e is Minion m ? m[GameTag.NUM_TURNS_IN_PLAY] : 2,
                    e is BoardObject { Location: not null } ? e[GameTag.LOCATION_ACTION_COOLDOWN] : e?[GameTag.NUM_ATTACKS_THIS_TURN] ?? 0, t.Slot);
            })],
            [.. me.DeckZone.Select(c => c.Card.Id)], me.Opponent.DeckZone.Count, me.NumCardsPlayedThisTurn, moves,
            First: game.FirstPlayer == me,
            Plays: [.. PlayedCards(game.HistoryFacts).Where(f => f.Turn < game.Turn)
                .Select(f => new CoachPlay(Cards.FromAssetId(f.DbfId).Id, f.Turn, f.ControllerId == me.Id, f.StartedInDeck))],
            Quests: [.. players.SelectMany(p => p.SecretZone.ModernQuests.Concat(p.SecretZone.Auras).Concat(p.SecretZone.Waiting.Where(SabberStoneCore.Actions.ObjectiveRules.IsObjective))
                .Select(q => new CoachQuest(q.Card.Id, q.QuestProgress, q[GameTag.QUEST_PROGRESS_TOTAL], p == me, q[GameTag.EXHAUSTED] == 1)))],
            Weapons: [.. players.Where(p => p.Hero.Weapon != null).Select(p => new CoachWeapon(p.Hero.Weapon.Card.Id, p.Hero.Weapon.AttackDamage, p.Hero.Weapon.Durability, p == me))],
            Secrets: [.. players.SelectMany(p => p.SecretZone.Where(s => s.IsSecret).Select(s => new CoachSecret(p == me ? s.Card.Id : "", s.Card.Class.ToString(), p == me))
                .Concat(p.SecretZone.Waiting.Where(SabberStoneCore.Actions.SigilRules.IsSigil).Select(s => new CoachSecret(s.Card.Id, "", p == me))))]);

        Game copy; Dictionary<int, int> pointers; string skip;
        try { (copy, pointers, skip) = CoachBuild(board, own, enemy, seed, meta); }
        catch (Exception e)
        {
            var frame = e.StackTrace?.Split('\n').FirstOrDefault(l => l.Contains(" in ")) ?? "";
            note($"rebuild failed: {e.GetType().Name} {e.Message.Split('\n')[0]} {frame.Split('/').Last().Trim()}", at);
            return 2;
        }
        if (skip != null) { note("rebuild skipped: " + skip, at); return 2; }

        string Name(int token) => token > 0 ? board.Tokens[token - 1].CardId + " " + Cards.FromId(board.Tokens[token - 1].CardId)?.Name : "-";
        string[] kinds = ["play", "attack", "hero attack", "hero power", "choose", "end", "old god", "trade", "location", "prepare"];
        int wrong = 0;
        var theirs = Legal(copy, 0).Select(t => Move(DescribeAutoAction(t, pointers))).ToHashSet();
        foreach (var source in moves.Except(theirs).Select(x => $"{kinds[x.ActionType]} {Name(x.SourceTokenIdx)}").Distinct()) { note("move missing: " + source, at); wrong = 1; }
        foreach (var source in theirs.Except(moves).Select(x => $"{kinds[x.ActionType]} {Name(x.SourceTokenIdx)}").Distinct()) { note("move too many: " + source, at); wrong = 1; }
        int known = moves.Count(theirs.Contains);
        int verdict = known * 2 < moves.Length ? 2 : wrong;

        var again = View(copy, copy.Player1, out var second);
        foreach (var (entity, token) in pointers)
        {
            if (!second.TryGetValue(entity, out int n)) { if (board.Tokens[token - 1].Zone is 6 or 7) continue; note($"card lost: {Name(token)}", at); verdict = Math.Max(verdict, 1); continue; }
            var (x, y) = (state.Tokens[shown[token - 1]], again.Tokens[n - 1]);
            var off = Enumerable.Range(0, x.Attrs.Length).Where(k => Math.Abs(x.Attrs[k] - y.Attrs[k]) > .001).ToArray();
            if (off.Length == 0) continue;
            note($"numbers zone {x.Zone} {Name(token)}: {string.Join(" ", off.Select(k => k))}", at + " " + string.Join(" ", off.Select(k => $"{k}:{x.Attrs[k]:0.##}>{y.Attrs[k]:0.##}")));
            verdict = Math.Max(verdict, 1);
        }
        return verdict;
    }
}
