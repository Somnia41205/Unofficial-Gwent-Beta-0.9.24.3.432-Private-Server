using System;
using System.Collections.Generic;
using GwentGameplay;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>
    /// Finds the best answer to one question of the match. First every play is tried on copies, with its
    /// targets and choices, and the result is rated. The best ones are compared again under other guesses about
    /// hidden cards and luck; strong players also play the round on for both sides there.
    /// </summary>
    internal sealed class SmartAISearch
    {
        /// <summary>Chance to win for <paramref name="me"/>, 0 to 1.</summary>
        internal delegate float Rating(GameController game, EPlayerId me, EPlayerId mover);
        /// <summary>Points a card brings on a good occasion; 0 if unknown.</summary>
        internal delegate float Worth(int template);
        /// <summary>The rating after swapping a card (0: none).</summary>
        internal delegate float Swapping(GameController game, EPlayerId me, int template, List<int> gone);

        private const float Failed = -1f;

        private sealed class Node
        {
            internal GameController Game;
            internal List<Move> Options;
            internal Node[] Children;
            internal float[] Best;
            internal int[] Visits;
            internal bool[] Closed;
            internal int Open, Total;
        }

        internal struct Play { internal List<Move> Path; internal float Value; internal int Samples; internal float Lead; }

        private readonly EPlayerId _me;
        private readonly Random _random;
        private readonly Rating _rate;
        private readonly Worth _worth;
        private readonly Swapping _swapped;
        private readonly SmartAILevel _level;
        internal volatile bool Stop;
        internal int Looked;
        /// <summary>The best chance to win that was found; 0: lost for certain.</summary>
        internal float Outlook;
        private string _wentOnTo;   // for the log
        private Exception _trouble;
        private int _lead;          // ours, in the position rated last
        private int _before;        // ours now
        private int _hand;          // our cards
        private ushort _leader;     // our leader, 0 if already played
        private int _reached;       // ours right after the play that was repeated last
        private int _round;         // the round we are deciding in
        private int _ahead;         // turns to play on; choosing targets is decided without that
        internal List<Play> Ranking = new List<Play>();

        internal SmartAISearch(EPlayerId me, SmartAILevel level, Rating rate, Worth worth, Swapping swapped, Random random)
        {
            _me = me; _level = level; _rate = rate; _worth = worth; _swapped = swapped; _random = random;
        }

        /// <summary>The best answer to the open request; <paramref name="real"/> is only copied, never changed.</summary>
        internal Move Think(GameController real)
        {
            Ranking.Clear(); Looked = 0; Outlook = 0;
            RequestMulliganAction swap = SmartAI.Open(real, _me) as RequestMulliganAction;
            if (swap != null) return Swap(real, swap);
            Node root = Look(Guessed(real));
            if (root == null) throw new Exception("nothing to decide: the match asks " + SmartAI.Open(real, _me) + ", the copy went on to " + _wentOnTo);
            if (root.Options.Count == 1) { Move only = root.Options[0]; Drop(root); return only; }
            Player player = real.PlayerManager.GetPlayer(_me);
            int lead = player.CurrentScore - player.OpponentScore, last = root.Options.Count - 1;
            _round = real.RoundManager.CurrentRoundIndex;
            _before = lead;
            BoardSide side = real.CardManager.BoardManager.GetBoardSide(_me);
            _hand = side.Hand.NumCards;
            _leader = side.Leader.NumCards > 0 ? side.Leader.Cards[0].Id : (ushort)0;
            _ahead = SmartAI.IsNewTurn(SmartAI.Open(real, _me)) ? _level.Ahead : 0;
            bool canPass = root.Options[last].What == Move.Kind.Pass;
            bool greedy = _random.NextDouble() < _level.Greed;
            // not even a beginner plays on then
            if (canPass && SmartAI.HasWonRound(player)) { Outlook = 1; Move pass = root.Options[last]; Drop(root); return pass; }
            List<Move>[] bestPath = new List<Move>[root.Options.Count];
            int[] leads = new int[root.Options.Count];
            while (root.Open > 0 && Looked < _level.Tries && !Stop)
            {
                List<Move> path = new List<Move>();
                int first = Pick(root, true);
                float before = root.Visits[first] == 0 ? Failed : root.Best[first];
                float value = Descend(root, first, path);
                if (value > before || bestPath[first] == null) { bestPath[first] = path; leads[first] = _lead; }
            }
            for (int i = 0; i < bestPath.Length; i++)
                if (bestPath[i] != null && root.Best[i] > Failed) Ranking.Add(new Play { Path = bestPath[i], Value = root.Best[i], Samples = 1, Lead = leads[i] });
            Drop(root);
            if (Ranking.Count == 0) throw new Exception("no play works, " + SmartAI.Open(real, _me) + ": " + _trouble);
            if (greedy && Ranking.Count > 1) Ranking.RemoveAll(x => x.Path[0].What == Move.Kind.Pass);
            // nothing to save cards for in the last round: pass only if every card would do harm
            if (canPass && _round >= 2 && !player.OpponentPlayer.HasPassed && Ranking.Exists(x => x.Path[0].What != Move.Kind.Pass && x.Lead >= lead))
                Ranking.RemoveAll(x => x.Path[0].What == Move.Kind.Pass || x.Lead < lead);
            bool thrifty = _level.Thrift > 0 && canPass && !player.OpponentPlayer.HasPassed;
            if (thrifty) Reconsider(lead, 1);
            Ranking.Sort((x, y) => y.Value.CompareTo(x.Value));
            Compare(real, lead, thrifty);
            return Choose(canPass ? _level.Slip : _level.Slip * 0.3);
        }

        /// <summary>Which card to swap at the start of a round. We know our deck, so every card that can come is looked at.</summary>
        private Move Swap(GameController real, RequestMulliganAction request)
        {
            List<int> gone = SmartAI.SwappedBefore(request);
            foreach (Move move in SmartAI.Options(real, request))
                Ranking.Add(new Play { Path = new List<Move> { move }, Value = _swapped(real, _me, move.What == Move.Kind.KeepHand ? 0 : move.Template, gone), Samples = 1 });
            Looked = Ranking.Count;
            float keep = Ranking.Find(x => x.Path[0].What == Move.Kind.KeepHand).Value;
            Ranking.Sort((x, y) => y.Value.CompareTo(x.Value));
            Move best = Choose(_level.Slip * 0.3);
            if (best.What != Move.Kind.Mulligan || request.NumMulligans < 2) return best;
            // With more swaps to come, first the one with the most copies in the deck: they can't be drawn any more then.
            List<Card> deck = real.CardManager.BoardManager.GetLocation(_me, ELocation.Deck).Cards;
            int most = deck.FindAll(x => x.Template.Id == best.Template).Count;
            for (int i = 0; i < Ranking.Count && i < request.NumMulligans && Ranking[i].Value > keep; i++)
            {
                Move other = Ranking[i].Path[0];
                int copies = deck.FindAll(x => x.Template.Id == other.Template).Count;
                if (copies > most) { most = copies; best = other; }
            }
            return best;
        }

        /// <summary>A card that brings far less now than it usually does is better kept, and so is the leader while
        /// there are many other cards: it is always there when it is needed.</summary>
        private void Reconsider(float lead, int sign)
        {
            for (int i = 0; i < Ranking.Count; i++)
            {
                Play play = Ranking[i];
                if (play.Path[0].What != Move.Kind.Play) continue;
                play.Value -= sign * _level.Thrift * Math.Max(0f, 0.9f * _worth(play.Path[0].Template) - (play.Lead - lead));
                if (play.Path[0].Card == _leader) play.Value -= sign * _level.Patience * _hand;
                Ranking[i] = play;
            }
        }

        /// <summary>The leading plays again, under other guesses about luck and hidden cards.</summary>
        private void Compare(GameController real, float lead, bool thrifty)
        {
            int finalists = Math.Min(_level.Finalists, Ranking.Count);
            if (finalists < 2) return;
            if (thrifty) Reconsider(lead, -1);      // the ratings without that, so that they can be averaged
            for (int g = 1; g < _level.Guesses && !Stop; g++)
            {
                GameController guess = Guessed(real);
                for (int i = 0; i < finalists; i++)
                {
                    Play play = Ranking[i];
                    float value;
                    try { value = Repeat(guess, play.Path); }
                    catch (Exception) { continue; }
                    play.Value = (play.Value * play.Samples + value) / (play.Samples + 1);
                    play.Lead = (play.Lead * play.Samples + _reached) / (play.Samples + 1);
                    play.Samples++;
                    Ranking[i] = play;
                }
                guess.Dispose();
            }
            Ranking.RemoveRange(finalists, Ranking.Count - finalists);
            if (thrifty) Reconsider(lead, 1);
            Ranking.Sort((x, y) => y.Value.CompareTo(x.Value));
        }

        private Move Choose(double slip)
        {
            Play best = Ranking[0];
            if (slip <= 0 || best.Path[0].What == Move.Kind.Pass) return best.Path[0];
            // A slip is a card that is not quite the best: never a senseless pass, never plain nonsense, and
            // never the leader while there are plenty of other cards.
            List<Play> sane = Ranking.FindAll(x => x.Path[0].What != Move.Kind.Pass && x.Value >= best.Value - 3 * slip
                && (x.Path[0].Card != _leader || _hand <= 6 || x.Path[0].Card == best.Path[0].Card));
            double sum = 0;
            foreach (Play play in sane) sum += Math.Exp((play.Value - best.Value) / slip);
            double at = _random.NextDouble() * sum;
            foreach (Play play in sane)
            {
                at -= Math.Exp((play.Value - best.Value) / slip);
                if (at <= 0) return play.Path[0];
            }
            return best.Path[0];
        }

        private GameController Guessed(GameController real)
        {
            GameController copy = SmartAI.Copy(real);
            SmartAI.Guess(copy, _me, _random);
            return copy;
        }

        /// <summary>Lets a copy run on; a node if it is still up to us, otherwise null.</summary>
        private Node Look(GameController game)
        {
            ARequestAction request = SmartAI.Run(game, _me);
            bool first = Looked == 0; Looked++;
            for (int i = 0; request != null && request.PlayerId == _me && (first || !SmartAI.IsNewTurn(request)) && (first || !(request is RequestMulliganAction)); i++)
            {
                List<Move> options = SmartAI.Options(game, request);
                if (options.Count > 0)
                    return new Node { Game = game, Options = options, Children = new Node[options.Count], Best = new float[options.Count], Visits = new int[options.Count], Closed = new bool[options.Count], Open = options.Count };
                if (i > 20) break;
                SmartAI.Skip(game.PlayerManager.GetPlayer(_me), request);
                request = SmartAI.Run(game, _me);
            }
            if (first) _wentOnTo = (EGameStateId)game.StateMachine.GetCurrentStateID() + " " + request;
            return null;
        }

        private float Rate(GameController game)
        {
            float chance = Chance(game);
            if (chance > Outlook) Outlook = chance;
            if (_level.Haste <= 0) return chance;
            return (1 - _level.Haste) * chance + _level.Haste * (0.5f + 0.5f * (float)Math.Tanh((_lead - _before) / 20f));
        }

        private float Chance(GameController game)
        {
            Player player = game.PlayerManager.GetPlayer(_me);
            _lead = game.RoundManager.CurrentRoundIndex == _round ? player.CurrentScore - player.OpponentScore : 0;
            EPlayerId winner = game.RoundManager.GetWinner();
            if (winner != 0) return Result(winner);
            float value = _rate(game, _me, game.PlayerManager.CurrentPlayerId);
            if (!player.OpponentPlayer.HasPassed || player.HasPassed || !SmartAI.IsNewTurn(SmartAI.Open(game))) return value;
            // The opponent is done with this round: we can end it right away, and what comes then is easier to rate.
            // Ahead, that is also what we will do. (Only called for copies that are thrown away afterwards.)
            bool ahead = _lead > 0;
            player.AskPass();
            SmartAI.Run(game); Looked++;
            winner = game.RoundManager.GetWinner();
            float ended = winner != 0 ? Result(winner) : _rate(game, _me, 0);
            return ahead ? ended : Math.Max(value, ended);
        }

        private float Result(EPlayerId winner)
        {
            return winner == EPlayerId.AllPlayers ? 0.5f : winner == _me ? 1f : 0f;
        }

        private int Pick(Node node, bool top)
        {
            // first a few looks at everything, then mostly at what is promising
            int wanted = top ? 3 : 1, best = -1; double value = double.MinValue;
            for (int i = 0; i < node.Options.Count; i++)
            {
                if (node.Closed[i]) continue;
                double score = node.Visits[i] < wanted ? 10 - node.Visits[i] + _random.NextDouble() : node.Best[i] + 0.06 * Math.Sqrt(Math.Log(node.Total + 1) / node.Visits[i]);
                if (score > value) { value = score; best = i; }
            }
            return best;
        }

        private float Descend(Node node, int option, List<Move> path)
        {
            float value;
            path.Add(node.Options[option]);
            Node child = node.Children[option];
            if (child == null)
            {
                GameController game = node.Open == 1 && node.Visits[option] == 0 ? node.Game : SmartAI.Copy(node.Game);
                if (game == node.Game) node.Game = null;
                value = Failed;
                try
                {
                    SmartAI.Answer(game.PlayerManager.GetPlayer(_me), SmartAI.Open(game, _me), node.Options[option]);
                    child = Look(game);
                    if (child == null) value = Rate(game);
                }
                catch (Exception e) { child = null; _trouble = e; }     // some effects trip over on a copy; then this is not an option
                if (child == null) { Drop(game); node.Closed[option] = true; node.Open--; }
                else { node.Children[option] = child; value = Descend(child, Pick(child, false), path); }
            }
            else value = Descend(child, Pick(child, false), path);
            if (child != null && child.Open == 0 && !node.Closed[option]) { node.Closed[option] = true; node.Open--; Drop(child); node.Children[option] = null; }
            node.Best[option] = node.Visits[option] == 0 ? value : Math.Max(node.Best[option], value);
            node.Visits[option]++; node.Total++;
            return value;
        }

        /// <summary>Plays the same answers on another copy; where they are not on offer, a few others are tried.</summary>
        private float Repeat(GameController guess, List<Move> path)
        {
            GameController game = SmartAI.Copy(guess);
            ARequestAction request = SmartAI.Run(game, _me);
            for (int i = 0; ; i++)
            {
                Player player = game.PlayerManager.GetPlayer(_me);
                List<Move> options = SmartAI.Options(game, request);
                int at = -1;
                for (int o = 0; i < path.Count && o < options.Count && at < 0; o++) if (Same(options[o], path[i])) at = o;
                if (at < 0 && options.Count > 0) at = _random.Next(options.Count);
                if (at < 0) SmartAI.Skip(player, request); else SmartAI.Answer(player, request, options[at]);
                request = SmartAI.Run(game, _me); Looked++;
                if (request == null || request.PlayerId != _me || SmartAI.IsNewTurn(request) || request is RequestMulliganAction || i > 40) break;
            }
            Player self = game.PlayerManager.GetPlayer(_me);
            _reached = game.RoundManager.CurrentRoundIndex == _round ? self.CurrentScore - self.OpponentScore : _before;
            for (int turn = 0; turn < _ahead && request != null && SmartAI.IsNewTurn(request) && !Stop; turn++)
            {
                if (game.RoundManager.CurrentRoundIndex != _round) break;
                game = Turn(game, request.PlayerId, out request);
            }
            float value = Rate(game);
            game.Dispose();
            return value;
        }

        /// <summary>One turn on a copy, by either side: the best of a few plays, each side judging for itself.</summary>
        private GameController Turn(GameController game, EPlayerId who, out ARequestAction next)
        {
            Player player = game.PlayerManager.GetPlayer(who);
            List<Move> options = SmartAI.Options(game, SmartAI.Open(game));
            int lead = player.CurrentScore - player.OpponentScore, count = options.Count;
            if (player.OpponentPlayer.HasPassed && lead > 0) { options.RemoveRange(0, count - 1); count = 1; }
            else if (_round >= 2 && !player.OpponentPlayer.HasPassed && count > 1) options.RemoveAt(--count);
            for (int i = count - 1; i > 0; i--) { int j = _random.Next(i + 1); Move move = options[i]; options[i] = options[j]; options[j] = move; }
            GameController best = null; ARequestAction bestNext = null; float bestValue = float.MinValue;
            for (int i = 0; i < count && i < _level.Replies; i++)
            {
                GameController copy = SmartAI.Copy(game);
                Player self = copy.PlayerManager.GetPlayer(who);
                ARequestAction request;
                float value;
                try
                {
                    SmartAI.Answer(self, SmartAI.Open(copy), options[i]);
                    request = SmartAI.Run(copy); Looked++;
                    for (int k = 0; k < 40 && request != null && request.PlayerId == who && !SmartAI.IsNewTurn(request) && !(request is RequestMulliganAction); k++)
                    {
                        List<Move> nested = SmartAI.Options(copy, request);
                        if (nested.Count == 0) SmartAI.Skip(self, request);
                        else SmartAI.Answer(self, request, nested[_random.Next(nested.Count)]);
                        request = SmartAI.Run(copy);
                    }
                    EPlayerId winner = copy.RoundManager.GetWinner();
                    value = winner == 0 ? _rate(copy, who, copy.PlayerManager.CurrentPlayerId) : winner == EPlayerId.AllPlayers ? 0.5f : winner == who ? 1 : 0;
                }
                catch (Exception) { Drop(copy); continue; }
                if (value > bestValue) { if (best != null) best.Dispose(); best = copy; bestNext = request; bestValue = value; }
                else copy.Dispose();
            }
            if (best == null) throw new Exception("no play works");
            next = bestNext;
            game.Dispose();
            return best;
        }

        private static bool Same(Move a, Move b)
        {
            return a.What == b.What && a.Template == b.Template && (a.What == Move.Kind.Choice || a.Card == b.Card)
                && a.Row.Equals(b.Row) && a.Position.PlayerId == b.Position.PlayerId && a.Position.Location == b.Position.Location && a.Position.Index == b.Position.Index;
        }

        private static void Drop(GameController game)
        {
            try { game.Dispose(); } catch (Exception) { }
        }

        private static void Drop(Node node)
        {
            if (node == null) return;
            foreach (Node child in node.Children) Drop(child);
            if (node.Game != null) Drop(node.Game);
            node.Game = null;
        }
    }
}
