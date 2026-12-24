using System;
using System.Collections;
using System.Collections.Generic;
using System.Net;
using System.Threading;
using CrimsonUI;
using GwentGameplay;
using GwentUnity;
using GwentUnity.Social;
using GwentUnity.Vanity;
using HarmonyLib;
using Localization;
using MelonLoader;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using RedTools;
using SocialFeatures.DataSource;
using SocialFeatures.Manager;
using SocialFeatures.Model;
using TMPro;
using UnityEngine;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>
    /// Who else is in the game: how many, in the bar with the game's version; and their names in the contacts
    /// window, in a section next to the friends, where they can be challenged and invited as friends. Whoever
    /// doesn't want to be listed can say so in the game's settings.
    /// </summary>
    internal static class OnlinePlayers
    {
        private const ContactsSection.SectionType Online = (ContactsSection.SectionType)4;      // neither value
        private const SettingsKey ShowMe = (SettingsKey)301;                                    // is used by the game
        private const int RefreshSeconds = 10;
        private const float RightOfLogo = 305f;

        private static readonly ContactsSection Section = new ContactsSection { Type = Online };
        private static volatile int _others = -1;           // -1: the server doesn't say
        private static volatile bool _visible = true;
        private static TextMeshProUGUI _label;
        private static int _labelShows;
        private static bool _listening;

        internal static void Apply(HarmonyLib.Harmony harmony)
        {
            Patch(harmony, typeof(UIMainMenuTopBarPanel), "Update", null, nameof(MenuUpdate));
            Patch(harmony, typeof(ContactsWindow), "BeforeShow", nameof(AddSection), nameof(WindowShown));
            Patch(harmony, typeof(ContactsSection), "get_Name", null, nameof(SectionName));
            Patch(harmony, typeof(ContactsSection), "get_CounterText", null, nameof(SectionCounter));
            Patch(harmony, typeof(ContactExt), "RefreshActions", null, nameof(ActionsRefreshed));
            Patch(harmony, typeof(UISettingsPanel), "PopulateLeftContainer", nameof(AddSetting), null);
        }

        private static void Patch(HarmonyLib.Harmony harmony, Type type, string method, string prefix, string postfix)
        {
            harmony.Patch(AccessTools.Method(type, method), prefix == null ? null : new HarmonyMethod(typeof(OnlinePlayers), prefix),
                                                            postfix == null ? null : new HarmonyMethod(typeof(OnlinePlayers), postfix));
        }

        /// <summary>Part of every answer to the question for invitations, which the mod asks every two seconds.</summary>
        internal static void Heard(Dictionary<string, string> answer)
        {
            int others;
            _others = answer.ContainsKey("online") && int.TryParse(answer["online"], out others) ? others : -1;
            _visible = !answer.ContainsKey("visible") || answer["visible"] == "true";
        }

        // ---- the number in the main menu -----------------------------------------------------

        private static void MenuUpdate(TextMeshProUGUI ___m_VersionLabel)
        {
            if (_label == null)
            {
                _label = UnityEngine.Object.Instantiate(___m_VersionLabel, ___m_VersionLabel.transform.parent, false);
                _label.name = "OnlinePlayers";
                _label.alignment = TextAlignmentOptions.Left;
                RectTransform place = _label.rectTransform;         // the version is on the right of the same bar
                place.anchorMin = place.anchorMax = place.pivot = new Vector2(0f, place.pivot.y);
                place.anchoredPosition = new Vector2(RightOfLogo, place.anchoredPosition.y);
                _labelShows = -2;
            }
            if (_labelShows == _others) return;
            _labelShows = _others;
            _label.text = _others < 0 ? "" : _others == 0 ? "No other players online"
                        : _others == 1 ? "1 other player online" : _others + " other players online";
        }

        // ---- the section in the contacts window ----------------------------------------------

        private static void AddSection(ContactsController ___m_ContactsController)
        {
            AddTexts();
            if (_others >= 0 && !___m_ContactsController.ContactSections.Contains(Section))
                ___m_ContactsController.ContactSections.Add(Section);
        }

        private static void WindowShown(ContactsWindow __instance)
        {
            if (_others >= 0) __instance.StartCoroutine(Refresh());       // ends when the window closes
        }

        private static IEnumerator Refresh()
        {
            while (true)
            {
                string answer = null;
                AiMatch.Ask("/online", text => answer = text);
                float next = Time.realtimeSinceStartup + RefreshSeconds;
                while (answer == null && Time.realtimeSinceStartup < next) yield return null;
                if (answer != null) Show((JArray)JObject.Parse(answer)["players"]);
                while (Time.realtimeSinceStartup < next) yield return null;
            }
        }

        private static void Show(JArray players)
        {
            List<Contact> before = new List<Contact>(Section.Contacts);
            Section.Contacts.Clear();
            foreach (JToken player in players)
            {
                string name = (string)player["name"];
                if (name == DirectConnect.UserName) continue;
                Contact contact = Known(name) ?? NewContact(name, player);
                contact.RichPresence = (string)player["status"] == "playing" ? RichPresenceStatus.Game : RichPresenceStatus.Menus;
                Section.Contacts.AddUniqueContact(contact);
                Update(contact);
            }
            foreach (Contact contact in before) if (!Section.Contacts.Contains(contact)) Update(contact);
            Section.OnSectionUpdated.Invoke(Section, "online");
        }

        /// <summary>Friends, pending friends and recent opponents are the same contact in each section.</summary>
        private static Contact Known(string name)
        {
            foreach (ContactsSection section in Singleton<SocialController>.Instance.ContactsController.ContactSections)
                if (section != Section)
                    foreach (Contact contact in section.Contacts) if (contact.Name == name) return contact;
            return null;
        }

        /// <summary>The number is not the player's user ID, but the server takes it for all that is possible here.</summary>
        private static Contact NewContact(string name, JToken player)
        {
            ContactsFacade contacts = Singleton<SocialController>.Instance.SocialFacade.Contacts;
            Contact contact = contacts.PersonaManager.GetContactForPersona(new PersonaInfo((ulong)player["id"]));
            if (contact.Friendship == Contact.FriendshipType.Unknown) contact.Friendship = Contact.FriendshipType.NotFriend;
            contact.AccountStatus = Contact.GwentStatusType.HasGwentAccount;
            contact.Name = name;
            contact.PlayerVanityResources = Singleton<PlayerGameVanityResourcesManager>.Instance.LoadVanityData(new PlayerVanityData
            {
                AvatarId = (ulong)player["avatar"], BorderId = (ulong)player["border"], TitleId = (ulong)player["title"]
            });
            return contact;
        }

        private static void Update(Contact contact)
        {
            ((ContactExt)contact).RefreshActions(true);
            contact.OnContactUpdated.Invoke(contact, "online");
        }

        /// <summary>The game only knows whether friends are online, and only they can be challenged.</summary>
        private static void ActionsRefreshed(ContactExt __instance)
        {
            if (!Section.Contacts.Contains(__instance)) return;
            __instance.IsOnline = OnlineStatus.Online;
            __instance.AvaialableActions.AddUnique(ContactActionType.ChallengeToDuel);
        }

        private static void SectionName(ContactsSection __instance, ref string __result)
        {
            if (__instance.Type == Online) __result = "contacts_section_online";
        }

        private static void SectionCounter(ContactsSection __instance, ref string __result)
        {
            if (__instance.Type == Online) __result = __instance.Contacts.Count.ToString();
        }

        // ---- the setting -----------------------------------------------------------------------

        /// <summary>The server keeps it, because the launcher has the same switch.</summary>
        private static void AddSetting()
        {
            if (_others < 0) return;
            AddTexts();
            SettingsRegistry settings = Singleton<SettingsRegistry>.Instance;
            ISettingsNode node = settings.GetNodeForKey(ShowMe);
            if (node == null)
            {
                SettingsNodeWrapper added = new SettingsNodeWrapper();
                added.Create(ShowMe, "true", new List<string> { "false", "true" }, null, false);
                added.NodeSaved.AddListener(new Action<ISettingsNode>(SettingSaved), false, 1000);
                settings.Wrappers.Add(added);
                settings.CurrentPlatformSettings.Categories.Find(tab => tab.Category == SettingsCategory.GENERAL)
                    .Settings.Insert(2, new PlatformSettingsEntry { Setting = ShowMe });        // below the languages
                node = added;
            }
            node.SetValue(_visible ? "true" : "false");
        }

        private static void SettingSaved(ISettingsNode node)
        {
            bool visible = node.GetValueAsBool();
            if (visible == _visible) return;
            _visible = visible;
            string body = JsonConvert.SerializeObject(new { username = DirectConnect.UserName, id = DirectConnect.UserId, code = DirectConnect.Code, visible });
            ThreadPool.QueueUserWorkItem(delegate (object state)
            {
                try
                {
                    using (WebClient web = new WebClient()) web.UploadString(DirectConnect.WebAddress + "/online/visibility", body);
                }
                catch (Exception e)
                {
                    MelonLogger.Warning("[OnlinePlayers] could not tell the server: " + e.Message);
                }
            });
        }

        private static void AddTexts()
        {
            LocalizationManager texts = LocalizationManager.Instance;
            if (!_listening) texts.OnLocaleChanged.AddListener(new Action<string>(delegate { AddTexts(); }), false, 1);
            _listening = true;
            string setting = "panel_settings_entry_" + ShowMe.AsString();
            foreach (KeyValuePair<string, string> text in new Dictionary<string, string>
            {
                { "contacts_section_online", "Online" }, { setting, "Show Others When I'm Online" },
                { setting + "_false", texts.GetTranslationText("panel_settings_entry_mute_taunts_false") },
                { setting + "_true", texts.GetTranslationText("panel_settings_entry_mute_taunts_true") }
            })
                texts.m_translations[text.Key] = new Translation { Language = texts.CurrentLanguage, Text = text.Value };
        }
    }
}
