using System;
using System.Collections.Generic;
using GwentGameplay;
using DataAccessProvider;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>
    /// The people an AI poses as in casual, ranked and the Arena. Every rank has its own fixed crowd,
    /// so the same names come back now and then, always with the same looks, deck and strength.
    /// </summary>
    internal sealed class FakePlayer
    {
        private const int Crowd = 45;           // different players per rank
        private const int TopRank = 21;
        private const ulong NoBorder = 39999, NoTitle = 29999;

        internal PlayerInfo Info;
        internal BattleDeck Deck;
        internal SmartAILevel Level;
        internal float Chatty;                  // 0: never taunts, 1: likes to
        internal bool Friendly;
        internal int Rank;                      // 0 to 21, also for players met outside ranked

        /// <summary>Somebody to play against. <paramref name="rank"/> is the player's own, 0 to 21; <paramref name="wins"/>
        /// those of the Arena run.</summary>
        internal static FakePlayer Meet(EGameType mode, int rank, int wins, Random random)
        {
            int his;
            if (mode == EGameType.ranked)
            {
                // like the matchmaking: close by, at times two ranks away
                double off = random.NextDouble();
                his = rank + (off < 0.5 ? 0 : off < 0.7 ? -1 : off < 0.9 ? 1 : off < 0.95 ? -2 : 2);
            }
            else if (mode == EGameType.arena)
            {
                // people with about as many wins; nobody there is a beginner
                his = 13 + wins + random.Next(-1, 2);
            }
            else
            {
                // anybody; most people are somewhere in the middle
                his = (int)((random.NextDouble() + random.NextDouble()) / 2 * (TopRank + 1));
            }
            his = Math.Max(0, Math.Min(TopRank, his));
            FakePlayer met = Create(his, random.Next(Crowd));
            if (mode != EGameType.ranked) met.Info.Rank = random.Next(3) == 0 ? -1 : met.Info.Rank;
            return met;
        }

        internal static FakePlayer Create(int rank, int number)
        {
            Random random = new Random(7919 * (rank + 1) + 104729 * number);
            for (int i = 0; i < 5; i++) random.Next();
            FakePlayer player = new FakePlayer { Rank = rank };
            // a good player may still be new to the season, and an old hand may never climb
            int seniority = Math.Max(0, Math.Min(TopRank, rank + random.Next(-6, 5)));
            player.Info = new PlayerInfo
            {
                Name = MakeName(random),
                Title = "player_title",
                Level = 10 + (int)(seniority * 1.6 + Math.Pow(random.NextDouble(), 2) * (12 + seniority * 2)),
                Rank = rank,
                MMR = 0,
                Vanity = MakeLooks(random, rank, seniority)
            };
            player.Deck = SmartAIDecks.For(rank, random);
            MakePremium(player.Deck, player.Info.Level, random);
            player.Level = SmartAILevel.ForRank(rank, random);
            player.Chatty = random.Next(3) == 0 ? 0 : (float)random.NextDouble();
            // in the original game these three speak with Geralt's voice
            ulong avatar = player.Info.Vanity.AvatarId;
            if (avatar >= 40160 && avatar <= 40162) player.Chatty = 0;
            player.Friendly = random.Next(3) > 0;
            return player;
        }

        // ---- premium cards ---------------------------------------------------------------

        /// <summary>The longer somebody has played, the more cards are premium, first of all the leader and gold
        /// ones. Some don't care for them, some have nothing else.</summary>
        private static void MakePremium(BattleDeck deck, int level, Random random)
        {
            double wealth = Math.Min(1, level / 80.0), taste = random.NextDouble();
            double share = taste < 0.25 ? 0.02 : taste > 1 - 0.25 * wealth * Math.Sqrt(wealth) ? 1 : wealth * (0.1 + 0.6 * random.NextDouble());
            deck.Leader.IsPremium = random.NextDouble() < share * 1.8;
            for (int i = 0; i < deck.Cards.Count; i++)
            {
                CardDefinition card = deck.Cards[i];
                ECardTier tier = GameSharedData.Instance.GetSharedRuntimeTemplate(card.TemplateId).Template.Tier;
                card.IsPremium = random.NextDouble() < share * (tier == ECardTier.Gold ? 1.6 : tier == ECardTier.Silver ? 1.1 : 0.8);
                if (share >= 1) card.IsPremium = true;
                deck.Cards[i] = card;       // a value type
            }
        }

        // ---- looks ---------------------------------------------------------------------

        private static PlayerVanityData MakeLooks(Random random, int rank, int seniority)
        {
            ulong[] common = { 40000, 40001, 40002, 40003, 40004, 40005, 40006, 40007, 40008 };
            ulong[] bought = { 40110, 40111, 40112, 40120, 40121, 40122, 40130, 40131, 40132, 40140, 40141, 40142,
                40150, 40151, 40152, 40160, 40161, 40162, 40170, 45000, 45010, 45020, 46000, 46001, 46002, 46003, 46004, 48000 };
            PlayerVanityData looks = new PlayerVanityData { BorderId = NoBorder, TitleId = NoTitle };
            looks.AvatarId = random.NextDouble() < 0.35 + seniority * 0.02 ? bought[random.Next(bought.Length)] : common[random.Next(common.Length)];
            if (random.NextDouble() < 0.12 + (6 - Math.Min(6, seniority)) * 0.08) return looks;    // never bothered

            int best = Reward(random, Math.Max(rank, seniority));
            if (best >= 0) looks.TitleId = (ulong)(20000 + best);
            // most wear the set, some mix
            int other = random.NextDouble() < 0.65 ? best : Reward(random, Math.Max(rank, seniority));
            if (other >= 0 && random.Next(10) > 0) looks.BorderId = (ulong)(30000 + other);
            return looks;
        }

        /// <summary>A border and title that somebody of this rank can have earned (both use the same number); -1 for none.</summary>
        private static int Reward(Random random, int rank)
        {
            if (random.Next(14) == 0) { int[] events = { 5000, 5010, 5020, 5030, 8000 }; return events[random.Next(events.Length)]; }
            if (rank >= 10 && random.NextDouble() < 0.7)
            {
                // the season sets, for reaching rank 10, 15 and 20 and for finishing at the top
                int step = rank >= 21 ? 2 + random.Next(4) : rank >= 20 ? 1 + random.Next(2) : rank >= 15 ? random.Next(2) : 0;
                return 100 + 10 * random.Next(12) + step;
            }
            int tier = rank / 3 - 1;        // Novice at 3, Apprentice at 6, ...
            return tier > 0 && random.Next(4) == 0 ? tier - 1 : tier;
        }

        // ---- names ---------------------------------------------------------------------

        private static readonly string[] Whole = {
            "Marrow", "oatmilk", "Tilda_K", "Vesper", "nightjar", "Pietrus", "kasztan", "Brzoza", "Wolfram", "quietstorm", "LeChiffre",
            "Dandelionwine", "MrPickles", "potatoknight", "Halvard", "Sunnmore", "Kalle_", "Bjornar", "sirocco", "Zefir", "Mokosz", "Lubomir",
            "Radek_PL", "Ognisty", "Kropka", "szarlotka", "tusk_and_tail", "GreyHeron", "Ostrich", "Papierowy", "wintermute_", "Kvothe21",
            "gibbet", "Barrowdown", "Hexagon", "notageralt", "RoachOnRoof", "roachintheroof", "LambertIsAPrick", "Toussaint1275", "drownerbait",
            "BearSchoolDropout", "CatSchool", "GwintGodziny", "justonemoreround", "FancyAGame", "Ofieri", "WhiteOrchardInn", "Velen_Peasant",
            "HeartsofStone", "BloodnWine", "Skelliger", "RedanianSpy", "sadgoblin", "TheRealShupe", "shupeknightly", "Triplet", "drypass",
            "lastcard", "topdecker", "CardAdvantage", "tempoloss", "Mulligan2", "BronzeOnly", "coinabuse", "carryover", "RowStack",
            "Emberline", "Fenwick", "Ravenna", "Solveig", "Ilmarinen", "Tuonela", "Marzanna", "Perun_", "Svarog", "Lynx", "karpatka", "Bigos",
            "zurek", "Pierogi4life", "Jezyk", "Borsuk", "Rosomak", "Wilczek", "Sowa", "Kruk", "Lis", "gandalfthegreybeard", "Corvus", "Aldebaran",
            "Betelgeuse7", "Rigel", "Quasar", "nullpointer", "segfault", "sudo_win", "404deck", "AltF4", "lagspike", "HighPing", "afk_brb",
            "Dziadek", "Babcia", "Tio_Paco", "ElGato", "Zorro", "Cangrejo", "LaMorsa", "Pinguino", "OGabriel", "Capivara", "Tucano", "Jacare",
            "Frostbyte", "Schnitzel", "Kartoffel", "Brezel", "Moin", "Nordlicht", "Hopfen", "Dachs", "Eichhorn", "Grauwolf", "Zauberlehrling",
            "Baguette", "Fromage", "Pamplemousse", "Loutre", "Renard", "Corbeau", "Chouette", "Tisane", "Camembert", "Matryoshka", "Borscht",
            "Medved", "Snegir", "Sobaka", "Kotik", "Babushka", "Leshy", "Domovoy", "Vodyanoy", "Morozko", "Taiga", "Baikal", "Kefir", "Pelmeni",
            "Udon", "Tanuki", "Kitsune", "Onigiri", "Yuzu", "Matcha", "Sakana", "Hoshi", "Kumo", "Neko", "Ramune" };
        private static readonly string[] First = {
            "Dark", "Silent", "Old", "Lazy", "Grumpy", "Lucky", "Salty", "Sleepy", "Red", "Grey", "Iron", "Frozen", "Mad", "Tiny", "Angry", "Royal",
            "Lost", "Wild", "Golden", "Hungry", "Drunk", "Sneaky", "Crimson", "Rusty", "Slow", "Broken", "Holy", "Lone", "Bitter", "Humble" };
        private static readonly string[] Second = {
            "Wolf", "Witcher", "Badger", "Dwarf", "Raven", "Knight", "Potato", "Nekker", "Goat", "Fox", "Bard", "Griffin", "Bear", "Turtle", "Monk",
            "Viper", "Goose", "Pirate", "Troll", "Druid", "Otter", "Ghoul", "Hunter", "Smith", "King", "Peasant", "Baron", "Moose", "Crow", "Cat" };
        private static readonly string[] Person = {
            "adam", "marcin", "tomek", "kuba", "piotr", "ania", "kasia", "ola", "max", "lukas", "jonas", "felix", "anna", "lena", "tim", "chris", "alex",
            "sam", "jake", "matt", "dan", "ben", "emma", "nico", "leo", "hugo", "pierre", "luc", "marco", "luca", "gio", "pedro", "joao", "bruno", "diego",
            "carlos", "ivan", "sergey", "dima", "misha", "katya", "oleg", "andrei", "vlad", "milan", "petr", "honza", "laszlo", "erik", "lars", "sven",
            "mikko", "jari", "kim", "jun", "ken", "wei", "ming", "minh", "omar", "ali", "deniz", "emre" };

        private static string MakeName(Random random)
        {
            string number = random.Next(3) == 0 ? (random.Next(1975, 2003)).ToString() : random.Next(2) == 0 ? random.Next(1, 100).ToString() : random.Next(100, 1000).ToString();
            if (number == "88") number = "87";      // also a neo-Nazi code
            double kind = random.NextDouble();
            if (kind < 0.42)
            {
                string whole = Whole[random.Next(Whole.Length)];
                return random.Next(4) == 0 ? whole.TrimEnd('_') + number : whole;
            }
            if (kind < 0.72)
            {
                string link = random.Next(4) == 0 ? "_" : random.Next(9) == 0 ? "." : "";
                string name = First[random.Next(First.Length)] + link + Second[random.Next(Second.Length)];
                if (random.Next(5) == 0) name = name.ToLowerInvariant();
                return random.Next(5) < 2 ? name + number : name;
            }
            string person = Person[random.Next(Person.Length)];
            if (random.Next(2) == 0) person = char.ToUpperInvariant(person[0]) + person.Substring(1);
            if (random.Next(4) == 0) return person + "_" + Second[random.Next(Second.Length)].ToLowerInvariant();
            if (random.Next(6) == 0) return "xX" + person + "Xx";
            return person + (random.Next(3) == 0 ? "_" : "") + number;
        }
    }
}
