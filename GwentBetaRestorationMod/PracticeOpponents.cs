using System;
using System.Collections.Generic;
using System.IO;
using System.Reflection;
using CrimsonUI;
using GameplayVisuals.Battle;
using GwentBetaRestorationMod.Network;
using GwentGameplay;
using GwentGameplay.AI;
using GwentGameplay.Settings;
using GwentUnity;
using GwentVisuals;
using HarmonyLib;
using Localization;
using MelonLoader;
using Newtonsoft.Json;
using RedTools;
using UnityEngine;

namespace GwentBetaRestorationMod.PracticeAI
{
    /// <summary>
    /// Custom Practice AI opponents (Phase 6A). Reads Mods/GwentBetaAIOpponents/opponents.json
    /// (written by the WebUI's "ai" build scope) and adds a native opponent cycler to the
    /// Practice Match Setup screen: Random (base game) -> each vanilla Practice opponent ->
    /// each enabled custom opponent.
    ///
    /// A custom selection builds a FRESH BattleDefinition per match with runtime
    /// PlayerDefinition/DeckDefinition objects, exactly the shape of a vanilla Practice asset,
    /// so the game's own BattleDefinition.Initialize() fills P2 identity/deck and
    /// BattleSetupFactory.CreateVsAI() resolves the personality from TopPlayer.Info.
    /// Vanilla Practice/Challenge donor assets are never mutated.
    /// </summary>
    internal static class PracticeOpponents
    {
        private const ulong DefaultAvatarId = 40000;

        private static readonly List<OpponentEntry> Opponents = new List<OpponentEntry>();
        private static readonly HashSet<string> HiddenPractice = new HashSet<string>();
        private static string ManifestPath;
        private static DateTime ManifestStamp = DateTime.MinValue;
        private static bool LoadedOnce;
        private static string ConfigPath;
        private static string SelectedId = "random";
        private static int Difficulty;

        internal static void EnsureLoaded()
        {
            string game = MelonUtils.GameDirectory;
            if (ConfigPath == null)
            {
                ConfigPath = Path.Combine(Path.Combine(game, "UserData"), "GwentBetaAIOpponents.json");
                try
                {
                    if (File.Exists(ConfigPath))
                    {
                        SelectorConfig cfg = JsonConvert.DeserializeObject<SelectorConfig>(File.ReadAllText(ConfigPath));
                        if (cfg != null && !String.IsNullOrEmpty(cfg.selected)) SelectedId = cfg.selected;
                        if (cfg != null) Difficulty = Math.Max(0, Math.Min(PracticeBots.Difficulties.Length - 1, cfg.difficulty));
                    }
                }
                catch (Exception e) { MelonLogger.Warning("[PracticeAI] selection config: " + e.Message); }
            }
            if (ManifestPath == null)
            {
                // re-probe every call so a manifest installed mid-session is picked up
                string[] roots = {
                    Path.Combine(Path.Combine(game, "Mods"), "GwentBetaAIOpponents"),
                    Path.Combine(Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location), "GwentBetaAIOpponents")
                };
                foreach (string candidate in roots)
                {
                    string path = Path.Combine(candidate, "opponents.json");
                    if (File.Exists(path)) { ManifestPath = path; break; }
                }
            }
            if (ManifestPath == null)
            {
                if (!LoadedOnce)
                    MelonLogger.Msg("[PracticeAI] no opponents.json manifest — only base-game Practice available.");
                LoadedOnce = true;
                return;
            }
            // safe reload point: re-read whenever the file changed (new project build)
            DateTime stamp;
            try { stamp = File.GetLastWriteTimeUtc(ManifestPath); }
            catch { stamp = DateTime.MinValue; }
            if (LoadedOnce && stamp == ManifestStamp) return;
            LoadedOnce = true;
            ManifestStamp = stamp;
            Opponents.Clear();
            HiddenPractice.Clear();
            try
            {
                Manifest manifest = JsonConvert.DeserializeObject<Manifest>(File.ReadAllText(ManifestPath));
                if (manifest == null || manifest.opponents == null)
                {
                    MelonLogger.Warning("[PracticeAI] manifest is empty/malformed — ignoring.");
                    return;
                }
                if (manifest.hidden_practice != null)
                    foreach (string id in manifest.hidden_practice)
                        if (!String.IsNullOrEmpty(id)) HiddenPractice.Add(id);
                foreach (OpponentEntry opp in manifest.opponents)
                {
                    string reason = Validate(opp);
                    if (reason != null)
                    {
                        MelonLogger.Warning("[PracticeAI] rejected opponent '" +
                            (opp == null ? "?" : opp.id ?? opp.name ?? "?") + "': " + reason);
                        continue;
                    }
                    Opponents.Add(opp);
                }
                MelonLogger.Msg("[PracticeAI] loaded " + Opponents.Count + " opponent(s), " +
                    HiddenPractice.Count + " hidden base opponent(s) from " + ManifestPath);
            }
            catch (Exception e) { MelonLogger.Warning("[PracticeAI] manifest: " + e.Message); }
        }

