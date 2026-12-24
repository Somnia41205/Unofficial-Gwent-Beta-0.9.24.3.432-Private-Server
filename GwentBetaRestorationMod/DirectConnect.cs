using System;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using Galaxy.Api;
using GwentWebServiceClient.Services;
using HarmonyLib;
using MelonLoader;
using Newtonsoft.Json;
using UnityEngine;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>
    /// Points the game itself at the private server, so nothing on the PC has to be changed
    /// (no DNS, certificates or GOG service). Active only when login.json exists in
    /// %USERPROFILE%\AppData\LocalLow\CDProjektRED\Gwent\Gwent Beta Restoration:
    ///     { "server": "192.168.0.36", "username": "Name", "user_id": "123" }
    /// Without that file every patch is skipped and the old launcher works as before.
    ///
    /// Two halves of the game go online on their own:
    ///  - GOG's library (sign-in, friends, notifications) takes its addresses from
    ///    GalaxyPeer_default.json in the config folder it is given.
    ///  - The game's own web client takes them from MasterServiceSettings.
    /// </summary>
    internal static class DirectConnect
    {
        // Must match server.py (DIRECT_PORT, invitations) and broker.py.
        private const int WebPort = 8448;
        private const int BrokerPort = 8445;

        private sealed class Login
        {
            public string server { get; set; }
            public string username { get; set; }
            public string user_id { get; set; }
            public string code { get; set; }            // the account's sign-in code
            public string ai_opponents { get; set; }    // see AiMatch
            public int ai_wait_seconds { get; set; }
        }

        private static Login _login;
        private static string _galaxyConfigFolder;

        /// <summary>Host for the mod's own requests; the old launcher proxies them locally.</summary>
        internal static string ServerHost { get { return _login != null ? _login.server : "127.0.0.1"; } }

        /// <summary>For the mod's own requests to server.py; only valid with a login.json.</summary>
        internal static string WebAddress { get { return "http://" + _login.server + ":" + WebPort; } }
        internal static bool Active { get { return _login != null; } }
        internal static string UserId { get { return _login.user_id; } }
        internal static string UserName { get { return _login.username; } }
        internal static string Code { get { return _login.code; } }     // null in a login.json of an older launcher

        // Patched by hand and not with [HarmonyPatch]: MelonLoader applies attribute patches a
        // second time, which would sign in twice.
        internal static void Apply(HarmonyLib.Harmony harmony)
        {
            // A login.json in this copy's own UserData folder wins, so that a second copy of the
            // game can play as another account on the same PC.
            string folder = MelonUtils.UserDataDirectory;
            if (!File.Exists(Path.Combine(folder, "login.json")))
                folder = Path.Combine(Application.persistentDataPath, "Gwent Beta Restoration");
            string file = Path.Combine(folder, "login.json");
            if (!File.Exists(file)) return;
            try
            {
                Login login = JsonConvert.DeserializeObject<Login>(File.ReadAllText(file));
                if (login == null || String.IsNullOrEmpty(login.server) ||
                    String.IsNullOrEmpty(login.username) || String.IsNullOrEmpty(login.user_id))
                {
                    MelonLogger.Error("[DirectConnect] login.json needs server, username and user_id - ignored.");
                    return;
                }
                _galaxyConfigFolder = WriteGalaxyConfig(Path.Combine(folder, "Galaxy"), login.server);
                _login = login;

                // Python's web server does not answer "Expect: 100-continue".
                ServicePointManager.Expect100Continue = false;

                foreach (ConstructorInfo ctor in typeof(InitParams).GetConstructors())
                    if (Array.Exists(ctor.GetParameters(), p => p.Name == "_configFilePath"))
                        harmony.Patch(ctor, prefix: new HarmonyMethod(typeof(DirectConnect), nameof(UseOurGalaxyConfig)));
                harmony.Patch(AccessTools.Method(typeof(IUser), "SignIn", new Type[] { typeof(bool) }),
                    prefix: new HarmonyMethod(typeof(DirectConnect), nameof(SignInWithOurAccount)));
                harmony.Patch(AccessTools.Method(typeof(MasterServiceSettings), "LoadSettingsFromFile"),
                    postfix: new HarmonyMethod(typeof(DirectConnect), nameof(UseOurServices)));
                AiMatch.Apply(harmony, login.ai_opponents, login.ai_wait_seconds);
                MelonLogger.Msg("[DirectConnect] connecting to " + login.server + " as " + login.username + ".");
            }
            catch (Exception e)
            {
                _login = null;
                MelonLogger.Error("[DirectConnect] not active: " + e);
            }
        }

        private static string WriteGalaxyConfig(string folder, string server)
        {
            var web = new Dictionary<string, object> { { "host", server }, { "port", WebPort }, { "ssl", false } };
            var content = new Dictionary<string, object>
            {
                { "broker", new Dictionary<string, object> { { "host", server }, { "port", BrokerPort }, { "ssl", false } } },
                { "broker_enabled", true },
                { "remote_configuration_enabled", false },
                // The only appender: the vanilla file also sends the log to GOG.
                { "logging_appenders", new object[] { new Dictionary<string, object>
                    {
                        { "type", "file" }, { "level", "trace" }, { "truncate", true }, { "cache", true },
                        { "filename", "{user_app_data}Low/CDProjektRED/Gwent/GalaxyPeer.{pid}.log" }
                    } } }
            };
            foreach (string api in new[] { "auth", "users", "chat", "rich_presence", "multiplayer", "gameplay",
                                           "file_sharing", "file_storage" })
                content[api + "_web_api"] = web;

            Directory.CreateDirectory(folder);
            File.WriteAllText(Path.Combine(folder, "GalaxyPeer_default.json"),
                JsonConvert.SerializeObject(new Dictionary<string, object> { { "content", content } }, Formatting.Indented));
            File.WriteAllText(Path.Combine(folder, "GalaxyPeer.ini"), "[DEFAULT]\n");
            return folder.Replace("\\", "/");
        }

        private static void UseOurGalaxyConfig(ref string _configFilePath)
        {
            _configFilePath = _galaxyConfigFolder;
        }

        // SignIn(bool) asks GOG's Windows service who is logged in. This one asks the server.
        private static bool SignInWithOurAccount(IUser __instance)
        {
            MelonLogger.Msg("[DirectConnect] signing in.");
            __instance.SignIn(_login.username, String.IsNullOrEmpty(_login.code) ? _login.user_id : _login.code);
            ThreadPool.QueueUserWorkItem(TellRegion);
            return false;
        }

        // For the leaderboard's region tabs. The server keeps the continent only.
        private static void TellRegion(object state)
        {
            try
            {
                StringBuilder country = new StringBuilder(16);
                GetUserDefaultGeoName(country, country.Capacity);
                using (WebClient web = new WebClient())
                    web.UploadString(WebAddress + "/users/" + UserId + "/region", "{\"country\":\"" + country + "\"}");
            }
            catch (Exception e)
            {
                MelonLogger.Warning("[DirectConnect] could not tell the server the region: " + e.Message);
            }
        }

        // The country set in Windows, e.g. "DE". Needs Windows 10.
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
        private static extern int GetUserDefaultGeoName(StringBuilder name, int size);

        // https://seawolf-deck.gog.com -> http://server:8448/host/seawolf-deck.gog.com
        private static void UseOurServices(MasterServiceSettings __instance)
        {
            foreach (FieldInfo field in typeof(MasterServiceSettings).GetFields())
            {
                if (field.FieldType != typeof(string) || !field.Name.EndsWith("ServiceAddress")) continue;
                string address = (string)field.GetValue(__instance);
                if (String.IsNullOrEmpty(address) || !address.StartsWith("https://")) continue;
                field.SetValue(__instance, WebAddress + "/host/" +
                                           address.Substring("https://".Length));
            }
        }
    }
}
