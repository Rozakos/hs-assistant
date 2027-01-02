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
    private record CoachToken(string CardId, int Zone, double[] Attrs, int Age, int Attacks);
    private record CoachMove(int ActionType, int SourceTokenIdx, int TargetTokenIdx, int ChooseOne);
    private record CoachBoard(long Id, int Turn, string[] Classes, CoachToken[] Tokens, string[] Remaining,
        int EnemyDeck, int Played, CoachMove[] Actions);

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
                Console.WriteLine("COACH " + JsonSerializer.Serialize(
                    new { id, result.index, result.position, result.mode, result.missing }));
            }
            catch (Exception e)
            {
                Console.Error.WriteLine(e);
                Console.WriteLine("COACH " + JsonSerializer.Serialize(new { id, error = e.Message }));
            }
        }
        return 0;
    }

    private record CoachReply(int index, int position, string mode, string missing = null);

    private static CoachReply CoachSearch(CoachBoard board, PlaySession session, ExperimentMeta meta)
    {
        var own = session.AiDeck;
        var enemy = session.HumanDeck;
        var config = new GameConfig
        {
            Player1HeroClass = own.Hero.Class, Player2HeroClass = enemy.Hero.Class,
            Player1HeroCard = own.Hero, Player2HeroCard = enemy.Hero,
            Player1Deck = [], Player2Deck = [], StartPlayer = 1, RandomSeed = session.Seed,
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
        game.BeginLiveSnapshotHistory();
        var rng = new Random(session.Seed);
        foreach (var id in board.Remaining.OrderBy(_ => rng.Next()))
            Entity.FromCard(game.Player1, Cards.FromId(id), zone: game.Player1.DeckZone);
        // Only counts are public. The fair search samples replies with the prediction head.
        int enemyHand = (int)Math.Round(board.Tokens[1].Attrs[14] * 10);
        for (int i = 0; i < board.EnemyDeck + enemyHand; i++)
            Entity.FromCard(game.Player2, enemy.Main[i % enemy.Main.Length],
                zone: i < enemyHand ? game.Player2.HandZone : game.Player2.DeckZone);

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
                p.BaseMana = Stat(12);
                p.UsedMana = Math.Max(0, Stat(12) - Stat(11));
                p.TemporaryMana = Math.Max(0, Stat(11) - Stat(12));
                // Attack from a Hero Power or a card, this turn only. Python declines positions with a weapon.
                if (p == game.Player1 && Stat(3) > 0)
                {
                    SabberStoneCore.Enchants.Effects.Attack_N(Stat(3)).ApplyTo(p.Hero, true);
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
            else if (t.Zone <= 5)
            {
                var m = (Minion)Add(p, t.CardId, Zone.PLAY);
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
        game.Player1.NumCardsPlayedThisTurn = board.Played;
        game.SyncLiveTurnHistory();
        int Index(PlayerTask task)
        {
            var a = DescribeAutoAction(task, pointers);
            return Array.FindIndex(board.Actions, x => x.ActionType == a.ActionType &&
                x.SourceTokenIdx == a.SourceTokenIdx && x.TargetTokenIdx == a.TargetTokenIdx && x.ChooseOne == a.ChooseOne);
        }
        var legal = Legal(game, 0).Where(t => Index(t) >= 0).ToList();
        // index -1: the simulator cannot reproduce every move the game offers.
        var known = legal.Select(Index).ToHashSet();
        if (known.Count != board.Actions.Length)
            return new(-1, -1, "skip", string.Join("; ", board.Actions.Where((_, i) => !known.Contains(i)).Select(x =>
            {
                string Card(int token) => token > 0 ? board.Tokens[token - 1].CardId : "-";
                return $"type {x.ActionType} {Card(x.SourceTokenIdx)} -> {Card(x.TargetTokenIdx)} choose {x.ChooseOne}";
            })));
        session.Trace.BeforeDecision(game);
        var chosen = session.Ai.Choose(game, legal, false);
        return new(Index(chosen), (chosen as PlayCardTask)?.ZonePosition ?? -1,
                   session.Ai.LastDecision.Kind.ToString());
    }
}
