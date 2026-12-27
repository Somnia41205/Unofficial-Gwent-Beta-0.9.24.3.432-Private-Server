using System;
using System.Collections.Generic;
using System.Threading;
using GwentGameplay;
using GwentGameplay.AI;
using GwentGameplay.Vanity.Taunts;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>
    /// Lets <see cref="SmartAISearch"/> play a real match in place of the game's own AI. It thinks in the
    /// background while the game goes on drawing, and takes its time like a person would.
    /// </summary>
    internal sealed class SmartAIPlayer : IAIModule
    {
        private const int LongestThought = 7000;        // ms
        private const int MostTaunts = 3;

        internal static Action<string> Log = delegate { };
        internal static Action<SmartAISearch, GameController> Watch;    // lab only
        internal static Action Started;                                 // lab only
        internal static bool Hurry;                                     // lab only: no pauses

        private readonly SmartAILevel _level;
        private readonly SmartAIJudge _judge;
        private readonly Random _random;
        private readonly float _chatty;
        private readonly bool _friendly;
        private readonly bool _quits;       // some people leave when all is lost, most play it out
        private AIPlayer _player;

        private bool _mayAnswer;            // the game's own short wait before an answer is over
        private int _answerAt;              // ... and so is ours
        private int _asked;                 // the request being thought about
        private int _startedAt;
        private int _answers;
        private volatile bool _thinking, _decided;
        private Move _move;
        private bool _shown;                // the chosen card is lifted for a moment before it is played
        private Exception _failure;
        private SmartAISearch _search;

        private int _taunts, _lead, _turnsSinceTaunt = 9;

        internal SmartAIPlayer(SmartAILevel level, SmartAIJudge judge, int seed, float chatty, bool friendly)
        {
            _level = level; _judge = judge; _random = new Random(seed); _chatty = chatty; _friendly = friendly;
            _quits = _random.Next(5) == 0;
        }

        private static int Now { get { return Environment.TickCount; } }

        public void Initialise(AIPlayer player) { _player = player; }
        public void OnTurnStart() { Talk(); }
        public void OnTurnEnd() { _mayAnswer = false; _decided = false; _lead = Lead(); }
        public void PrepareForInitialPlayCardRequest() { _mayAnswer = false; }

        public void DoPlayCardRequest(RequestPlayCardAction request)
        {
            // mostly quick, now and then a longer look
            double pause = _random.NextDouble();
            Allow(SmartAI.IsNewTurn(request) ? (int)(pause * pause * 3500) : 0);
        }

        public void DoMulliganRequest(RequestMulliganAction request) { Allow(_random.Next(400, 1800)); }
        public void DoCardTargetsRequest(RequestCardTargetsAction request) { Allow(_random.Next(0, 700)); }
        public void DoCardChoicesRequest(RequestCardChoicesAction request) { Allow(_random.Next(300, 1500)); }
        public void DoLocationTargetsRequest(RequestLocationTargetsAction request) { Allow(_random.Next(0, 700)); }

        private void Allow(int pause)
        {
            _mayAnswer = true; _answers = 0;
            _answerAt = Now + (Hurry ? 0 : pause);
        }

        public void CleanUp()
        {
            _mayAnswer = false;
            if (_search != null) _search.Stop = true;
        }

        public void Update()
        {
            if (_thinking)
            {
                if (!Hurry && Now - _startedAt > LongestThought) _search.Stop = true;
                return;
            }
            GameController game = _player.CurrentGameController;
            if (game == null) return;
            ARequestAction request = Waiting(game);
            if (request == null) return;
            if (_decided && _asked != request.Id) _decided = false;     // the match went on in the meantime
            if (!_decided) { _asked = request.Id; _shown = false; Begin(game); return; }
            if (!_mayAnswer || Now - _answerAt < 0) return;
            if (_failure == null && _move.What == Move.Kind.Play && SmartAI.IsNewTurn(request) && !_shown && !Hurry)
            {
                _shown = true;
                _answerAt = Now + _random.Next(350, 900);
                _player.PlayerInteractionSystem.UnselectCards(0f);
                _player.PlayerInteractionSystem.SetCardToHighlight(game.CardManager.GetCard(_move.Card), 0f);
                return;
            }
            Give(game, request);
        }

        private void Give(GameController game, ARequestAction request)
        {
            _decided = false;
            _answers++;
            if (_failure != null) { Log("AI player: " + _failure); _failure = null; Improvise(game, request); return; }
            if (_answers > 12) { SmartAI.Skip(_player, request); _mayAnswer = false; return; }
            if (_quits && _search.Outlook < 0.015f && SmartAI.IsNewTurn(request) && LosesAll(game)) { _mayAnswer = false; _player.AskForfeit(); return; }
            // a request for several targets stays open and is looked at again after each answer
            if (_move.What == Move.Kind.Play || _move.What == Move.Kind.Pass || _move.What == Move.Kind.KeepHand) _mayAnswer = false;
            if (_shown) { _shown = false; _player.PlayerInteractionSystem.UnselectCards(0f); }
            SmartAI.Answer(_player, request, _move);
        }

        /// <summary>Is this the round that decides the match against us?</summary>
        private bool LosesAll(GameController game)
        {
            return _player.OpponentPlayer.Crowns > 0 && _player.CurrentScore < _player.OpponentScore;
        }

        /// <summary>The request to answer now, or null while the match is still busy.</summary>
        private ARequestAction Waiting(GameController game)
        {
            if (game.ActionManager.HasActions || game.IsLogicPaused) return null;
            AbilityInstance effect = game.AbilityManager.CurrentInstance;
            if (effect != null && !effect.IsPaused) return null;
            ARequestAction request = SmartAI.Open(game, _player.Id);
            return request != null && request.PlayerId == _player.Id ? request : null;
        }

        private void Begin(GameController game)
        {
            GameController copy = SmartAI.Copy(game); // on the game's own thread: nothing moves meanwhile
            _thinking = true;
            _startedAt = Now;
            _search = new SmartAISearch(_player.Id, _level, _judge.Rate, _judge.Usual, _judge.Swapped, _random);
            ThreadPool.QueueUserWorkItem(delegate
            {
                try { if (Started != null) Started(); _move = _search.Think(copy); if (Watch != null) Watch(_search, copy); }
                catch (Exception e) { _failure = e; }
                finally
                {
                    if (Now - _startedAt > LongestThought) Log("AI player: a decision took " + (Now - _startedAt) + " ms (" + _search.Looked + " positions).");
                    try { copy.Dispose(); } catch (Exception) { }
                    _decided = true; _thinking = false;
                }
            });
        }

        /// <summary>If thinking failed: anything allowed, so that the match goes on.</summary>
        private void Improvise(GameController game, ARequestAction request)
        {
            List<Move> options = SmartAI.Options(game, request);
            if (options.Count == 0 || _answers > 3 || SmartAI.IsNewTurn(request) && SmartAI.HasWonRound(_player)) SmartAI.Skip(_player, request);
            else SmartAI.Answer(_player, request, options[_random.Next(options.Count)]);
        }

        // ---- taunts ----------------------------------------------------------------------

        private int Lead() { return _player.CurrentScore - _player.OpponentScore; }

        /// <summary>At the start of a turn: a comment on what the opponent just did, seldom.</summary>
        private void Talk()
        {
            _turnsSinceTaunt++;
            GameController game = _player.CurrentGameController;
            if (_chatty <= 0 || _taunts >= MostTaunts || _turnsSinceTaunt < 4 || !game.IsMainController) return;
            RoundInfo round = game.RoundManager.CurrentRound;
            if (round == null) return;
            int swing = _lead - Lead(), lead = Lead();
            bool passed = _player.OpponentPlayer.HasPassed;
            ETauntCategoryType what; double chance;     // only the six that are on a player's wheel
            if (round.Id == 1 && round.TurnIndex <= 2) { what = ETauntCategoryType.Preempt1; chance = 0.35; }
            else if (swing >= 20) { what = _friendly ? ETauntCategoryType.WellPlayed : ETauntCategoryType.Curses; chance = 0.5; }
            else if (swing <= -4) { what = _friendly ? ETauntCategoryType.Thanks : ETauntCategoryType.Mistake; chance = 0.3; }
            else if (passed && lead > 0) { what = ETauntCategoryType.Thanks; chance = 0.3; }
            else if (lead >= 25) { what = ETauntCategoryType.Threat; chance = _friendly ? 0.05 : 0.25; }
            else return;
            if (_random.NextDouble() > chance * _chatty * 1.5) return;
            _taunts++; _turnsSinceTaunt = 0;
            _player.AskTaunt(new TauntNotificationData { CategoryType = what, TauntingPlayerId = _player.Id });
        }
    }
}
