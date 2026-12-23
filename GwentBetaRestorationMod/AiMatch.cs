using System;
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
using HarmonyLib;
using MelonLoader;
using Newtonsoft.Json.Linq;
using RedTools;
using UnityEngine;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>
    /// An AI opponent when nobody else is searching, in casual and ranked. The match runs
    /// locally like Practice, but its result goes to the server, which pays it like a match
    /// against a person, and the results screen shows the XP and crown pages.
    ///
    /// ai_opponents in login.json: "offer" (default: ask after ai_wait_seconds without an
    /// opponent), "always" (don't search at all) or "never".
    /// </summary>
    internal static class AiMatch
    {
        /// <summary>Picks the opponent; null or a null result means a random Practice battle.</summary>
        internal static Func<BattleDefinition> PickOpponent;

        private static string _setting;
        private static float _wait;

        private static float _searchingSince = -1f;     // < 0: not searching
        private static PopupData _offer;                // the open question, if any
        private static volatile bool _rankedAiCounts = true;    // the server's "ranked_ai" setting
        private static bool _startWhenCancelled;        // answered Yes, the search is ending

        private static BattleInstance _battle;          // the running AI match
        private static ulong _gameId;
        private static string _mode;

        internal static void Apply(HarmonyLib.Harmony harmony, string setting, int waitSeconds)
        {
            _setting = String.IsNullOrEmpty(setting) ? "offer" : setting;
            _wait = waitSeconds > 0 ? waitSeconds : 45;
            Patch(harmony, typeof(BaseMatchmakingState), "OnUpdate", null, nameof(WhileMatchmaking));
            Patch(harmony, typeof(BaseMatchmakingState), "OnLeaveState", null, nameof(SearchLeft));
            Patch(harmony, typeof(AppMatchSetupState), "HandleMatchmakingCancelled", null, nameof(SearchCancelled));
            Patch(harmony, typeof(AppMatchSetupState), "HandleStartMatch", nameof(StartPressed), null);
            Patch(harmony, typeof(AppGameOutcomeState), "GatherCombatResults", null, nameof(MatchEnded));
            Patch(harmony, typeof(AppGameOutcomeState), "SetupOutcomeScreenForRegularGame", nameof(ShowRewardPages), null);
            MelonLogger.Msg("[AiMatch] AI opponents: " + _setting + ", after " + _wait + " s.");
        }

        private static void Patch(HarmonyLib.Harmony harmony, Type type, string method, string prefix, string postfix)
        {
            harmony.Patch(AccessTools.Method(type, method),
                prefix: prefix == null ? null : new HarmonyMethod(typeof(AiMatch), prefix),
                postfix: postfix == null ? null : new HarmonyMethod(typeof(AiMatch), postfix));
        }

        private static bool HasAi(EGameType type)
        {
            return type == EGameType.quick || type == EGameType.ranked;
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
            if (_setting != "offer" || !HasAi(__instance.GameType)) return;
            if (__instance.CurrentState != BaseMatchmakingState.MatchmakingState.Searching)
            {
                StopWaiting();      // found someone, or cancelled
                return;
            }
            if (_searchingSince < 0f)
            {
                _searchingSince = Time.realtimeSinceStartup;
                _startWhenCancelled = false;
                if (__instance.GameType == EGameType.ranked) AskServerSettings();
            }
            if (_offer != null || Time.realtimeSinceStartup - _searchingSince < _wait) return;

            PopupData offer = GwentUIManager.Instance.PopupManager.ShowYesNoPopup(
                "Nobody found yet",
                "Play against an AI opponent instead? " + (__instance.GameType != EGameType.ranked
                    ? "You earn the same rewards."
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

        private static void AskServerSettings()
        {
            string url = DirectConnect.WebAddress + "/settings";
            ThreadPool.QueueUserWorkItem(delegate (object state)
            {
                try
                {
                    using (WebClient web = new WebClient())
                        _rankedAiCounts = JObject.Parse(web.DownloadString(url)).Value<bool?>("ranked_ai") != false;
                }
                catch (Exception e)
                {
                    MelonLogger.Warning("[AiMatch] could not read the server's settings: " + e.Message);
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
            if (_setting != "always" || !HasAi(GameTypeOf(__instance))) return true;
            Start(__instance);
            __instance.OnStartMatch.Invoke();
            return false;
        }

        // ---- the match ---------------------------------------------------------------

        private static void Start(AppMatchSetupState setup)
        {
            BattleDefinition source = PickOpponent != null ? PickOpponent() : null;
            if (source == null) source = ASingleton<BattleDefinitionHolder>.Instance.GetRandomPracticeBattle();
            // A copy: the setters below write into the definition itself, and Practice shares it.
            BattleDefinition battle = UnityEngine.Object.Instantiate(source);
            battle.Settings.StartingPlayer = EStartingPlayer.CoinToss;      // in Practice the AI always starts
            BattleDefinitionFactory.Create(battle).SetPlayerInfoGOG(EPlayerId.P1)
                .SetVanityCurrent(EPlayerId.P1).SetDeckCurrent(EPlayerId.P1);

            _battle = BattleSetupFactory.Create(EGameplaySetupMode.SinglePlayer, battle);
            _mode = GameTypeOf(setup).ToString();
            _gameId = (ulong)(DateTime.UtcNow - new DateTime(1970, 1, 1)).TotalSeconds;
            ASingleton<GwentApp>.Instance.SetBattle(_battle);
            MelonLogger.Msg("[AiMatch] starting " + _mode + " match " + _gameId + " against " + source.name + ".");
            setup.OnDeckPicked.Invoke();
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
                CardsPlayed(__instance.GameController, me.Id));
        }

        /// <summary>For the daily quests "Play 40 cards". Also used for matches between people.</summary>
        internal static int CardsPlayed(GameController game, EPlayerId player)
        {
            int count = 0;
            foreach (AHistoryEntry entry in game.BattleHistory.Entries)
            {
                CardPlayedHistoryEntry played = entry as CardPlayedHistoryEntry;
                if (played != null && played.PlayerID == player) count++;
            }
            return count;
        }

        private static void Report(bool won, int roundsWon, int cardsPlayed)
        {
            string url = DirectConnect.WebAddress + "/users/" + DirectConnect.UserId + "/ai_matches";
            byte[] body = Encoding.UTF8.GetBytes("{\"game_id\":" + _gameId + ",\"mode\":\"" + _mode + "\",\"won\":" +
                (won ? "true" : "false") + ",\"rounds_won\":" + roundsWon + ",\"cards_played\":" + cardsPlayed + "}");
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