        private static string Validate(OpponentEntry opp)
        {
            if (opp == null) return "null entry";
            if (String.IsNullOrEmpty(opp.id)) return "missing id";
            if (String.IsNullOrEmpty(opp.name)) return "missing name";
            if (opp.deck == null) return "missing deck";
            if (opp.deck.leader == null || opp.deck.leader.template_id == 0) return "deck has no leader";
            if (opp.deck.cards == null || opp.deck.cards.Count == 0) return "deck has no cards";
            foreach (CardEntry card in opp.deck.cards)
                if (card == null || card.template_id == 0 || card.count <= 0)
                    return "deck contains an invalid card entry";
            return null;
        }

        internal static OpponentEntry FindOpponent(string id)
        {
            foreach (OpponentEntry opp in PracticeBots.All)
                if (opp.id == id) return opp;
            foreach (OpponentEntry opp in Opponents)
                if (opp.id == id) return opp;
            return null;
        }

        internal static string NameForLocalizationKey(string key)
        {
            OpponentEntry opp = FindOpponent(key.Substring("gbai_name_".Length));
            return opp == null ? null : opp.name;
        }

        // ---- selection ---------------------------------------------------------------
        internal sealed class Choice
        {
            public string Id;          // "random" | "practice:<index>" | "custom:<opponent id>"
            public string Label;
            public string Name { get { return Opponent != null ? Opponent.name : Id == "random" ? "Random" : Label; } }
            public BattleDefinition VanillaBattle;
            public OpponentEntry Opponent;
            public bool IsNew { get { return Opponent != null && PracticeBots.All.Contains(Opponent); } }
        }

        /// <summary>Random + every vanilla Practice battle + our new ones + every enabled custom opponent.</summary>
        internal static List<Choice> BuildChoices()
        {
            EnsureLoaded();
            List<Choice> choices = new List<Choice>();
            choices.Add(new Choice { Id = "random", Label = "Random" });
            try
            {
                BattleDefinition[] battles = ASingleton<BattleDefinitionHolder>.Instance.PracticeBattles;
                if (battles != null)
                    for (int i = 0; i < battles.Length; i++)
                    {
                        BattleDefinition battle = battles[i];
                        if (battle == null || battle.TopPlayer == null) continue;
                        if (HiddenPractice.Contains("practice:" + battle.name)) continue;
                        string label = battle.TopPlayer.Info == null ? battle.name
                            : LocalizationManager.Instance.GetTranslationText(battle.TopPlayer.Info.Name);
                        choices.Add(new Choice { Id = "practice:" + i, Label = label, VanillaBattle = battle });
                    }
            }
            catch (Exception e) { MelonLogger.Warning("[PracticeAI] practice battles: " + e.Message); }
            foreach (OpponentEntry opp in PracticeBots.All)
                choices.Add(new Choice { Id = "custom:" + opp.id, Label = opp.name + " (" + opp.deck.name + ")", Opponent = opp });
            foreach (OpponentEntry opp in Opponents)
                if (opp.enabled)
                    choices.Add(new Choice { Id = "custom:" + opp.id, Label = opp.name, Opponent = opp });
            return choices;
        }

        /// <summary>The choices as they are shown, in the same order.</summary>
        internal static List<DropList.Group> Groups()
        {
            string[] titles = { "Original", "New", "Your own" };
            List<string>[] items = { new List<string>(), new List<string>(), new List<string>() };
            foreach (Choice choice in BuildChoices()) items[choice.Opponent == null ? 0 : choice.IsNew ? 1 : 2].Add(choice.Label);
            List<DropList.Group> groups = new List<DropList.Group>();
            for (int i = 0; i < items.Length; i++)
                if (items[i].Count > 0) groups.Add(new DropList.Group { Title = titles[i], Items = items[i] });
            return groups;
        }

