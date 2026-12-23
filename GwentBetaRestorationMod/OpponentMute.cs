using CrimsonUI;
using GwentVisuals;
using HarmonyLib;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>
    /// A click on the opponent's portrait mutes them, but the game switches off both portraits when one's own avatar
    /// has no taunts (Eithne for example). The opponent's always works now.
    /// </summary>
    [HarmonyPatch(typeof(BoardPlayerView), "HandleTauntLockChanged")]
    internal static class OpponentMute
    {
        private static void Postfix(bool ___m_IsLocalPlayer, ButtonControl ___m_AvatarButton)
        {
            if (!___m_IsLocalPlayer) ___m_AvatarButton.SetEnabled(true);
        }
    }
}
