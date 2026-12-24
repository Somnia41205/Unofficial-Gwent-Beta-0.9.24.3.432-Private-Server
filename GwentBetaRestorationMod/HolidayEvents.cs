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
    /// server says when it runs. Also tells the server how a challenge went, for the XP.
    /// </summary>
    internal static class HolidayEvents
    {
        private static HolidayEventDefinition _event;
        private static JObject _running;            // { id, start, end }, or null
        private static Dictionary<string, Dictionary<string, string>> _texts;

        internal static void Apply(HarmonyLib.Harmony harmony)
        {
            Patch(harmony, AccessTools.PropertyGetter(typeof(HolidayEventDefinitionReference), "CurrentHolidayEventDefinition"), null, nameof(EventLoaded));
            Patch(harmony, AccessTools.Method(typeof(BaseLocalization), "LoadLanguage"), null, nameof(AddTexts));
            Patch(harmony, AccessTools.Method(typeof(UIHolidayEventEncounter), "Initialize"), null, nameof(EncounterShown));
            Patch(harmony, AccessTools.Method(typeof(UIHolidayEventBanner), "Awake"), null, nameof(BannerShown));
            Patch(harmony, AccessTools.Method(typeof(CoinVisualsControl), "SetupCoinMaterials"), null, nameof(CoinShown));
            Patch(harmony, AccessTools.Method(typeof(UserService), "SetAccomplishment"), nameof(AddMatch), null);
            AiMatch.Ask("/settings", answer =>
            {
                _running = JObject.Parse(answer)["holiday"] as JObject;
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
            if (_event == null || _running == null || _event.Id != (string)_running["id"]) return;
            foreach (string which in new[] { "Start", "End" })
            {
                DateTime date = ((DateTime)_running[which.ToLowerInvariant()]).ToUniversalTime();
                AccessTools.Field(typeof(HolidayEventDefinition), "m_" + which + "Date").SetValue(_event, date);
                AccessTools.Field(typeof(HolidayEventDefinition), "m_" + which + "DateParsed").SetValue(_event, true);
            }
            // its own welcome window advertises a bundle that was sold for real money
            _event.IntroPopupTitleKey = "popup_midwinter_hunt_title";
            _event.IntroPopupTextKey = "popup_midwinter_hunt_desc";
            MelonLogger.Msg("[Holiday] " + _event.DebugDescription + " runs until " + _event.EndDate.ToString("u"));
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
