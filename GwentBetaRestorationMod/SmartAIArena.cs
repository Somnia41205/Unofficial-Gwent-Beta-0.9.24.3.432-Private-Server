using System;
using System.Collections.Generic;
using GwentGameplay;
using GwentGameplay.Settings;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>
    /// Drafted decks for the Arena, the best first (SmartAIArenaList.cs, written by tools/ai-lab/arena.py). An AI
    /// plays one of them, and guesses with them what its opponent may be holding.
    /// </summary>
    internal static partial class SmartAIArena
    {
        /// <summary>Leader first, then the cards.</summary>
        internal static List<int[]> Drafts { get { return _drafts ?? (_drafts = Read()); } }
        private static List<int[]> _drafts;     // not at once: the list in the other file may not be there yet

        private static List<int[]> Read()
        {
            string[] ids = Cards.Split(' ');
            List<int[]> drafts = new List<int[]>();
            foreach (string line in Lines)
            {
                int[] deck = new int[line.Length / 2];
                for (int i = 0; i < deck.Length; i++) deck[i] = int.Parse(ids[(line[2 * i] - '0') * 64 + line[2 * i + 1] - '0']);
                drafts.Add(deck);
            }
            return drafts;
        }

        /// <summary>For a player of rank 0 to 21: the better the player, the better the draft.</summary>
        internal static BattleDeck For(int rank, Random random)
        {
            double best = Math.Max(0, 0.8 - rank / 21.0), worst = Math.Min(1, 1.2 - rank / 21.0);
            int[] draft = Drafts[(int)((best + random.NextDouble() * (worst - best)) * Drafts.Count)];
            List<CardDefinition> cards = new List<CardDefinition>();
            for (int i = 1; i < draft.Length; i++) cards.Add(new CardDefinition(draft[i], random.Next(4) == 0));   // premium as often as on offer
            return new BattleDeck((EFactionId)0, new CardDefinition(draft[0], false), cards, "Arena");
        }

        /// <summary>Only in the Arena a deck has cards of several factions.</summary>
        internal static bool Is(GameController game, EPlayerId player)
        {
            BattleSettings settings = game.GameInstance.Settings;
            BattleDeck deck = (player == EPlayerId.P1 ? settings.P1 : settings.P2).Deck;
            EFactionId faction = 0;
            foreach (CardDefinition card in deck.Cards)
            {
                EFactionId its = GameSharedData.Instance.GetSharedRuntimeTemplate(card.TemplateId).Template.FactionId;
                if (its == EFactionId.Neutral || its == faction) continue;
                if (faction != 0) return true;
                faction = its;
            }
            return false;
        }

        /// <summary>What an opponent in the Arena may still have, after the cards seen.</summary>
        internal static List<int> Guess(List<int> seen, int count, Random random)
        {
            List<int> rest = new List<int>();
            while (rest.Count < count)
            {
                int[] draft = Drafts[random.Next(Drafts.Count)];
                for (int i = 1; i < draft.Length; i++) rest.Add(draft[i]);
                foreach (int card in seen) rest.Remove(card);
            }
            for (int i = rest.Count - 1; i > 0; i--) { int j = random.Next(i + 1), card = rest[i]; rest[i] = rest[j]; rest[j] = card; }
            return rest;
        }
    }
}
