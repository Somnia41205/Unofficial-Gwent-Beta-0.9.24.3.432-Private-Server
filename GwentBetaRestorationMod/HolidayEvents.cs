using System;
using System.Collections.Generic;
using System.IO;
using Fungus;
using FungusExtension;
using GwentGameplay;
using GwentUnity;
using GwentVisuals;
using GwentWebServiceClient.DTO;
using GwentWebServiceClient.Services.GOGRest;
using HarmonyLib;
using ICSharpCode.SharpZipLib.GZip;
using MelonLoader;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using RedTools;
using UnityEngine;
using UnityEngine.UI;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>
    /// Brings the Midwinter Hunt back, the last holiday event of the beta. The game still has it, but its dates
    /// are over (it ended on 9 January 2018), and this version lacks its texts and parts of its screen. The
    /// server says when it runs; a player can also have it all year, with an entry in the game's settings.
    /// Also tells the server how a challenge went, for the XP.
    /// </summary>
    internal static class HolidayEvents
    {
        private static HolidayEventDefinition _event;
        private static JObject _season;             // { id, start, end } of this or the next one; null: never
        private const SettingsKey AllYear = (SettingsKey)300;       // not used by the game
        private static Dictionary<string, Dictionary<string, string>> _texts;

        internal static void Apply(HarmonyLib.Harmony harmony)
        {
            Patch(harmony, AccessTools.PropertyGetter(typeof(HolidayEventDefinitionReference), "CurrentHolidayEventDefinition"), null, nameof(EventLoaded));
            Patch(harmony, AccessTools.Method(typeof(BaseLocalization), "LoadLanguage"), null, nameof(AddTexts));
            Patch(harmony, AccessTools.Method(typeof(UISettingsPanel), "PopulateLeftContainer"), nameof(AddSetting), null);
            Patch(harmony, AccessTools.Method(typeof(AppMainMenuStateV2), "OnSettingsClosed"), null, nameof(SettingsClosed));
            Patch(harmony, AccessTools.Method(typeof(UIHolidayEventEncounter), "Initialize"), null, nameof(EncounterShown));
            Patch(harmony, AccessTools.Method(typeof(UIHolidayEventBanner), "Awake"), null, nameof(BannerShown));
            Patch(harmony, AccessTools.Method(typeof(CoinVisualsControl), "SetupCoinMaterials"), null, nameof(CoinShown));
            Patch(harmony, AccessTools.Method(typeof(UserService), "SetAccomplishment"), nameof(AddMatch), null);
            AiMatch.Ask("/settings", answer =>
            {
                _season = JObject.Parse(answer)["holiday"] as JObject;
                SetDates();
            });
        }

        private static void Patch(HarmonyLib.Harmony harmony, System.Reflection.MethodBase method, string prefix, string postfix)
        {
            harmony.Patch(method, prefix == null ? null : new HarmonyMethod(typeof(HolidayEvents), prefix),
                                  postfix == null ? null : new HarmonyMethod(typeof(HolidayEvents), postfix));
        }

        private static void EventLoaded(HolidayEventDefinition __result)
        {
            _event = __result;
            SetDates();
        }

        private static void SetDates()
        {
            if (_event == null || _season == null || _event.Id != (string)_season["id"]) return;
            DateTime start = ((DateTime)_season["start"]).ToUniversalTime();
            SetDate("Start", start, true);
            bool inSeason = _event.TimeBeforeStart <= TimeSpan.Zero;        // by the game's clock, not the PC's
            bool runs = inSeason || RedPrefs.GetString(AllYear.AsString()) == "true";
            SetDate("Start", inSeason ? start : DateTime.MinValue, runs);
            SetDate("End", ((DateTime)_season["end"]).ToUniversalTime(), runs);
            if (!runs) return;
            // its own welcome window advertises a bundle that was sold for real money
            _event.IntroPopupTitleKey = "popup_midwinter_hunt_title";
            _event.IntroPopupTextKey = "popup_midwinter_hunt_desc";
            MelonLogger.Msg("[Holiday] " + _event.DebugDescription + " runs until " + _event.EndDate.ToString("u"));
        }

        /// <summary>Without a new date the game reads its own one again, from 2018.</summary>
        private static void SetDate(string which, DateTime date, bool useNew)
        {
            AccessTools.Field(typeof(HolidayEventDefinition), "m_" + which + "Date").SetValue(_event, date);
            AccessTools.Field(typeof(HolidayEventDefinition), "m_" + which + "DateParsed").SetValue(_event, useNew);
        }

        /// <summary>One more entry in the game's settings, under "General". The game shows and saves it itself.</summary>
        private static void AddSetting()
        {
            SettingsRegistry settings = Singleton<SettingsRegistry>.Instance;
            if (_season == null || settings.GetNodeForKey(AllYear) != null) return;
            SettingsNodeWrapper node = new SettingsNodeWrapper();
            node.Create(AllYear, "false", new List<string> { "false", "true" }, RedPrefs.GetString(AllYear.AsString()), false);
            node.NodeSaved.AddListener(new Action<ISettingsNode>(delegate { SetDates(); }), false, 1000);
            settings.Wrappers.Add(node);
            settings.CurrentPlatformSettings.Categories.Find(tab => tab.Category == SettingsCategory.GENERAL)
                .Settings.Insert(2, new PlatformSettingsEntry { Setting = AllYear });       // below the languages
        }

        /// <summary>The game builds the page "Adventures" only once, so the event would come or go after the next match.</summary>
        private static void SettingsClosed(AppMainMenuStateV2 __instance, AppMainMenuSingleplayerState ___m_SingleplayerState, UIMainMenuContentPanel ___m_ContentPanel)
        {
            UIMainMenuSection page = (UIMainMenuSection)AccessTools.Field(typeof(MainMenuSectionState), "m_Section").GetValue(___m_SingleplayerState);
            if (page == null || page.Windows[0].Panes.Exists(tile => tile.Kind == EMainMenuPane.HolidayEvent) == HolidayEventsService.Instance.HasActiveEvent) return;
            foreach (UIMainMenuPane tile in page.Windows[0].Panes) UnityEngine.Object.Destroy(tile.Visual.gameObject);
            page.RemoveWindow(page.Windows[0]);
            AccessTools.Method(typeof(AppMainMenuSingleplayerState), "PrepareUI").Invoke(___m_SingleplayerState, null);
            ___m_ContentPanel.PrepareNavigation(__instance);
        }

        /// <summary>The game looks for the texts in its own files, where they are missing.</summary>
        private static void AddTexts(BaseLocalization __instance, string languageCode, Dictionary<string, string> __result)
        {
            GwentLocalization texts = __instance as GwentLocalization;
            if (texts == null || __result.Count > 0 || texts.LocalizationResourcesPath == null || !texts.LocalizationResourcesPath.Contains("/HolidayEvents/")) return;
            if (_texts == null)
            {
                using (GZipInputStream zip = new GZipInputStream(new MemoryStream(Convert.FromBase64String(HolidayTexts.Data))))
                using (StreamReader reader = new StreamReader(zip))
                    _texts = JsonConvert.DeserializeObject<Dictionary<string, Dictionary<string, string>>>(reader.ReadToEnd());
            }
            Dictionary<string, string> language;
            if (!_texts.TryGetValue(languageCode.ToLowerInvariant(), out language)) language = _texts["en-us"];
            string part = "." + Path.GetFileName(texts.LocalizationResourcesPath) + ".";       // "SAY.holiday_03_common.7"
            foreach (KeyValuePair<string, string> text in language) if (text.Key.Contains(part)) __result[text.Key] = text.Value;
            string setting = "panel_settings_entry_" + AllYear.AsString();
            __result[setting] = language[_event.TitleKey];
            __result[setting + "_false"] = "In season";
            __result[setting + "_true"] = "All year";
        }

        // ---- the screen ----------------------------------------------------------------------

        /// <summary>Pictures this version no longer has in the tile of a match, and shows as white boxes. As in 0.9.18.</summary>
        private static readonly Dictionary<string, string> Pictures = new Dictionary<string, string>
        {
            { "Frame", "match_frame_locked" }, { "Frame_inner", "match_frame_default" }, { "Lock", "big_lock" },
            { "Frame_COMPLETE", "match_frame_complete" }, { "BannerBG_COMPLETE", "text_banner_complete" },
            { "PaneBG_SELECTED_INCOMPLETE", "mainmenu_tile_inactive" }, { "PaneBG_HIT_INCOMPLETE", "mainmenu_tile_active" },
            { "PaneBG_HIT_COMPLETE", "mainmenu_tile_inactive_green" }, { "RewardBG_SMALL_COMPLETE", "lock_complete" },
            { "Tick", "icon_tick" }, { "RewardBG_BIG_NORMAL", "big_reward" }, { "RewardBG_BIG_COMPLETE", "big_reward_complete" },
            { "Chest_CLOSED", "chest_closed" }, { "Chest_OPEN", "chest_open" }
        };

        private static void EncounterShown(UIHolidayEventEncounter __instance)
        {
            foreach (Image image in __instance.GetComponentsInChildren<Image>(true))
            {
                string picture;
                if (image.sprite != null || !Pictures.TryGetValue(image.name, out picture)) continue;
                Image missing = image;
                missing.enabled = false;
                (missing.GetComponent<AssetLoader>() ?? missing.gameObject.AddComponent<AssetLoader>())
                    .Load(picture, delegate { missing.enabled = missing.sprite != null; });
            }
        }

        /// <summary>The sparks on the picture frame would be a black square: their effects come from an older Unity.
        /// The game has a newer copy of them, or at least something similar.</summary>
        private static void BannerShown(UIHolidayEventBanner __instance)
        {
            foreach (ParticleSystemRenderer sparks in __instance.GetComponentsInChildren<ParticleSystemRenderer>(true))
                sparks.material.shader = Shader.Find(sparks.material.shader.name) ?? Shader.Find("Particles/Additive");
        }

        /// <summary>Geralt is neutral, and the coin has no picture for that. It would be all white.</summary>
        private static void CoinShown(Material ___m_CoinMaterial)
        {
            foreach (string side in new[] { "_IconPlayer", "_IconOpponent" })
                if (___m_CoinMaterial.GetTexture(side) == null) ___m_CoinMaterial.SetTexture(side, NoPicture());
        }

        private static Texture2D NoPicture()
        {
            Texture2D empty = new Texture2D(1, 1);
            empty.SetPixel(0, 0, Color.clear);
            empty.Apply();
            return empty;
        }

        // ---- XP for challenges -------------------------------------------------------------

        private sealed class WonMatch : User.Accomplishment
        {
            [JsonProperty("rounds")] public int Rounds;
            [JsonProperty("hand_cards")] public int HandCards;
        }

        /// <summary>A won challenge or event match is reported with the rounds and cards that count for the XP.</summary>
        private static void AddMatch(ref User.Accomplishment accomplishment)
        {
            GameInstance game = ASingleton<GwentApp>.Instance.CurrentGame;
            if (accomplishment is WonMatch || game == null || game.GameController == null || !game.GameController.GameEnded) return;
            accomplishment = new WonMatch
            {
                Type = accomplishment.Type,
                Rounds = AiMatch.FinishedRounds(game.GameController),
                HandCards = AiMatch.HandCards(game.GameController)[(int)game.GameController.PlayerManager.LocalPlayer.Id]
            };
        }
    }
}