        internal static List<string> DifficultiesFor(Choice choice)
        {
            List<string> all = new List<string>(PracticeBots.Difficulties);
            if (choice.IsNew) all.RemoveAt(0);
            return all;
        }

        internal static int SelectedIndex(List<Choice> choices)
        {
            for (int i = 0; i < choices.Count; i++)
                if (choices[i].Id == SelectedId) return i;
            return 0;   // stale selection (removed opponent) -> Random
        }

        internal static void Select(Choice choice)
        {
            SelectedId = choice.Id;
            Save();
        }

        internal static void SelectDifficulty(int difficulty)
        {
            Difficulty = difficulty;
            Save();
        }

        /// <summary>0: the game's own AI. The new opponents were made for the new AI and never use it.</summary>
        internal static int DifficultyFor(Choice choice)
        {
            return choice.IsNew && Difficulty == 0 ? 2 : Difficulty;
        }

        private static void Save()
        {
            try
            {
                Directory.CreateDirectory(Path.GetDirectoryName(ConfigPath));
                File.WriteAllText(ConfigPath, JsonConvert.SerializeObject(new SelectorConfig { selected = SelectedId, difficulty = Difficulty }));
            }
            catch (Exception e) { MelonLogger.Warning("[PracticeAI] save selection: " + e.Message); }
        }

        internal static Choice CurrentChoice()
        {
            List<Choice> choices = BuildChoices();
            return choices[SelectedIndex(choices)];
        }

        internal static bool AnyHiddenPractice()
        {
            EnsureLoaded();
            return HiddenPractice.Count > 0;
        }

        /// <summary>Random pick that honors hidden base opponents: a random visible vanilla
        /// Practice battle, or (when every vanilla one is hidden) a random enabled custom
        /// opponent. Null = let the untouched base-game path handle it.</summary>
        internal static BattleDefinition PickRandomVisibleBattle()
        {
            List<Choice> vanilla = new List<Choice>();
            List<Choice> custom = new List<Choice>();
            foreach (Choice choice in BuildChoices())
            {
                if (choice.VanillaBattle != null) vanilla.Add(choice);
                else if (choice.Opponent != null) custom.Add(choice);
            }
            if (vanilla.Count > 0)
                return vanilla[UnityEngine.Random.Range(0, vanilla.Count)].VanillaBattle;
            if (custom.Count > 0)
                return BuildBattle(custom[UnityEngine.Random.Range(0, custom.Count)].Opponent);
            return null;
        }

