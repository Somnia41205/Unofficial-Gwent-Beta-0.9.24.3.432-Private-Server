using System;
using System.Collections.Generic;
using System.Reflection;
using System.Reflection.Emit;
using System.Runtime.Serialization;
using GwentGameplay;
using HarmonyLib;
using RedTools;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>
    /// Copies of a match do some work that only matters for the real one: texts of all actions for the network,
    /// checksums against cheating, and pictures of all played cards for the history on screen. They also build
    /// every card anew. Without that, imagining plays is several times cheaper and leaves far less memory to
    /// clean up, which is what makes the picture stutter. The real match is left alone.
    /// </summary>
    internal static class SmartAISpeed
    {
        private static readonly FieldInfo Pool = AccessTools.Field(typeof(ActionManager), "m_ActionPool");

        internal static void Apply(HarmonyLib.Harmony harmony)
        {
            Skip(harmony, AccessTools.Method(typeof(ActionManager), "TrySendAction"), nameof(NoSending));
            Skip(harmony, AccessTools.Method(typeof(AStateHasher), "ComputeStateHash"), nameof(NoChecksum));
            Skip(harmony, AccessTools.Method(typeof(PlayerStateHasher), "Copy"), nameof(NoChecksumCopy));
            Skip(harmony, AccessTools.Method(typeof(CardPlayedHistoryEntry), "Clone"), nameof(PlainEntry));
            Skip(harmony, AccessTools.Method(typeof(CardPlayedHistoryEntry), "SetupClonedCard"), nameof(NoPicture));
            Skip(harmony, AccessTools.Method(typeof(Card), "Clone"), nameof(LightClone));
            Skip(harmony, AccessTools.Method(typeof(Card), "Dispose"), nameof(Donate));
        }

        private static void Skip(HarmonyLib.Harmony harmony, MethodBase method, string prefix)
        {
            harmony.Patch(method, prefix: new HarmonyMethod(typeof(SmartAISpeed), prefix));
        }

        private static bool NoSending(ActionManager __instance, ref bool __result)
        {
            if (__instance.GameController.IsMainController) return true;
            __result = false;
            return false;
        }

        private static bool NoChecksum(GameController gameController) { return gameController.IsMainController; }

        private static bool NoChecksumCopy(PlayerStateHasher __instance, AStateHasher other, GameController controller)
        {
            if (controller.IsMainController) return true;
            __instance.Init(((PlayerStateHasher)other).PlayerId);
            return false;
        }

        // ---- the history: only what cards can ask for ---------------------------------------------

        private static bool PlainEntry(CardPlayedHistoryEntry __instance, GameController controller, ref AHistoryEntry __result)
        {
            if (controller.IsMainController) return true;
            CardPlayedHistoryEntry copy = (CardPlayedHistoryEntry)FormatterServices.GetUninitializedObject(typeof(CardPlayedHistoryEntry));
            copy.PlayerID = __instance.PlayerID;
            copy.OriginalCard = controller.CardManager.GetCard(__instance.OriginalCard.Id);
            copy.From = __instance.From;
            copy.To = __instance.To;
            __result = copy;
            return false;
        }

        private static bool NoPicture(Card card) { return card.CardManager == null || card.GameController.IsMainController; }

        // ---- the events of cards are used again ---------------------------------------------------
        // Seven objects with lists per card, 50 cards per copy, and almost none of them is ever used. The cards
        // themselves have to be new: effects may still look at one from a copy that is gone.

        private static readonly FieldInfo[] Events = {
            AccessTools.Field(typeof(Card), "OnMoved"), AccessTools.Field(typeof(Card), "OnCanBePlayedChanged"),
            AccessTools.Field(typeof(Card), "OnVisibilityChanged"), AccessTools.Field(typeof(Card), "OnPowerChanged"),
            AccessTools.Field(typeof(Card), "OnTokensChanged"), AccessTools.Field(typeof(Card), "OnDefinitionChanged"),
            AccessTools.Field(typeof(Card), "OnTimerChanged") };

        private delegate void Mover(Card from, Card to);
        private delegate void Setter<T>(Card card, T value);

        private static readonly Mover HandOver = MakeMover();
        private static readonly Setter<CardManager> SetManager = Set<CardManager>("CardManager");
        private static readonly Setter<RuntimeCardTemplate> SetTemplate = Set<RuntimeCardTemplate>("RuntimeTemplate");
        private static readonly Setter<CardData> SetData = Set<CardData>("Data");
        private static readonly Stack<Card> Donors = new Stack<Card>();
        private const int MostDonors = 3000;

        private static Setter<T> Set<T>(string property)
        {
            return (Setter<T>)Delegate.CreateDelegate(typeof(Setter<T>), AccessTools.PropertySetter(typeof(Card), property));
        }

        /// <summary>Moves OnMoved and so on from one card to another; the fields are read-only. Nothing may stay
        /// behind: thrown away matches would hang together through their events and never be freed.</summary>
        private static Mover MakeMover()
        {
            DynamicMethod method = new DynamicMethod("HandOverEvents", typeof(void), new Type[] { typeof(Card), typeof(Card) }, typeof(Card), true);
            ILGenerator code = method.GetILGenerator();
            foreach (FieldInfo field in Events)
            {
                code.Emit(OpCodes.Ldarg_1);
                code.Emit(OpCodes.Ldarg_0);
                code.Emit(OpCodes.Ldfld, field);
                code.Emit(OpCodes.Stfld, field);
                code.Emit(OpCodes.Ldarg_0);
                code.Emit(OpCodes.Ldnull);
                code.Emit(OpCodes.Stfld, field);
            }
            code.Emit(OpCodes.Ret);
            return (Mover)method.CreateDelegate(typeof(Mover));
        }

        private static readonly Action<ABattleEvent, GameController> SetGame = (Action<ABattleEvent, GameController>)
            Delegate.CreateDelegate(typeof(Action<ABattleEvent, GameController>), AccessTools.PropertySetter(typeof(ABattleEvent), "GameController"));
        private static readonly Action<BaseEvent> Clear = MakeClear();

        /// <summary>Empties all lists of an event. Its own RemoveAllListeners only makes a note for the next time it
        /// is triggered, and those notes would pile up.</summary>
        private static Action<BaseEvent> MakeClear()
        {
            Type list = typeof(List<KeyValuePair<object, int>>);
            DynamicMethod method = new DynamicMethod("ClearEvent", typeof(void), new Type[] { typeof(BaseEvent) }, typeof(BaseEvent), true);
            ILGenerator code = method.GetILGenerator();
            foreach (FieldInfo field in typeof(BaseEvent).GetFields(BindingFlags.Instance | BindingFlags.NonPublic))
            {
                if (field.FieldType != list) continue;
                Label next = code.DefineLabel();
                code.Emit(OpCodes.Ldarg_0);
                code.Emit(OpCodes.Ldfld, field);
                code.Emit(OpCodes.Brfalse, next);
                code.Emit(OpCodes.Ldarg_0);
                code.Emit(OpCodes.Ldfld, field);
                code.Emit(OpCodes.Callvirt, list.GetMethod("Clear"));
                code.MarkLabel(next);
            }
            code.Emit(OpCodes.Ret);
            return (Action<BaseEvent>)method.CreateDelegate(typeof(Action<BaseEvent>));
        }

        private static bool LightClone(Card __instance, GameController controller, ref Card __result)
        {
            if (controller.IsMainController) return true;
            Card donor;
            lock (Donors)
            {
                if (Donors.Count == 0) return true;
                donor = Donors.Pop();
            }
            Card card = (Card)FormatterServices.GetUninitializedObject(typeof(Card));
            HandOver(donor, card);
            SetManager(card, controller.CardManager);
            SetTemplate(card, controller.CardManager.CardTemplates[__instance.Definition.TemplateId]);
            SetData(card, new CardData(card));
            card.Copy(__instance, controller);
            __result = card;
            return false;
        }

        private static bool Donate(Card __instance)
        {
            if (__instance.CardManager == null || __instance.GameController == null || __instance.GameController.IsMainController) return true;
            SetManager(__instance, null);
            if (__instance.OnMoved == null) return false;
            Clear(__instance.OnMoved.CoreEvent); Clear(__instance.OnCanBePlayedChanged.CoreEvent); Clear(__instance.OnVisibilityChanged.CoreEvent);
            Clear(__instance.OnPowerChanged.CoreEvent); Clear(__instance.OnTokensChanged.CoreEvent); Clear(__instance.OnDefinitionChanged.CoreEvent);
            Clear(__instance.OnTimerChanged.CoreEvent);
            SetGame(__instance.OnMoved, null); SetGame(__instance.OnCanBePlayedChanged, null); SetGame(__instance.OnVisibilityChanged, null);
            SetGame(__instance.OnPowerChanged, null); SetGame(__instance.OnTokensChanged, null); SetGame(__instance.OnDefinitionChanged, null);
            SetGame(__instance.OnTimerChanged, null);
            lock (Donors)
            {
                if (Donors.Count >= MostDonors) return false;
                // the old card may be kept somewhere, so what is stored is an empty one that only carries the events
                Card carrier = (Card)FormatterServices.GetUninitializedObject(typeof(Card));
                HandOver(__instance, carrier);
                Donors.Push(carrier);
            }
            return false;
        }

        /// <summary>A copy shares the original's stock of used action objects, and the real match goes on in
        /// another thread. So the first copy gets a stock of its own; copies of copies may share that.</summary>
        internal static void OwnPool(GameController copy)
        {
            Pool.SetValue(copy.ActionManager, Activator.CreateInstance(Pool.FieldType));
        }
    }
}
