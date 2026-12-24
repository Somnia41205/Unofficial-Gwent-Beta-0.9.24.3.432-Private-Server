using System;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Reflection;
using System.Text;
using System.Threading;
using CrimsonUI;
using DataAccessProvider;
using GameplayVisuals.Battle;
using GwentGameplay;
using GwentGameplay.Settings;
using GwentUnity;
using GwentVisuals;
using GwentWebServiceClient.Managers;
using HarmonyLib;
using MelonLoader;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using RedInput;
using RedTools;
using UnityEngine;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>
    /// An AI opponent when nobody else is searching, in casual, ranked and the Arena. The match
    /// runs locally like Practice, but its result goes to the server, which pays it like a match
    /// against a person, and the results screen shows the XP and crown pages. The AI poses as a
    /// <see cref="FakePlayer"/> and plays as well as people of that rank would.
    ///
    /// The player chooses on the match setup screen and in the Arena: "offer" (default: ask after
    /// ai_wait_seconds without an opponent), "always" (don't search at all) or "never". It is one
    /// choice for all of them.
    /// </summary>
    internal static class AiMatch
    {
        private static string _setting;                 // until the player has chosen
        private static MelonPreferences_Entry<string> _choice;
        private static float _wait;
        private static InputButtonContainer.PairBinding _arenaButton;

        private static float _searchingSince = -1f;     // < 0: not searching
        private static PopupData _offer;                // the open question, if any
        private static volatile bool _rankedAiCounts = true;    // the server's "ranked_ai" setting
        private static volatile string _opponentDeck;      // for an AI in the Arena, a BattleDeck as JSON
        private static bool _startWhenCancelled;        // answered Yes, the search is ending

        private static BattleInstance _battle;          // the running AI match
        private static ulong _gameId;
        private static string _mode;

        internal static void Apply(HarmonyLib.Harmony harmony, string setting, int waitSeconds)
        {
            _setting = String.IsNullOrEmpty(setting) ? "offer" : setting;
            _choice = MelonPreferences.CreateCategory("GwentBeta").CreateEntry("ai_opponents", "");
            _wait = waitSeconds > 0 ? waitSeconds : 45;
            Patch(harmony, typeof(BaseMatchmakingState), "OnUpdate", null, nameof(WhileMatchmaking));
            Patch(harmony, typeof(BaseMatchmakingState), "OnLeaveState", null, nameof(SearchLeft));
            Patch(harmony, typeof(AppMatchSetupState), "HandleMatchmakingCancelled", null, nameof(SearchCancelled));
            Patch(harmony, typeof(AppMatchSetupState), "HandleStartMatch", nameof(StartPressed), null);
            Patch(harmony, typeof(AppGameOutcomeState), "GatherCombatResults", null, nameof(MatchEnded));
            Patch(harmony, typeof(AppGameOutcomeState), "SetupOutcomeScreenForRegularGame", nameof(ShowRewardPages), null);
            Patch(harmony, typeof(AppArenaMatchmakingState), "OnMatchMakingCanceled", nameof(ArenaSearchCancelled), null);
            Patch(harmony, typeof(AppGameOutcomeState), "SetupOutcomeScreenForArena", null, nameof(FillArenaPage));
            Patch(harmony, typeof(UIMatchSetupPanel), "InitializeAndShow", null, nameof(ShowChoice));
            Patch(harmony, typeof(AppArenaSelectEncounter_BrowseState), "PrepareInputBindings", null, nameof(ShowArenaChoice));
            Patch(harmony, typeof(AppArenaSelectEncounter_BrowseState), "CleanupInputBindings", nameof(RemoveArenaChoice), null);
            MelonLogger.Msg("[AiMatch] AI opponents: " + Setting + ", after " + _wait + " s.");
        }

        private static void Patch(HarmonyLib.Harmony harmony, Type type, string method, string prefix, string postfix)
        {
            harmony.Patch(AccessTools.Method(type, method),
                prefix: prefix == null ? null : new HarmonyMethod(typeof(AiMatch), prefix),
                postfix: postfix == null ? null : new HarmonyMethod(typeof(AiMatch), postfix));
        }

        private static string Setting { get { return String.IsNullOrEmpty(_choice.Value) ? _setting : _choice.Value; } }

        private static readonly string[] Values = { "offer", "always", "never" };

        private static List<string> Texts { get { return new List<string> { "Ask after " + _wait + " seconds", "Always", "Never" }; } }

        private static int Chosen { get { return Math.Max(0, Array.IndexOf(Values, Setting)); } }

        private static string Caption() { return "AI opponent: " + Texts[Chosen]; }

        private static void Choose(int number)
        {
            _choice.Value = Values[number];
            MelonPreferences.Save();
        }

        private static void ShowChoice(UIMatchSetupPanel __instance, MatchSetupConfigData config)
        {
            MatchSetupMultiConfigData online = config as MatchSetupMultiConfigData;
            if (online == null || !HasAi(online.GameType)) { DropList.Remove(__instance, "AiOpponent"); return; }
            try
            {
                new DropList(__instance, "AiOpponent", new Vector2(0f, -168f), 330f, Caption,
                    () => new List<DropList.Group> { new DropList.Group { Items = Texts } }, Choose);
            }
            catch (Exception e) { MelonLogger.Warning("[AiMatch] AI choice: " + e); }
        }

        // The Arena has no match setup screen, and nothing a list could be made of. So the choice is
        // in the bar with "Exit", and every click takes the next one.
        private static void ShowArenaChoice(AppArenaSelectEncounter_BrowseState __instance)
        {
            _arenaButton = __instance.Panel.ButtonsPanel.AddPairBinding(Caption(), EInputKey.X, delegate
            {
                Choose((Chosen + 1) % Values.Length);
                _arenaButton.SetText(Caption(), true);
            }, siblingIndex: 0, useRawText: true);
        }

        private static void RemoveArenaChoice(AppArenaSelectEncounter_BrowseState __instance)
        {
            __instance.Panel.ButtonsPanel.RemovePairBinding(_arenaButton);
        }

        private static bool HasAi(EGameType type)
        {
            return type == EGameType.quick || type == EGameType.ranked || type == EGameType.arena;
        }

        private static EGameType GameTypeOf(AppMatchSetupState setup)
        {
            MatchSetupMultiConfigData config = AccessTools.Field(typeof(AppMatchSetupState), "m_MatchSetupConfig")
                .GetValue(setup) as MatchSetupMultiConfigData;
            return config == null ? EGameType.friend : config.GameType;
        }

        // ---- searching ---------------------------------------------------------------

        private static void WhileMatchmaking(BaseMatchmakingState __instance)
        {
            bool arena = __instance.GameType == EGameType.arena;
            // The Arena starts searching without a button we could catch, so there "always" takes the
            // offer without asking. The same if it is chosen while a search is running.
            bool dontAsk = Setting == "always";
            if (Setting != "offer" && !dontAsk || !HasAi(__instance.GameType)) return;
            if (__instance.CurrentState != BaseMatchmakingState.MatchmakingState.Searching)
            {
                StopWaiting();      // found someone, or cancelled
                return;
            }
            if (_searchingSince < 0f)
            {
                _searchingSince = Time.realtimeSinceStartup;
                _startWhenCancelled = false;
                if (__instance.GameType == EGameType.ranked)
                    Ask("/settings", answer => _rankedAiCounts = JObject.Parse(answer).Value<bool?>("ranked_ai") != false);
                _opponentDeck = null;
                if (arena) Ask("/arena/opponent", answer => _opponentDeck = answer);
            }
            float searched = Time.realtimeSinceStartup - _searchingSince;
            if (dontAsk && (!arena || _opponentDeck != null || searched > 5f))
            {
                _startWhenCancelled = true;
                __instance.CancelMatchmaking();
            }
            if (dontAsk || _offer != null || searched < _wait) return;

            PopupData offer = GwentUIManager.Instance.PopupManager.ShowYesNoPopup(
                "Nobody found yet",
                "Play against an AI opponent instead? " + (arena
                    ? "It counts for your run like any other match."
                    : __instance.GameType != EGameType.ranked ? "You earn the same rewards."
                    : _rankedAiCounts ? "It counts for your rank like any other match."
                                      : "You earn the usual rewards, but it doesn't change your rank."),
                false, false, false);
            _offer = offer;
            offer.OnDialogClosed.AddListener(new Action<PopupData.EResult>(delegate (PopupData.EResult result)
            {
                _offer = null;
                _searchingSince = Time.realtimeSinceStartup;     // No: ask again later
                if (result != PopupData.EResult.Yes) return;
                _startWhenCancelled = true;
                __instance.CancelMatchmaking();
            }), false, 1000);
        }

        internal static void Ask(string path, Action<string> onAnswer)
        {
            ThreadPool.QueueUserWorkItem(delegate (object state)
            {
                try
                {
                    using (WebClient web = new WebClient()) onAnswer(web.DownloadString(DirectConnect.WebAddress + path));
                }
                catch (Exception e)
                {
                    MelonLogger.Warning("[AiMatch] could not get " + path + " from the server: " + e.Message);
                }
            });
        }

        private static void SearchLeft()
        {
            StopWaiting();
        }

        private static void StopWaiting()
        {
            _searchingSince = -1f;
            if (_offer == null) return;
            PopupData offer = _offer;
            _offer = null;
            GwentUIManager.Instance.PopupManager.ClosePopup(offer);
        }

        private static void SearchCancelled(AppMatchSetupState __instance)
        {
            if (!_startWhenCancelled) return;
            _startWhenCancelled = false;
            Start(__instance);
        }

        private static bool StartPressed(AppMatchSetupState __instance)
        {
            if (Setting != "always" || !HasAi(GameTypeOf(__instance))) return true;
            Start(__instance);
            __instance.OnStartMatch.Invoke();
            return false;
        }

        private static bool ArenaSearchCancelled(AppArenaMatchmakingState __instance)
        {
            if (!_startWhenCancelled) return true;
            _startWhenCancelled = false;
            CreateBattle(EGameType.arena, __instance.CurrentArenaData.DeckData.ToBattleDeck());
            // Go on as if the search had found somebody.
            object search = AccessTools.Field(typeof(AppArenaMatchmakingState), "m_MatchmakingState").GetValue(__instance);
            AccessTools.Property(typeof(BaseMatchmakingState), "CurrentState")
                .SetValue(search, BaseMatchmakingState.MatchmakingState.Found, null);
            AccessTools.Method(typeof(BaseMatchmakingState), "FoundMatchEnded").Invoke(search, null);
            return false;
        }

        // ---- the match ---------------------------------------------------------------

        private static void Start(AppMatchSetupState setup)
        {
            CreateBattle(GameTypeOf(setup), null);
            setup.OnDeckPicked.Invoke();
        }

        /// <summary>arenaDeck: the player's; null for the deck selected in the collection.</summary>
        private static void CreateBattle(EGameType mode, BattleDeck arenaDeck)
        {
            BattleDefinition source = ASingleton<BattleDefinitionHolder>.Instance.GetRandomPracticeBattle();
            // A copy: the setters below write into the definition itself, and Practice shares it.
            BattleDefinition battle = UnityEngine.Object.Instantiate(source);
            battle.TopPlayer = null;                                        // it would replace the opponent set here
            battle.Settings.StartingPlayer = EStartingPlayer.CoinToss;      // in Practice the AI always starts
            FakePlayer opponent = FakePlayer.Meet(mode, MyRank(), new System.Random());
            BattleDefinitionFactory players = BattleDefinitionFactory.Create(battle)
                .SetPlayerInfoGOG(EPlayerId.P1).SetVanityCurrent(EPlayerId.P1)
                .SetPlayerInfo(EPlayerId.P2, opponent.Info).SetDeck(EPlayerId.P2, opponent.Deck);
            if (arenaDeck == null)
            {
                players.SetDeckCurrent(EPlayerId.P1);
            }
            else
            {
                battle.InitializeBattleProperties(BattleDefinition.EBattleType.Arena);
                players.SetDeck(EPlayerId.P1, arenaDeck);
                if (_opponentDeck != null) players.SetDeck(EPlayerId.P2, JsonConvert.DeserializeObject<BattleDeck>(_opponentDeck));
            }

            SmartAIMatches.SetNext(opponent.Level, opponent.Chatty, opponent.Friendly);
            _battle = BattleSetupFactory.Create(EGameplaySetupMode.SinglePlayer, battle);
            _mode = mode.ToString();
            _gameId = (ulong)(DateTime.UtcNow - new DateTime(1970, 1, 1)).TotalSeconds;
            ASingleton<GwentApp>.Instance.SetBattle(_battle);
            MelonLogger.Msg("[AiMatch] starting " + _mode + " match " + _gameId + " against " + opponent.Info.Name + ", rank " + opponent.Rank + ".");
        }

        private static int MyRank()
        {
            ProfileManager profile = Singleton<ProfileManager>.Instance;
            return profile.IsUserInCurrentSeason && profile.CurrentSeasonUserRank != null ? profile.CurrentSeasonUserRank.RankNumber : 0;
        }

        private static bool IsOurs(AppGameOutcomeState outcome)
        {
            return _battle != null && ReferenceEquals(outcome.BattleInstance, _battle);
        }

        private static void MatchEnded(AppGameOutcomeState __instance)
        {
            if (!IsOurs(__instance)) return;
            __instance.GameLogId = _gameId;
            Player me = __instance.GameController.PlayerManager.LocalPlayer;
            Report(__instance.CombatResult.HumanPlayerResult == CombatResultType.Victory, me.Crowns,
                CardsPlayed(__instance.GameController, me.Id), FinishedRounds(__instance.GameController),
                HandCards(__instance.GameController)[(int)me.Id], __instance.GameInstance.Settings.P2.Info.Name);
        }

        /// <summary>The template ids of the cards a player has played, as JSON. The server needs them
        /// for quests. Also used for matches between people.</summary>
        internal static string CardsPlayed(GameController game, EPlayerId player)
        {
            List<int> cards = new List<int>();
            foreach (AHistoryEntry entry in game.BattleHistory.Entries)
            {
                CardPlayedHistoryEntry played = entry as CardPlayedHistoryEntry;
                if (played != null && played.PlayerID == player) cards.Add(played.OriginalCard.Definition.TemplateId);
            }
            return JsonConvert.SerializeObject(cards);
        }

        /// <summary>How many cards each player (P1 = 1, P2 = 2) played from the hand or as leader, counted by
        /// the code the original server used for the XP.</summary>
        internal static int[] HandCards(GameController game)
        {
            return (int[])AccessTools.Method(typeof(GameLogManagerHelper), "CountPlayedCards")
                .Invoke(null, new object[] { game.Logger, game.BattleHistory.Entries });
        }

        /// <summary>Rounds played to the end. The one somebody gives up in is not.</summary>
        internal static int FinishedRounds(GameController game)
        {
            int finished = 0;
            foreach (RoundInfo round in game.RoundManager.Rounds) if (round != null && round.Finished) finished++;
            return finished;
        }

        private static void Report(bool won, int roundsWon, string cardsPlayed, int rounds, int handCards, string opponent)
        {
            string url = DirectConnect.WebAddress + "/users/" + DirectConnect.UserId + "/ai_matches";
            byte[] body = Encoding.UTF8.GetBytes("{\"game_id\":" + _gameId + ",\"mode\":\"" + _mode + "\",\"won\":" +
                (won ? "true" : "false") + ",\"rounds_won\":" + roundsWon + ",\"cards_played\":" + cardsPlayed +
                ",\"rounds\":" + rounds + ",\"hand_cards\":" + handCards +
                ",\"opponent\":" + JsonConvert.ToString(opponent) + "}");
            ulong id = _gameId;
            Thread thread = new Thread(delegate ()
            {
                for (int attempt = 1; attempt <= 3; attempt++)
                {
                    try
                    {
                        HttpWebRequest request = (HttpWebRequest)WebRequest.Create(url);
                        request.Method = "POST";
                        request.ContentType = "application/json";
                        request.Timeout = 10000;
                        request.ContentLength = body.Length;
                        using (Stream stream = request.GetRequestStream()) stream.Write(body, 0, body.Length);
                        using (request.GetResponse()) { }
                        MelonLogger.Msg("[AiMatch] result of " + id + " sent: won=" + won + ", rounds=" + roundsWon + ", cards=" + cardsPlayed + ".");
                        return;
                    }
                    catch (Exception e)
                    {
                        MelonLogger.Warning("[AiMatch] could not send the result (" + attempt + "/3): " + e.Message);
                        Thread.Sleep(2000);
                    }
                }
            });
            thread.IsBackground = true;
            thread.Start();
        }

        // The game adds these pages only after network matches. They fill in when the server's
        // notifications for this match arrive, as they do online.
        private static bool ShowRewardPages(AppGameOutcomeState __instance)
        {
            if (!IsOurs(__instance)) return true;
            AccessTools.Method(typeof(AppGameOutcomeState), "CreateRewardsState").Invoke(__instance, null);
            AccessTools.Method(typeof(AppGameOutcomeState), "CreateExperienceState").Invoke(__instance, null);
            MatchRewardData rewards = RewardManager().GetRewardDataForGameID(_gameId, true);
            __instance.RewardState.SetMatchRewardData(rewards);
            __instance.LevelState.SetMatchRewardData(rewards);
            if (_mode == EGameType.ranked.ToString())
            {
                AccessTools.Method(typeof(AppGameOutcomeState), "CreateRankedState").Invoke(__instance, null);
                __instance.RankState.SetMatchRewardData(rewards, false);
            }
            return false;
        }

        // The Arena's results screen has only the level page, also after network matches.
        private static void FillArenaPage(AppGameOutcomeState __instance)
        {
            if (IsOurs(__instance))
                __instance.LevelState.SetMatchRewardData(RewardManager().GetRewardDataForGameID(_gameId, true));
        }

        private static MatchRewardManager RewardManager()
        {
            // GlobalNetworkManager is internal.
            Type type = typeof(AppGameOutcomeState).Assembly.GetType("GwentUnity.GlobalNetworkManager");
            object manager = typeof(Singleton<>).MakeGenericType(type)
                .GetProperty("Instance", BindingFlags.Static | BindingFlags.Public).GetValue(null, null);
            return (MatchRewardManager)type.GetProperty("MatchRewardManager").GetValue(manager, null);
        }
    }
}
