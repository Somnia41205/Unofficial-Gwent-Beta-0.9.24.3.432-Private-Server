using System;

namespace GwentBetaRestorationMod.Network
{
    /// <summary>How well an opponent plays.</summary>
    internal sealed class SmartAILevel
    {
        internal int Tries = 200;      // positions looked at for one play
        internal int Guesses = 4;      // different guesses about hidden cards for the best plays
        internal int Finalists = 5;    // plays compared again under those guesses
        internal int Ahead;            // turns played on for each of those, by both sides
        internal int Replies = 5;      // plays tried on each of these turns
        internal float Thrift = 0.008f;// what a point costs that a card brings less than usual
        internal float Patience = 0.008f; // what playing the leader costs, for every other card in hand
        // the weaknesses of real people
        internal float Haste;          // how much they go for points now instead of the match: 0 to 1
        internal float Greed;          // how often they don't think of giving up a round, or of leaving it while far ahead
        internal float Slip;           // how much worse (in chance to win) a play may be and still get picked at times

        // skill, haste, greed, slip: measured, see tools/ai-lab
        private static readonly double[][] Steps = {
            new double[] { 0.00, 0.90, 0.60, 0.060 }, new double[] { 0.25, 0.60, 0.40, 0.040 }, new double[] { 0.50, 0.30, 0.20, 0.020 },
            new double[] { 0.75, 0.10, 0.05, 0.008 }, new double[] { 1.00, 0.00, 0.00, 0.000 } };

        /// <summary>From 0 (beginner) to 1 (as good as it gets).</summary>
        internal static SmartAILevel Of(double skill)
        {
            skill = Math.Max(0, Math.Min(1, skill));
            int at = 0;
            while (at < Steps.Length - 2 && skill > Steps[at + 1][0]) at++;
            double[] low = Steps[at], high = Steps[at + 1];
            double part = (skill - low[0]) / (high[0] - low[0]);
            bool strong = skill > 0.88;     // only the best look ahead to the end of the round
            return new SmartAILevel
            {
                Tries = strong ? 80 : 110 + (int)(90 * skill),
                Guesses = strong ? 5 : skill > 0.6 ? 4 : 2,
                Finalists = strong ? 3 : 5 + (int)(13 * (1 - skill)),
                Ahead = strong ? 20 : 0,
                Replies = 5,
                Haste = (float)(low[1] + part * (high[1] - low[1])),
                Greed = (float)(low[2] + part * (high[2] - low[2])),
                Slip = (float)(low[3] + part * (high[3] - low[3]))
            };
        }

        /// <summary>For a player of rank 0 to 21; people of the same rank differ a little.</summary>
        internal static SmartAILevel ForRank(int rank, Random random)
        {
            return Of(rank / 21.0 + (random.NextDouble() - 0.5) * 0.16);
        }
    }
}
