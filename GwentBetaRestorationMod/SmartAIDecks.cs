using System;
using System.Collections.Generic;
using GwentGameplay;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>Decks people play. The AI uses them to guess what an opponent may be holding.</summary>
    internal static partial class SmartAIDecks
    {
        /// <summary>Leader first, then the cards.</summary>
        internal static readonly List<int[]> Known = Read();

        private static List<int[]> Read()
        {
            List<int[]> decks = new List<int[]>();
            foreach (string line in Lines)
            {
                List<int> cards = new List<int>();
                foreach (string entry in line.Substring(line.LastIndexOf('|') + 1).Split(' '))
                {
                    string[] card = entry.Split('x');
                    for (int i = card.Length == 1 ? 1 : int.Parse(card[1]); i > 0; i--) cards.Add(int.Parse(card[0]));
                }
                decks.Add(cards.ToArray());
            }
            return decks;
        }

        internal static string Name(int deck) { return Lines[deck].Substring(0, Lines[deck].IndexOf('|')); }

        internal static BattleDeck Get(int deck)
        {
            int[] known = Known[deck];
            List<CardDefinition> cards = new List<CardDefinition>();
            for (int i = 1; i < known.Length; i++) cards.Add(new CardDefinition(known[i], false));
            return new BattleDeck((EFactionId)0, new CardDefinition(known[0], false), cards, Name(deck));
        }

        /// <summary>
        /// A deck for a player met online, rank 0 to 21. The best mostly play what won tournaments, beginners the
        /// game's own simple decks, and everybody in between something of about their level.
        /// </summary>
        internal static BattleDeck For(int rank, Random random)
        {
            double[] chance = new double[Lines.Length];
            double sum = 0;
            for (int i = 0; i < Lines.Length; i++)
            {
                double off = (1 - Tier(i) / 5.0 - rank / 21.0) / 0.4;
                sum += chance[i] = Math.Exp(-off * off);
            }
            double pick = random.NextDouble() * sum;
            int deck = 0;
            while (deck < Lines.Length - 1 && (pick -= chance[deck]) > 0) deck++;
            return Get(deck);
        }

        private static int Tier(int deck) { return Lines[deck][Lines[deck].IndexOf('|') + 1] - '0'; }

        internal static List<int> Guess(GameController game, EFactionId faction, int leader, List<int> seen, int count, Random random)
        {
            int[] deck = null; double best = -1;
            foreach (int[] known in Known)
            {
                if (!Fits(known[0], faction)) continue;
                List<int> cards = new List<int>(known);
                double score = known[0] == leader ? 2 : 0;
                foreach (int card in seen) if (cards.Remove(card)) score++;
                score += random.NextDouble() * 3;
                if (score > best) { best = score; deck = known; }
            }
            List<int> rest = new List<int>();
            if (deck != null) { for (int i = 1; i < deck.Length; i++) rest.Add(deck[i]); foreach (int card in seen) rest.Remove(card); }
            for (int i = rest.Count - 1; i > 0; i--) { int j = random.Next(i + 1), card = rest[i]; rest[i] = rest[j]; rest[j] = card; }
            List<int> bronzes = null;
            while (rest.Count < count)
            {
                if (bronzes == null) bronzes = Bronzes(game, faction);
                if (bronzes.Count == 0) break;
                rest.Add(bronzes[random.Next(bronzes.Count)]);
            }
            return rest;
        }

        private static bool Fits(int leader, EFactionId faction)
        {
            return GameSharedData.Instance.HasRuntimeTemplate(leader) && GameSharedData.Instance.GetSharedRuntimeTemplate(leader).Template.FactionId == faction;
        }

        private static List<int> Bronzes(GameController game, EFactionId faction)
        {
            List<int> found = new List<int>();
            foreach (RuntimeCardTemplate card in game.CardManager.CardTemplates.Values)
                if (card.Template.Tier == ECardTier.Bronze && card.Template.FactionId == faction && card.Template.Availability != EAvailability.NonOwnable) found.Add(card.Template.Id);
            return found;
        }
    }
}
