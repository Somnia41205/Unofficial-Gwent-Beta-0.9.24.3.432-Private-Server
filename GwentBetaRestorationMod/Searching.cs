using System;
using System.Collections;
using System.Collections.Generic;
using CrimsonUI;
using DataAccessProvider;
using GwentUnity;
using GwentVisuals;
using HarmonyLib;
using Localization;
using MelonLoader;
using Newtonsoft.Json.Linq;
using RedTools;
using UnityEngine;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>
    /// Few people play this version, so nobody should miss somebody who is looking for a match:
    /// a message in the menus says so, and casual and ranked players meet each other when nobody in their own
    /// mode is there. Each of them is paid as if both had chosen the same. The server does the pairing; whoever
    /// doesn't want it says so on the match setup screen. The messages have a switch in the game's settings.
    /// </summary>
    internal static class Searching
    {
        private const SettingsKey Tell = (SettingsKey)302;      // not used by the game
        private const int QuietSeconds = 600;                   // before the same player is announced again

        private static MelonPreferences_Entry<bool> _tell, _bothModes;
        private static readonly Dictionary<string, float> LastSeen = new Dictionary<string, float>();
        private static volatile string _others;                 // what the server said last, as JSON
        private static bool _watching;

        internal static void Apply(HarmonyLib.Harmony harmony)
        {
            MelonPreferences_Category settings = MelonPreferences.CreateCategory("GwentBeta");
            _tell = settings.CreateEntry("tell_who_is_searching", true);
            _bothModes = settings.CreateEntry("casual_and_ranked", true);
            harmony.Patch(AccessTools.Method(typeof(UIMatchSetupPanel), "InitializeAndShow"),
                postfix: new HarmonyMethod(typeof(Searching), nameof(ShowChoice)));
            harmony.Patch(AccessTools.Method(typeof(UISettingsPanel), "PopulateLeftContainer"),
                prefix: new HarmonyMethod(typeof(Searching), nameof(AddSetting)));
        }

        /// <summary>For the question for invitations, which the mod asks every two seconds.</summary>
        internal static string Question { get { return _bothModes == null || _bothModes.Value ? "" : "?own_mode_only=1"; } }

        /// <summary>Part of every answer to it, but only while somebody is searching.</summary>
        internal static void Heard(Dictionary<string, string> answer)
        {
            string others;
            _others = answer.TryGetValue("searching", out others) ? others : null;
            if (_watching) return;
            _watching = true;
            MelonCoroutines.Start(Watch());
        }

        // ---- the message -----------------------------------------------------------------------

        private static IEnumerator Watch()
        {
            while (true)
            {
                yield return new WaitForSeconds(1f);
                string others = _others;
                if (others == null || !_tell.Value) continue;
                foreach (JToken player in JArray.Parse(others))
                {
                    string name = (string)player["name"], mode = (string)player["type"], who = name + "|" + mode;
                    float last;
                    bool known = LastSeen.TryGetValue(who, out last) && Time.realtimeSinceStartup - last < QuietSeconds;
                    if (!known && !InTheMenus()) continue;      // after the match, if they still search then
                    LastSeen[who] = Time.realtimeSinceStartup;
                    if (known) continue;
                    GwentUIManager.Instance.NotificationManager.ShowSlideNotification(UINotificationData.EIcon.Info,
                        (name == "" ? "Someone" : name) + " is looking for a match (" + (mode == "arena" ? "Arena" : mode == "ranked" ? "Ranked" : "Casual") + ")",
                        "", UINotificationData.EPriority.Normal, false, false);
                }
            }
        }

        private static bool InTheMenus()
        {
            return ASingleton<GwentApp>.Instance.Battle == null;    // also set while searching oneself
        }

        // ---- the choice on the match setup screen ----------------------------------------------

        private static void ShowChoice(UIMatchSetupPanel __instance, MatchSetupConfigData config)
        {
            MatchSetupMultiConfigData online = config as MatchSetupMultiConfigData;
            if (!DirectConnect.Active || online == null || online.GameType != EGameType.quick && online.GameType != EGameType.ranked)
            {
                DropList.Remove(__instance, "Modes");
                return;
            }
            List<string> texts = new List<string> { "Casual and ranked", online.GameType == EGameType.ranked ? "Ranked only" : "Casual only" };
            try
            {
                new DropList(__instance, "Modes", new Vector2(0f, -124f), 330f,
                    () => "Opponents: " + texts[_bothModes.Value ? 0 : 1],
                    () => new List<DropList.Group> { new DropList.Group { Items = texts } },
                    picked =>
                    {
                        _bothModes.Value = picked == 0;
                        MelonPreferences.Save();
                    });
            }
            catch (Exception e) { MelonLogger.Warning("[Searching] choice of opponents: " + e); }
        }

        // ---- the setting -----------------------------------------------------------------------

        private static void AddSetting()
        {
            if (!DirectConnect.Active) return;
            LocalizationManager texts = LocalizationManager.Instance;
            string name = "panel_settings_entry_" + Tell.AsString();
            foreach (KeyValuePair<string, string> text in new Dictionary<string, string>
            {
                { name, "Tell Me Who Is Looking for a Match" },
                { name + "_false", texts.GetTranslationText("panel_settings_entry_mute_taunts_false") },
                { name + "_true", texts.GetTranslationText("panel_settings_entry_mute_taunts_true") }
            })
                texts.m_translations[text.Key] = new Translation { Language = texts.CurrentLanguage, Text = text.Value };

            SettingsRegistry settings = Singleton<SettingsRegistry>.Instance;
            ISettingsNode node = settings.GetNodeForKey(Tell);
            if (node == null)
            {
                SettingsNodeWrapper added = new SettingsNodeWrapper();
                added.Create(Tell, "true", new List<string> { "false", "true" }, null, false);
                added.NodeSaved.AddListener(new Action<ISettingsNode>(saved =>
                {
                    _tell.Value = saved.GetValueAsBool();
                    MelonPreferences.Save();
                }), false, 1000);
                settings.Wrappers.Add(added);
                settings.CurrentPlatformSettings.Categories.Find(tab => tab.Category == SettingsCategory.GENERAL)
                    .Settings.Insert(2, new PlatformSettingsEntry { Setting = Tell });      // below the languages
                node = added;
            }
            node.SetValue(_tell.Value ? "true" : "false");
        }
    }
}
