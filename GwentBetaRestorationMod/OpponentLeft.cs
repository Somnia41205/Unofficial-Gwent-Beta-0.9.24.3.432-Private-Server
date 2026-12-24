using GwentGameplay;
using HarmonyLib;
using RedNetwork;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>
    /// Whoever loses the connection for good has lost, at once. The game gets that wrong in three cases. In the middle
    /// of a card, the end of the match would wait for the player's choice. And CDPR's server was the referee of every
    /// match, but here it is the game of player 1. When exactly this player is gone, the other game waits for a decision,
    /// and player 1's own calls it a draw.
    /// </summary>
    internal static class OpponentLeft
    {
        /// <summary>This game has become the referee; until it has reported the result.</summary>
        internal static bool RefereeIsGone;

        [HarmonyPatch(typeof(OnlineNetworkConnector), "PlayerDisconnectedHandler")]
        private static class TheOtherOne
        {
            private static bool Prefix(OnlineNetworkConnector __instance, ref bool ___m_IsInValidState)
            {
                GameController game = __instance.GameInstance.GameController;
                if (!game.IsSet || game.GameEnded) return true;
                if (!game.HasAuthority)
                {
                    RefereeIsGone = true;
                    ___m_IsInValidState = false;    // like the game itself when its server is gone
                }
                End(__instance, game, game.PlayerManager.LocalPlayerId);
                return false;
            }
        }

        /// <summary>This game has stopped trying to reconnect.</summary>
        [HarmonyPatch(typeof(OnlineNetworkConnector), "GameDisruptedHandler")]
        private static class ThisOne
        {
            private static bool Prefix(OnlineNetworkConnector __instance)
            {
                GameController game = __instance.GameInstance.GameController;
                if (!game.HasAuthority || !game.IsSet || game.GameEnded) return true;
                End(__instance, game, game.PlayerManager.OpponentPlayerId);
                return false;
            }
        }

        private static void End(OnlineNetworkConnector network, GameController game, EPlayerId winner)
        {
            game.PopPause(network, EPauseType.Logic | EPauseType.Timers);
            game.ActionManager.ApplyAction(game.ActionManager.CreateAction<EndGameAction>().Init(winner, EEndGameReason.PlayerDisconnected));
        }
    }
}
