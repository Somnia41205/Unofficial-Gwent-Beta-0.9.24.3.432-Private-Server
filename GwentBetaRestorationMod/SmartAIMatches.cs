using System;
using System.IO;
using System.Reflection;
using GwentGameplay.AI;
using HarmonyLib;
using MelonLoader;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>Puts the stronger AI into the next match against the computer. Without it the game's own AI plays.</summary>
    internal static class SmartAIMatches
    {
        private static readonly FieldInfo Module = AccessTools.Field(typeof(AIPlayer), "m_CurrentAIModule");
        private static SmartAILevel _next;
        private static float _chatty;
        private static bool _friendly, _arena;
        private static bool _room;

        internal static void Apply(HarmonyLib.Harmony harmony)
        {
            SmartAISpeed.Apply(harmony);
            SmartAIPlayer.Log = MelonLogger.Warning;
            harmony.Patch(AccessTools.Method(typeof(AIPlayer), "InitialiseAIModule"), postfix: new HarmonyMethod(typeof(SmartAIMatches), nameof(Created)));
        }

        /// <summary>The next AI opponent plays like this; null leaves it to the game. The Arena's decks have a judge of their own.</summary>
        internal static void SetNext(SmartAILevel level, float chatty, bool friendly, bool arena = false)
        {
            _next = level; _chatty = chatty; _friendly = friendly; _arena = arena;
        }

        /// <summary>
        /// Every time the game's memory is full it is cleaned up, and the picture stands still for a moment.
        /// Thinking uses a lot of it. So while the match loads, the memory is made larger once: it is never given
        /// back, and clean-ups become rare.
        /// </summary>
        private static void MakeRoom()
        {
            if (_room) return;
            _room = true;
            byte[][] blocks = new byte[512 * 64][];     // 512 MB
            for (int i = 0; i < blocks.Length; i++) blocks[i] = new byte[16 * 1024 - 64];
        }

        private static void Created(AIPlayer __instance)
        {
            if (_next == null || __instance.CurrentGameController == null || !__instance.CurrentGameController.IsMainController) return;
            SmartAILevel level = _next;
            _next = null;
            try
            {
                SmartAIJudge judge;     // one per match: an old match may still be thinking
                using (MemoryStream stream = new MemoryStream(Convert.FromBase64String(_arena ? SmartAIArenaWeights.Data : SmartAIWeights.Data))) judge = new SmartAIJudge(stream);
                SmartAIPlayer player = new SmartAIPlayer(level, judge, Environment.TickCount, _chatty, _friendly);
                player.Initialise(__instance);
                ((IAIModule)Module.GetValue(__instance)).CleanUp();
                Module.SetValue(__instance, player);
                MakeRoom();
                MelonLogger.Msg("[SmartAI] plays this match: " + level.Tries + " tries, " + level.Ahead + " turns ahead, slip " + level.Slip.ToString("0.000") + ", haste " + level.Haste.ToString("0.00") + ", greed " + level.Greed.ToString("0.00") + ".");
            }
            catch (Exception e) { MelonLogger.Warning("[SmartAI] not used for this match: " + e); }
        }
    }
}
