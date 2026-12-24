using System.Collections.Generic;
using GwentBetaRestorationMod.Network;
using GwentGameplay;

namespace GwentBetaRestorationMod.PracticeAI
{
    /// <summary>Additional Practice opponents with decks of their own, and how strong an opponent plays.</summary>
    internal static class PracticeBots
    {
        internal static readonly string[] Difficulties = { "Original AI", "Easy", "Normal", "Hard", "Expert" };
        private static readonly double[] Skill = { 0, 0.1, 0.4, 0.7, 1 };

        internal static SmartAILevel Level(int difficulty)
        {
            return difficulty == 0 ? null : SmartAILevel.Of(Skill[difficulty]);
        }

        // name, avatar, deck, and what the list calls it
        private static readonly string[] Bots = {
            "Imlerith|40003|Eredin Sabbath|Sabbath", "Regis|45010|Unseen Elder Vampire|Vampires", "Letho|40142|Calveit Alchemy|Alchemy", "Yennefer|40006|Voorhis Reveal|Reveal",
            "Vernon Roche|40141|Foltest Stripes|Stripes", "Radovid|40140|Radovid Shupe|Shupe", "Dandelion|40002|Henselt Midrange|Midrange", "Zoltan|40130|Brouver Dwarves|Dwarves",
            "Iorveth|40004|Eithne Elves|Elves", "Francesca|40150|Francesca Elf Swap|Elf Swap", "Bran|40151|Bran Ships|Ships", "Ciri|40120|Crach Nova Olaf|Nova Olaf" };

        internal static readonly List<PracticeOpponents.OpponentEntry> All = Create();

        private static List<PracticeOpponents.OpponentEntry> Create()
        {
            List<PracticeOpponents.OpponentEntry> all = new List<PracticeOpponents.OpponentEntry>();
            foreach (string line in Bots)
            {
                string[] bot = line.Split('|');
                int number = 0;
                while (SmartAIDecks.Name(number) != bot[2]) number++;
                BattleDeck cards = SmartAIDecks.Get(number);
                PracticeOpponents.DeckEntry deck = new PracticeOpponents.DeckEntry
                {
                    name = bot[3],
                    faction_id = (int)cards.FactionId,
                    leader = new PracticeOpponents.CardEntry { template_id = cards.Leader.TemplateId, count = 1 },
                    cards = new List<PracticeOpponents.CardEntry>()
                };
                foreach (CardDefinition card in cards.Cards)
                    deck.cards.Add(new PracticeOpponents.CardEntry { template_id = card.TemplateId, count = 1 });
                all.Add(new PracticeOpponents.OpponentEntry
                {
                    id = "new_" + bot[0].Replace(' ', '_'), name = bot[0], avatar_id = long.Parse(bot[1]), level = 30, deck = deck
                });
            }
            return all;
        }
    }
}
