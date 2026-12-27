using System;
using System.Collections.Generic;
using System.Reflection;
using GwentCore;
using GwentGameplay;
using GwentGameplay.AI;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>One answer to whatever the match is asking a player for.</summary>
    internal struct Move
    {
        internal enum Kind { Pass, Play, Target, Choice, Row, Mulligan, KeepHand }
        internal Kind What;
        internal ushort Card;
        internal int Template;
        internal CardPosition Position;
        internal LocationData Row;
    }

    /// <summary>
    /// Thinking for the stronger AI opponents. A match is copied, everything the player may not know is
    /// replaced by guesses, and plays are tried on the copies with the game's own rules, including every
    /// target and choice. The resulting positions are rated by <see cref="SmartAIJudge"/> (chance to win).
    /// </summary>
    internal static class SmartAI
    {
        /// <summary>Stands in for both players on a copy: it only waits for answers.</summary>
        private sealed class Puppet : Player
        {
            internal Puppet(PlayerManager manager, EPlayerId id) : base(manager, id) { }
            public override bool IsAI() { return true; }
            public override Player Clone(GameController controller)
            {
                Puppet copy = new Puppet(controller.PlayerManager, Id);
                copy.Copy(this, controller);
                return copy;
            }
        }

        private delegate void Reindex(Location location);
        private static readonly Reindex UpdateIndexes = (Reindex)Delegate.CreateDelegate(typeof(Reindex),
            typeof(Location).GetMethod("UpdateIndexes", BindingFlags.Instance | BindingFlags.NonPublic));

        private static readonly PropertyInfo[] EffectOf = {
            typeof(ARequestTargetsAction).GetProperty("AbilityInstance"), typeof(RequestCardChoicesAction).GetProperty("AbilityInstance"),
            typeof(RequestMulliganAction).GetProperty("AbilityInstance") };

        private static readonly PropertyInfo[] Powers = {
            typeof(CardPower).GetProperty("BasePower"), typeof(CardPower).GetProperty("PermanentPower"),
            typeof(CardPower).GetProperty("CurrentPower"), typeof(CardPower).GetProperty("CurrentArmor") };

        // ---- copies ------------------------------------------------------------------------------

        internal static GameController Copy(GameController source)
        {
            GameController copy = source.Clone();
            if (source.IsMainController) SmartAISpeed.OwnPool(copy);
            copy.CanAdvanceState = true;    // off in the real match while cards are still moving on the screen
            Player[] players = copy.PlayerManager.Players;
            for (int i = 0; i < players.Length; i++)
            {
                if (players[i] is Puppet) continue;
                Puppet puppet = new Puppet(copy.PlayerManager, players[i].Id);
                puppet.Copy(source.PlayerManager.Players[i], copy);
                puppet.Restrictions.Copy(source.PlayerManager.Players[i].Restrictions, copy);
                players[i] = puppet;
            }
            // the game loses two things about open requests: which effect waits for them, and rows to choose from
            List<ARequestAction> from = source.RequestManager.Requests, to = copy.RequestManager.Requests;
            for (int i = 0; i < from.Count && i < to.Count; i++)
            {
                for (int k = 0; k < EffectOf.Length; k++)
                {
                    if (!EffectOf[k].DeclaringType.IsInstanceOfType(from[i])) continue;
                    AbilityInstance effect = (AbilityInstance)EffectOf[k].GetValue(from[i], null);
                    EffectOf[k].SetValue(to[i], effect == null ? null : copy.AbilityManager.Find(effect.Id), null);
                }
                RequestLocationTargetsAction rows = from[i] as RequestLocationTargetsAction, target = to[i] as RequestLocationTargetsAction;
                if (rows == null || target == null || target.ValidTargets.Count > 0) continue;
                BoardManager board = copy.CardManager.BoardManager;
                foreach (Location row in rows.ValidTargets) target.ValidTargets.Add(board.GetLocation(row.PlayerId, row.Loc));
                foreach (Location row in rows.SelectedTargets) target.SelectedTargets.Add(board.GetLocation(row.PlayerId, row.Loc));
            }
            return copy;
        }

        /// <summary>Replaces what <paramref name="me"/> cannot know: luck, deck order, the opponent's cards.</summary>
        internal static void Guess(GameController game, EPlayerId me, Random random)
        {
            game.RandomGenerator.Copy(new MersenneTwisterRandom(random.Next()));
            CardManager cards = game.CardManager;
            Location deck = cards.BoardManager.GetLocation(me, ELocation.Deck);
            deck.Cards.Sort((x, y) => x.Id.CompareTo(y.Id));    // so that not even the shuffling depends on the real order
            for (int i = deck.Cards.Count - 1; i > 0; i--)
            {
                int j = random.Next(i + 1);
                Card card = deck.Cards[i]; deck.Cards[i] = deck.Cards[j]; deck.Cards[j] = card;
            }
            UpdateIndexes(deck);

            Player opponent = game.PlayerManager.GetOpponentPlayer(me);
            List<Card> hidden = new List<Card>();
            List<int> seen = new List<int>();
            foreach (Card card in cards.AllCards)
            {
                if (card == null || card.Template == null) continue;
                bool his = card.GetPlayerId() == opponent.Id;
                ELocation at = card.GetLocationId();
                if (his && (at == ELocation.Hand || at == ELocation.Deck) && card.Visibility != ECardVisibility.Both) hidden.Add(card);
                else if (his && at != ELocation.Invalid && card.Visibility == ECardVisibility.Both) seen.Add(card.Template.Id);
            }
            int leader = 0;
            Location leaders = cards.BoardManager.GetLocation(opponent.Id, ELocation.Leader);
            if (leaders != null && leaders.Cards.Count > 0) leader = leaders.Cards[0].Template.Id;
            List<int> guess = SmartAIArena.Is(game, me) ? SmartAIArena.Guess(seen, hidden.Count, random)
                                                        : SmartAIDecks.Guess(game, opponent.FactionId, leader, seen, hidden.Count, random);
            for (int i = 0; i < hidden.Count && i < guess.Count; i++)
            {
                CardTemplate template = GameSharedData.Instance.GetSharedRuntimeTemplate(guess[i]).Template;
                // Special cards have no power, and the game would kill them if it was reset to that.
                if (hidden[i].Template.Id != guess[i])
                    hidden[i].SetDefinition(cards, new CardDefinition(guess[i], false),
                        template.Type == ECardType.Event ? EResetMode.All & ~EResetMode.TemplatePower : EResetMode.All);
                // nothing of the real card may shine through, a boost for example
                CardPower power = hidden[i].Data.Power;
                foreach (PropertyInfo value in Powers)
                    value.SetValue(power, value.Name == "PermanentPower" ? 0 : value.Name == "CurrentArmor" ? template.Armor : template.Power, null);
            }
        }

        private const int MostSteps = 4000;

        /// <summary>What GameController.Update does for a copy, but some cards can keep each other going for
        /// ever, and the game's own loop would never come back from that.</summary>
        private static void Update(GameController game)
        {
            game.TimeManager.Update();
            game.StateMachine.Update();
            game.PlayerManager.Update();
            for (int i = 0; !game.IsLogicPaused && game.Step(); i++)
                if (i > MostSteps) throw new Exception("endless effect");
        }

        /// <summary>Runs a copy until somebody has to answer something; null when the match is over.</summary>
        internal static ARequestAction Run(GameController game, EPlayerId first = 0)
        {
            for (int i = 0; i < 400; i++)
            {
                if (game.GameEnded || game.RoundManager.HasWinner()) return null;
                Update(game);
                if (game.ActionManager.HasActions) continue;
                ARequestAction request = Open(game, first);
                if (request != null) return request;
            }
            throw new Exception("the copied match does not continue: " + (EGameStateId)game.StateMachine.GetCurrentStateID());
        }

        /// <summary>The newest unanswered request. Both players have one while they exchange cards; then it is
        /// the one of player <paramref name="first"/>.</summary>
        internal static ARequestAction Open(GameController game, EPlayerId first = 0)
        {
            ARequestAction found = null;
            foreach (ARequestAction request in game.RequestManager.Requests)
            {
                if (request.TargetPlayer != request.PlayerId || request.IsFulfilled() || !IsQuestion(request)) continue;
                if (found == null || (found.PlayerId != first && request.PlayerId == first && request is RequestMulliganAction)) found = request;
            }
            return found;
        }

        /// <summary>Others only make the match wait, for an animation for example.</summary>
        private static bool IsQuestion(ARequestAction request)
        {
            return request is RequestPlayCardAction || request is ARequestTargetsAction || request is RequestCardChoicesAction || request is RequestMulliganAction;
        }

        internal static bool IsNewTurn(ARequestAction request)
        {
            RequestPlayCardAction play = request as RequestPlayCardAction;
            return play != null && play.RequesterId == 0 && play.CardIdToPlay == 0;
        }

        // ---- answers -----------------------------------------------------------------------------

        /// <summary>The cards this player already swapped in this mulligan. (The game's own list of them is lost on copies.)</summary>
        internal static List<int> SwappedBefore(RequestMulliganAction request)
        {
            List<int> cards = new List<int>();
            foreach (Card card in (List<Card>)Outgoing.GetValue(request)) cards.Add(card.Template.Id);
            return cards;
        }

        private static readonly FieldInfo Outgoing = typeof(RequestMulliganAction).GetField("m_OutgoingCards", BindingFlags.Instance | BindingFlags.NonPublic);

        internal static List<Move> Options(GameController game, ARequestAction request)
        {
            List<Move> moves = new List<Move>();
            Player player = game.PlayerManager.GetPlayer(request.PlayerId);
            BoardManager board = game.CardManager.BoardManager;
            RequestPlayCardAction play = request as RequestPlayCardAction;
            if (play != null)
            {
                if (play.CardIdToPlay != 0) { AddPositions(moves, board, game.CardManager.GetCard(play.CardIdToPlay)); return moves; }
                List<Card> hand = player.GetPlayableCardsFromHand(true, null);
                List<string> known = new List<string>();
                foreach (Card card in hand)
                {
                    if (!card.Data.CanBePlayed) continue;
                    string same = Twin(card);
                    if (known.Contains(same)) continue;
                    known.Add(same);
                    AddPositions(moves, board, card);
                }
                moves.Add(new Move { What = Move.Kind.Pass });
                return moves;
            }
            RequestCardTargetsAction targets = request as RequestCardTargetsAction;
            if (targets != null)
            {
                foreach (ushort id in targets.ValidTargets)
                    if (!targets.SelectedTargets.Contains(id))
                        moves.Add(new Move { What = Move.Kind.Target, Card = id, Template = game.CardManager.GetCard(id).Template.Id });
                return moves;
            }
            RequestCardChoicesAction choices = request as RequestCardChoicesAction;
            if (choices != null)
            {
                List<string> known = new List<string>();
                foreach (Card card in choices.ValidChoices)
                {
                    if (card == null || choices.SelectedChoices.Contains(card.Id)) continue;
                    string same = Twin(card) + (byte)card.GetPlayerId();
                    if (known.Contains(same)) continue;
                    known.Add(same);
                    moves.Add(new Move { What = Move.Kind.Choice, Card = card.Id, Template = card.Template.Id });
                }
                return moves;
            }
            RequestLocationTargetsAction rows = request as RequestLocationTargetsAction;
            if (rows != null)
            {
                foreach (Location row in rows.ValidTargets)
                    if (!rows.SelectedTargets.Contains(row)) moves.Add(new Move { What = Move.Kind.Row, Row = row.GetLocationData() });
                return moves;
            }
            if (request is RequestMulliganAction)
            {
                moves.Add(new Move { What = Move.Kind.KeepHand });
                foreach (Card card in player.GetMulliganableCards())
                    moves.Add(new Move { What = Move.Kind.Mulligan, Card = card.Id, Template = card.Template.Id });
            }
            return moves;
        }

        private static string Twin(Card card)
        {
            return card.Template.Id + "/" + card.Power + "/" + card.Armor + "/" + (int)card.Data.Tokens.Tokens;
        }

        /// <summary>Both ends and the middle of every row: enough for effects on neighbours without trying ten places.</summary>
        private static void AddPositions(List<Move> moves, BoardManager board, Card card)
        {
            List<CardPosition> all = new List<CardPosition>();
            board.GetAvailablePositions(all, card);
            for (int i = 0; i < all.Count; i++)
            {
                int row = 0, place = 0;
                for (int j = 0; j < all.Count; j++)
                    if (all[j].PlayerId == all[i].PlayerId && all[j].Location == all[i].Location) { if (j < i) place++; row++; }
                if (place == row - 1 || (row > 2 && (place == 0 || place == row / 2)))
                    moves.Add(new Move { What = Move.Kind.Play, Card = card.Id, Template = card.Template.Id, Position = all[i] });
            }
        }

        /// <summary>Gives the answer, on a copy or in the real match.</summary>
        internal static void Answer(Player player, ARequestAction request, Move move)
        {
            CardManager cards = player.PlayerManager.GameController.CardManager;
            switch (move.What)
            {
                case Move.Kind.Pass: player.AskPass(); break;
                case Move.Kind.Play: player.AskPlayCard(move.Card, move.Position); break;
                case Move.Kind.Target: player.AskSelectTargetCard((RequestCardTargetsAction)request, cards.GetCard(move.Card), true); break;
                case Move.Kind.Choice:
                    RequestCardChoicesAction choices = (RequestCardChoicesAction)request;
                    player.AskSelectChoice(choices, choices.GetChoiceFromId(move.Card), true); break;
                case Move.Kind.Row: player.AskSelectTargetLocation((RequestLocationTargetsAction)request, cards.BoardManager.GetLocation(move.Row), true); break;
                case Move.Kind.Mulligan: player.AskMulliganCard(move.Card); break;
                case Move.Kind.KeepHand: player.AskFinishMulligan(); break;
            }
        }

        /// <summary>The opponent has passed and we are ahead: passing wins the round, every further card would be a waste.</summary>
        internal static bool HasWonRound(Player player)
        {
            return player.OpponentPlayer.HasPassed && player.CurrentScore > player.OpponentScore;
        }

        /// <summary>Nothing left to choose from: tell the game to go on.</summary>
        internal static void Skip(Player player, ARequestAction request)
        {
            if (request is ARequestTargetsAction) player.AskFinishTargetSelection((ARequestTargetsAction)request);
            else if (request is RequestCardChoicesAction) player.AskFinishChoiceSelection((RequestCardChoicesAction)request);
            else if (request is RequestMulliganAction) player.AskFinishMulligan();
            else player.AskPass();
        }
    }
}