        // ---- battle construction -----------------------------------------------------
        /// <summary>Fresh BattleDefinition mirroring a vanilla Practice asset (all vanilla
        /// Practice battles use StartingPlayer=Top, ShowIntro=true, default draw/mulligan).
        /// Returns null (with logs) if a template can't be resolved, so the caller can fall
        /// back to base-game Practice instead of starting a broken match.</summary>
        internal static BattleDefinition BuildBattle(OpponentEntry opp)
        {
            GameSharedData shared = GameSharedData.Instance;
            if (shared == null)
            {
                MelonLogger.Warning("[PracticeAI] game shared data not ready");
                return null;
            }
            if (shared.GetSharedRuntimeTemplate(opp.deck.leader.template_id) == null)
            {
                MelonLogger.Warning("[PracticeAI] '" + opp.name + "': unknown leader template " +
                    opp.deck.leader.template_id + " (is the cards build installed?)");
                return null;
            }
            foreach (CardEntry card in opp.deck.cards)
                if (shared.GetSharedRuntimeTemplate(card.template_id) == null)
                {
                    MelonLogger.Warning("[PracticeAI] '" + opp.name + "': unknown card template " +
                        card.template_id + " (is the cards build installed?)");
                    return null;
                }

            string personality = opp.deck.personality ?? "";
            if (personality.Length != 0)
            {
                bool resolved = false;
                try { resolved = shared.Personalities != null && shared.Personalities.GetPersonalityFromName(personality) != null; }
                catch (Exception e) { MelonLogger.Warning("[PracticeAI] personality lookup: " + e.Message); }
                if (!resolved)
                {
                    MelonLogger.Warning("[PracticeAI] '" + opp.name + "': personality '" + personality +
                        "' not found — using the generic AI.");
                    personality = "";
                }
            }

            DeckDefinition deck = ScriptableObject.CreateInstance<DeckDefinition>();
            deck.name = "gbai_deck_" + opp.id;
            deck.Name = opp.deck.name ?? "";
            deck.FactionID = (EFactionId)opp.deck.faction_id;
            deck.Leader = new CardDefinition(opp.deck.leader.template_id, opp.deck.leader.premium);
            foreach (CardEntry card in opp.deck.cards)
                deck.AddCard(new CardDefinition(card.template_id, card.premium), card.count);

            PlayerDefinition player = ScriptableObject.CreateInstance<PlayerDefinition>();
            player.name = "gbai_player_" + opp.id;
            player.Info = new PlayerInfo
            {
                // a localization key our GetTranslationText postfix resolves to the raw name
                // (BattleDefinition.Initialize translates every non-empty AI name)
                Name = "gbai_name_" + opp.id,
                // UIPlayerHelper.SetupPlayerTitleData prefers a non-empty custom title key
                // over the vanity TitleId ("player_title_ai" does NOT count as default!),
                // so the key must stay EMPTY whenever a title is selected.
                Title = opp.title_id > 0 ? "" : "player_title_ai",
                Personality = new PersonalityNameRef(personality),
                Level = opp.level > 0 ? (int)opp.level : 1,
                // Info.Rank is a 0-based index into RankedInfoHolder's sprite list; the
                // manifest stores the 1-based rank the user sees (0 = no rank badge)
                Rank = (int)opp.rank - 1,
                Vanity = new PlayerVanityData
                {
                    AvatarId = opp.avatar_id > 0 ? (ulong)opp.avatar_id : DefaultAvatarId,
                    BorderId = (ulong)Math.Max(0, opp.border_id),
                    TitleId = (ulong)Math.Max(0, opp.title_id)
                }
            };
            player.Deck = deck;

            BattleDefinition battle = ScriptableObject.CreateInstance<BattleDefinition>();
            battle.name = "gbai_battle_" + opp.id;
            battle.TopPlayer = player;
            battle.BottomPlayer = null;
            battle.Settings.StartingPlayer = EStartingPlayer.Top;
            battle.Settings.ShowIntro = true;
            return battle;
        }

