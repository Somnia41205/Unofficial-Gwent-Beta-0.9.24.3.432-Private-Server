using System;
using System.Collections;
using System.Collections.Generic;
using System.Net;
using System.Reflection;
using System.Threading;
using HarmonyLib;
using MelonLoader;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using RedTools;
using SocialFeatures.Controller;
using SocialFeatures.DataSource;
using SocialFeatures.Model;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>
    /// Chat with friends, in the place of GOG's. A message goes to our server, which passes it on with the answer to
    /// the friend's next poll (every two seconds) and forgets it. So there is no history, and it only reaches
    /// friends who are in the game; otherwise the sender is told.
    /// </summary>
    internal sealed class FriendChat : IChatProvider
    {
        private static FriendChat _current;
        private readonly Event<IncommingMessage> _onMessage = new Event<IncommingMessage>();

        public Event<IncommingMessage> OnMessage { get { return _onMessage; } }

        /// <summary>From the poll thread: { "from", "text" } for each new message.</summary>
        internal static void Heard(Dictionary<string, string> answer)
        {
            if (_current == null || !answer.ContainsKey("chat")) return;
            foreach (JToken message in JArray.Parse(answer["chat"]))
                _current.Show((ulong)message["from"], (ulong)message["from"], (string)message["text"]);
        }

        public void Initialize() { _current = this; }

        public void Uninitialize() { _current = null; }

        /// <summary>A room is a friend here, and needs no request.</summary>
        public void RequestPrivateRoom(PersonaInfo persona, Action<Room> roomRetrived, Action<Exception> onFailure)
        {
            roomRetrived(new Room { RoomID = persona.ServiceID });
        }

        public void RequestHistoricalMessages(Room room) { }

        public void SendMessage(Room room, ChatMessage message, Action<ChatMessageInfo> messageInfoCallback, Action<Exception> onFailure)
        {
            string body = JsonConvert.SerializeObject(new { username = DirectConnect.UserName, id = DirectConnect.UserId, code = DirectConnect.Code, to = room.RoomID.ToString(), text = message.Message });
            ThreadPool.QueueUserWorkItem(delegate (object state)
            {
                bool delivered = false;
                try
                {
                    using (WebClient web = new WebClient())
                    {
                        web.Encoding = System.Text.Encoding.UTF8;
                        delivered = JObject.Parse(web.UploadString(DirectConnect.WebAddress + "/chat", body)).Value<bool>("delivered");
                    }
                }
                catch (Exception e)
                {
                    MelonLogger.Warning("[FriendChat] could not send: " + e.Message);
                }
                Show(room.RoomID, ulong.Parse(DirectConnect.UserId), delivered ? message.Message : "(not delivered, your friend isn't in the game) " + message.Message);
            });
        }

        private void Show(ulong friend, ulong sender, string text)
        {
            MelonCoroutines.Start(OnMainThread(new IncommingMessage
            {
                message = new ChatMessage(text),
                info = new ChatMessageInfo { sender = new PersonaInfo(sender), room = new Room { RoomID = friend } }
            }));
        }

        private IEnumerator OnMainThread(IncommingMessage message)
        {
            yield return null;
            _onMessage.Invoke(message);
        }
    }

    [HarmonyPatch]
    internal static class UseFriendChat
    {
        private static MethodBase TargetMethod()    // the class is internal
        {
            return typeof(ServiceSocialFacade).Assembly.GetType("SocialFeatures.Controller.SafeChatProvider")
                .GetConstructors(BindingFlags.Instance | BindingFlags.NonPublic)[0];
        }

        private static void Prefix(ref IChatProvider unsafeProvider)
        {
            if (DirectConnect.Active) unsafeProvider = new FriendChat();
        }
    }
}
