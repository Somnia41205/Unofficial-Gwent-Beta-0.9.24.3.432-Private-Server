using System;
using System.Collections.Generic;
using System.IO;
using GwentGameplay;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>What a player can see of a position, as numbers and card lists.</summary>
    internal sealed class Position
    {
        internal const int Numbers = 68;
        internal const int Lists = 7; // hand, own deck, own board, their board, own graveyard, their graveyard, their known hand
        internal readonly float[] X = new float[Numbers];
        internal readonly List<int>[] Cards = new List<int>[Lists];

        internal Position() { for (int i = 0; i < Lists; i++) Cards[i] = new List<int>(); }

        private const ELocationToken Boons = ELocationToken.GoldenFroth | ELocationToken.Moonlight;

        internal void Read(GameController game, EPlayerId me, EPlayerId mover)
        {
            Array.Clear(X, 0, Numbers);
            for (int i = 0; i < Lists; i++) Cards[i].Clear();
            Player mine = game.PlayerManager.GetPlayer(me), his = game.PlayerManager.GetOpponentPlayer(me);
            BoardManager board = game.CardManager.BoardManager;
            RoundInfo round = game.RoundManager.CurrentRound;
            int a = mine.CurrentScore, b = his.CurrentScore, d = a - b;
            X[0] = mine.Crowns; X[1] = his.Crowns; X[2] = game.RoundManager.CurrentRoundIndex >= 2 ? 1 : 0;
            X[3] = d / 20f; X[4] = Tanh(d / 4f); X[5] = Tanh(d / 12f); X[6] = Tanh(d / 35f);
            X[7] = a / 60f; X[8] = b / 60f;
            X[9] = mine.HasPassed ? 1 : 0; X[10] = his.HasPassed ? 1 : 0; X[11] = mover == me ? 1 : 0;
            Side(board.GetBoardSide(me), true, Cards[2], Cards[4], 0);
            Side(board.GetBoardSide(his.Id), false, Cards[3], Cards[5], 1);
            Location hand = board.GetLocation(me, ELocation.Hand), theirs = board.GetLocation(his.Id, ELocation.Hand);
            int shown = 0, seen = 0;
            foreach (Card card in hand.Cards) { Cards[0].Add(card.Template.Id); if (card.Visibility == ECardVisibility.Both) shown++; }
            foreach (Card card in theirs.Cards) if (card.Visibility == ECardVisibility.Both) { Cards[6].Add(card.Template.Id); seen++; }
            Leader(board, me, Cards[0]); Leader(board, his.Id, Cards[6]);
            X[60] = Cards[0].Count - hand.Cards.Count; X[61] = Cards[6].Count - seen;       // leaders still to come
            Location deck = board.GetLocation(me, ELocation.Deck);
            foreach (Card card in deck.Cards) Cards[1].Add(card.Template.Id);
            // cards that grew before they were played, such as Nekkers in the deck; what the opponent's hidden cards did stays unknown
            X[64] = Grown(hand.Cards) / 10f; X[65] = Grown(deck.Cards) / 15f;
            X[66] = Grown(board.GetBoardSide(me).Graveyard.Cards) / 15f; X[67] = Grown(board.GetBoardSide(his.Id).Graveyard.Cards) / 15f;
            int n = hand.Cards.Count, m = theirs.Cards.Count;
            X[12] = n / 10f; X[13] = m / 10f; X[14] = (n - m) / 5f;
            X[15] = deck.Cards.Count / 20f; X[16] = board.GetLocation(his.Id, ELocation.Deck).Cards.Count / 20f;
            Faction(37, mine.FactionId); Faction(43, his.FactionId);
            X[49] = round == null ? 0 : round.TurnIndex / 20f;
            X[50] = shown / 5f; X[51] = seen / 5f;
            X[58] = X[4] * X[10]; X[59] = X[4] * X[9];
        }

        private void Side(BoardSide side, bool own, List<int> board, List<int> grave, int offset)
        {
            Location[] rows = { side.Melee, side.Ranged, side.Siege };
            for (int r = 0; r < 3; r++)
            {
                Location row = rows[r];
                bool boon = (row.Token & Boons) != 0, hazard = !boon && row.Token != 0;
                if (hazard) { X[25 + offset] += 1 / 3f; X[23 + offset] += row.Cards.Count / 9f; }
                if (boon) X[27 + offset] += 1 / 3f;
                X[52 + 3 * offset + r] = row.GetScore() / 40f;
                foreach (Card card in row.Cards)
                {
                    X[17 + offset] += 1 / 15f;
                    if (card.IsAmbushWaitingToTrigger) { X[21 + offset] += 1; if (!own) continue; }
                    ECardToken tokens = card.Data.Tokens.Tokens;
                    if ((tokens & ECardToken.Resilience) != 0) X[19 + offset] += card.Power / 20f;
                    // a locked card is just its power; a lock only counts if it stopped something
                    if ((tokens & ECardToken.Lock) == 0) board.Add(card.Template.Id);
                    else if (Lasting(card.Ability)) X[31 + offset] += 1 / 5f;
                    X[29 + offset] += card.Armor / 20f;
                    if (card.Power / 30f > X[33 + offset]) X[33 + offset] = card.Power / 30f;
                }
            }
            foreach (Card card in side.Graveyard.Cards) { grave.Add(card.Template.Id); X[35 + offset] += 1 / 15f; }
        }

        /// <summary>Does the card still do something once it lies there?</summary>
        private static bool Lasting(CardAbility ability)
        {
            return ability != null && (ability.PassiveTriggers.Count > 0 || ability.TimerTriggered != null || ability.KilledTrigger != null);
        }

        private static int Grown(List<Card> cards)
        {
            int sum = 0;
            foreach (Card card in cards) if (card.Template.Type == ECardType.Unit) sum += card.Power - card.Template.Power;
            return sum;
        }

        private static void Leader(BoardManager board, EPlayerId player, List<int> cards)
        {
            foreach (Card card in board.GetLocation(player, ELocation.Leader).Cards) if (card.Data.CanBePlayed) cards.Add(card.Template.Id);
        }

        private void Faction(int at, EFactionId faction)
        {
            for (int i = 0; i < 6; i++) if (((int)faction >> i & 1) != 0) X[at + i] = 1;
        }

        private static float Tanh(float x) { return (float)Math.Tanh(x); }
    }

    /// <summary>Rates positions: a small network trained on matches the AI played against itself.</summary>
    internal sealed class SmartAIJudge
    {
        private const int Size = 8;
        private static readonly int[] TableOf = { 0, 0, 1, 1, 2, 2, 0 };
        /// <summary>What cards are worth together: these lists (see Position) multiplied with each other. Newer networks only.</summary>
        private static readonly int[,] Pairs = { { 0, 2 }, { 0, 1 }, { 0, 4 }, { 0, 3 }, { 1, 2 }, { 2, 3 }, { 0, 0 }, { 2, 2 } };
        private readonly Dictionary<int, int> _row = new Dictionary<int, int>();
        private readonly float[][] _tables = new float[3][];
        private readonly Dictionary<int, float> _usual = new Dictionary<int, float>();
        private readonly float[][] _weights = new float[3][], _bias = new float[3][];
        private readonly int[] _widths = { Position.Numbers + Position.Lists * Size, 0, 0, 1 };
        private readonly Position _position = new Position();

        internal SmartAIJudge(Stream stream)
        {
            BinaryReader reader = new BinaryReader(stream);
            int cards = reader.ReadInt32();
            if (cards < 0) { cards = -cards; _widths[0] += Pairs.GetLength(0) * Size; }
            for (int i = 0; i < cards; i++) _row[reader.ReadInt32()] = i;
            for (int t = 0; t < 3; t++) _tables[t] = Floats(reader, cards * Size);
            _widths[1] = reader.ReadInt32(); _widths[2] = reader.ReadInt32();
            int[] known = new int[cards];
            foreach (KeyValuePair<int, int> row in _row) known[row.Value] = row.Key;
            float[] usual = Floats(reader, cards);
            for (int i = 0; i < cards; i++) _usual[known[i]] = usual[i];
            for (int l = 0; l < 3; l++) { _weights[l] = Floats(reader, _widths[l] * _widths[l + 1]); _bias[l] = Floats(reader, _widths[l + 1]); }
        }

        private static float[] Floats(BinaryReader reader, int count)
        {
            float scale = reader.ReadSingle();
            float[] values = new float[count];
            for (int i = 0; i < count; i++) values[i] = reader.ReadInt16() * scale;
            return values;
        }

        /// <summary>Points a card brings when it is played on a good occasion; 0 for cards the training never saw.</summary>
        internal float Usual(int template)
        {
            float points;
            return _usual.TryGetValue(template, out points) ? points : 0f;
        }

        /// <summary>Chance to win for <paramref name="me"/>, 0 to 1.</summary>
        internal float Rate(GameController game, EPlayerId me, EPlayerId mover)
        {
            _position.Read(game, me, mover);
            return Rate(_position);
        }

        /// <summary>The same with a card of the hand swapped for one from the deck: the average over all that can come
        /// (<paramref name="gone"/>: cards swapped before, the game doesn't give those again).</summary>
        internal float Swapped(GameController game, EPlayerId me, int template, List<int> gone)
        {
            _position.Read(game, me, 0);
            _position.Cards[1].Sort();      // so that not even the rounding depends on the real order
            if (template == 0) return Rate(_position);
            List<int> hand = _position.Cards[0], deck = _position.Cards[1], all = new List<int>(deck);
            List<int> next = all.FindAll(x => x != template && !gone.Contains(x));
            if (next.Count == 0) next = all;
            hand.Remove(template); deck.Add(template);
            Dictionary<int, int> copies = new Dictionary<int, int>();
            foreach (int card in next) { int n; copies.TryGetValue(card, out n); copies[card] = n + 1; }
            float sum = 0;
            foreach (KeyValuePair<int, int> card in copies)
            {
                hand.Add(card.Key); deck.Remove(card.Key);
                sum += card.Value * Rate(_position);
                hand.RemoveAt(hand.Count - 1); deck.Add(card.Key);
            }
            return next.Count == 0 ? 0 : sum / next.Count;
        }

        internal float Rate(Position position)
        {
            float[] x = new float[_widths[0]];
            Array.Copy(position.X, x, Position.Numbers);
            for (int l = 0; l < Position.Lists; l++)
            {
                List<int> cards = position.Cards[l];
                float[] table = _tables[TableOf[l]];
                float share = l == 1 ? (cards.Count == 0 ? 0 : 1f / cards.Count) : 1f; // the deck counts as an average draw
                for (int c = 0; c < cards.Count; c++)
                {
                    int row = RowOf(cards[c]) * Size, at = Position.Numbers + l * Size;
                    for (int k = 0; k < Size; k++) x[at + k] += table[row + k] * share;
                }
            }
            for (int at = Position.Numbers + Position.Lists * Size, i = at; i < x.Length; i++)
            {
                int pair = (i - at) / Size, k = (i - at) % Size;
                x[i] = (float)Math.Tanh(x[Position.Numbers + Pairs[pair, 0] * Size + k] * x[Position.Numbers + Pairs[pair, 1] * Size + k] / 4);
            }
            for (int l = 0; l < 3; l++)
            {
                float[] w = _weights[l], y = (float[])_bias[l].Clone();
                int n = x.Length;
                for (int o = 0; o < y.Length; o++)
                {
                    float sum = y[o]; int at = o * n;
                    for (int i = 0; i < n; i++) sum += w[at + i] * x[i];
                    y[o] = l < 2 && sum < 0 ? 0 : sum;
                }
                x = y;
            }
            return 1f / (1f + (float)Math.Exp(-x[0]));
        }

        /// <summary>A card the training never saw (from a mod) is treated like an average card of its kind.</summary>
        private int RowOf(int template)
        {
            int row;
            if (_row.TryGetValue(template, out row)) return row;
            CardTemplate card = GameSharedData.Instance.GetSharedRuntimeTemplate(template).Template;
            float[] sum = new float[3 * Size]; int count = 0;
            foreach (KeyValuePair<int, int> known in new Dictionary<int, int>(_row))
            {
                if (!GameSharedData.Instance.HasRuntimeTemplate(known.Key)) continue;
                CardTemplate other = GameSharedData.Instance.GetSharedRuntimeTemplate(known.Key).Template;
                if (other.Tier != card.Tier || other.Type != card.Type) continue;
                count++;
                for (int t = 0; t < 3; t++) for (int k = 0; k < Size; k++) sum[t * Size + k] += _tables[t][known.Value * Size + k];
            }
            row = _tables[0].Length / Size;
            for (int t = 0; t < 3; t++)
            {
                Array.Resize(ref _tables[t], (row + 1) * Size);
                for (int k = 0; k < Size; k++) _tables[t][row * Size + k] = count == 0 ? 0 : sum[t * Size + k] / count;
            }
            _row[template] = row;
            return row;
        }
    }
}