        // ---- manifest model ------------------------------------------------------------
        internal sealed class Manifest
        {
            public int version { get; set; }
            public List<OpponentEntry> opponents { get; set; }
            public List<string> hidden_practice { get; set; }
        }
        internal sealed class OpponentEntry
        {
            public string id { get; set; }
            public string name { get; set; }
            public long avatar_id { get; set; }
            public long border_id { get; set; }
            public long title_id { get; set; }
            public long level { get; set; }
            public long rank { get; set; }
            public bool enabled { get; set; }
            public DeckEntry deck { get; set; }
            public OpponentEntry() { enabled = true; level = 1; }
        }
        internal sealed class DeckEntry
        {
            public string name { get; set; }
            public int faction_id { get; set; }
            public CardEntry leader { get; set; }
            public List<CardEntry> cards { get; set; }
            public string personality { get; set; }
        }
        internal sealed class CardEntry
        {
            public int template_id { get; set; }
            public bool premium { get; set; }
            public int count { get; set; }
        }
        private sealed class SelectorConfig { public string selected { get; set; } public int difficulty { get; set; } }
    }

    /// <summary>Opponent and difficulty on the Practice match setup screen.</summary>
    [HarmonyPatch(typeof(UIMatchSetupPanel), "InitializeAndShow")]
    internal static class Patch_PracticeOpponentSelector
    {
        internal const string PRACTICE_TITLE_KEY = "mainmenu_practice_title";

        private static void Postfix(UIMatchSetupPanel __instance, MatchSetupConfigData config)
        {
            try
            {
                // Gate on the title: only plain Practice uses this one, Challenges pass their own.
                MatchSetupVSAIConfigData vsai = config as MatchSetupVSAIConfigData;
                if (vsai == null || vsai.TitleKey != PRACTICE_TITLE_KEY)
                {
                    DropList.Remove(__instance, "Opponent");
                    DropList.Remove(__instance, "Difficulty");
                    return;
                }
                vsai.BattleDef = null;      // the config is used again after a match and may still hold the last opponent
                PracticeOpponents.EnsureLoaded();
                DropList difficulty = null;
                difficulty = new DropList(__instance, "Difficulty", new Vector2(131f, -168f), 254f,
                    () => "Difficulty: " + PracticeBots.Difficulties[PracticeOpponents.DifficultyFor(PracticeOpponents.CurrentChoice())],
                    () => new List<DropList.Group> { new DropList.Group { Items = PracticeOpponents.DifficultiesFor(PracticeOpponents.CurrentChoice()) } },
                    picked => PracticeOpponents.SelectDifficulty(picked + (PracticeOpponents.CurrentChoice().IsNew ? 1 : 0)));
                new DropList(__instance, "Opponent", new Vector2(-131f, -168f), 254f,
                    () => "Opponent: " + PracticeOpponents.CurrentChoice().Name,
                    PracticeOpponents.Groups,
                    picked => { PracticeOpponents.Select(PracticeOpponents.BuildChoices()[picked]); difficulty.Refresh(); });
            }
            catch (Exception e) { MelonLogger.Warning("[PracticeAI] selector: " + e); }
        }
    }

    /// <summary>Applies the selected opponent when a Practice match starts. The vanilla flow
    /// resolves a null BattleDef to a random Practice battle; we inject the chosen battle the
    /// same way the Challenges flow does (config.BattleDef + the P1 identity/vanity calls the
    /// null path would have made), then restore BattleDef to null afterwards so consecutive
    /// visits never inherit the previous match's definition.</summary>
    [HarmonyPatch(typeof(AppMatchSetupState), "HandleStartMatch")]
    internal static class Patch_PracticeStartMatch
    {
        private static void Prefix(AppMatchSetupState __instance, out MatchSetupVSAIConfigData __state)
        {
            __state = null;
            try
            {
                MatchSetupVSAIConfigData vsai = AccessTools.Field(typeof(AppMatchSetupState), "m_MatchSetupConfig")
                    .GetValue(__instance) as MatchSetupVSAIConfigData;
                SmartAIMatches.SetNext(null, 0f, true);
                // multiplayer/challenges: untouched (same TitleKey gate as the selector)
                if (vsai == null || vsai.TitleKey != Patch_PracticeOpponentSelector.PRACTICE_TITLE_KEY) return;
                vsai.BattleDef = null;    // never trust a leftover from a previous start

                PracticeOpponents.Choice choice = PracticeOpponents.CurrentChoice();
                // the original opponents all have Geralt's portrait as a stand-in, so they would speak with his voice
                SmartAIMatches.SetNext(PracticeBots.Level(PracticeOpponents.DifficultyFor(choice)), choice.IsNew ? 0.5f : 0f, true);
                BattleDefinition battle = null;
                if (choice.VanillaBattle != null)
                {
                    battle = choice.VanillaBattle;
                }
                else if (choice.Opponent != null)
                {
                    battle = PracticeOpponents.BuildBattle(choice.Opponent);
                    if (battle == null)
                        MelonLogger.Warning("[PracticeAI] '" + choice.Label +
                            "' could not be built — starting base-game Practice instead.");
                }
                else if (PracticeOpponents.AnyHiddenPractice())
                {
                    // Random must not pick a hidden base opponent
                    battle = PracticeOpponents.PickRandomVisibleBattle();
                }
                if (battle == null) return;                            // Random or fallback: vanilla path

                MelonLogger.Msg("[PracticeAI] starting Practice vs '" + choice.Label + "'");
                // what the null-BattleDef path would have done for P1:
                BattleDefinitionFactory.Create(battle).SetPlayerInfoGOG(EPlayerId.P1).SetVanityCurrent(EPlayerId.P1);
                vsai.BattleDef = battle;
                __state = vsai;                                        // restore to null in Postfix
            }
            catch (Exception e) { MelonLogger.Warning("[PracticeAI] start match: " + e.Message); }
        }

        private static void Postfix(MatchSetupVSAIConfigData __state)
        {
            if (__state != null) __state.BattleDef = null;
        }
    }

    /// <summary>Resolves the runtime name keys of custom opponents (BattleDefinition.Initialize
    /// localizes every non-empty AI name; unknown keys would render as [MISSING]…).</summary>
    [HarmonyPatch(typeof(LocalizationManager), "GetTranslationText", new Type[] { typeof(string) })]
    internal static class Patch_PracticeAiNames
    {
        private static void Postfix(string key, ref string __result)
        {
            if (key == null || !key.StartsWith("gbai_name_")) return;
            string name = PracticeOpponents.NameForLocalizationKey(key);
            if (name != null) __result = name;
        }
    }
}
