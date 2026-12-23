"""The Arena's rules: a deck out of random cards, then matches until 9 wins or 3 losses.
The rewards are in rewards.json. No state in here; a player's run is in their data,
handled in server.py.

Where the rules come from: the quest and its goals are in the original data. The game's
wiki says 26 cards, each out of four of one colour, then a leader out of three, and no
card-advantage spies. How often golds, silvers and bronzes come is what players reported
in March 2018. The share of premium cards is from CDPR's own test code in the client.
"""
import random

QUEST = 1000000         # the client knows the Arena by this quest
WINS, LOSSES = 9, 3
CARDS, CHOICES, LEADERS = 26, 4, 3

LEADER, BRONZE, SILVER, GOLD = 1, 2, 4, 8       # <Tier> in the card data
COLOURS = {GOLD: 7, SILVER: 9, BRONZE: 10}      # of 26 cards, on average
PREMIUM = 0.25
SPIES = {122203, 132204, 142203, 152214, 162210}    # Thaler, Frightener, Yaevinn, Udalryk, Cantarella

GAUNTER = 132215        # playing this card in a run earns the avatar
BORDER, TITLE, AVATAR = 38000, 28000, 48000


def offer(pool, picked):
    """The cards to choose from after `picked` cards (full ids), none for a complete
    deck. `pool`: {tier: [template ids]}."""
    if picked < CARDS:
        colour = random.choices(list(COLOURS), weights=COLOURS.values())[0]
        return [card * 100 + (random.random() < PREMIUM) for card in random.sample(pool[colour], CHOICES)]
    if picked == CARDS:
        return [card * 100 for card in random.sample(pool[LEADER], LEADERS)]
    return []


def random_deck(pool):
    """A complete deck for an AI opponent, with the leader as the last card."""
    deck = []
    while cards := offer(pool, len(deck)):
        deck.append(random.choice(cards))
    return deck


def objectives(run):
    """(definition, value reached) of the run's two goals, the way the client wants them."""
    return [({"id": QUEST + n, "type": "finish_game", "value": goal,
              "filters": {"game_types": ["arena"], "player_results": [result]},
              "required": False, "visibility": "visible", "global": False}, run[count])
            for n, (count, goal, result) in enumerate((("losses", LOSSES, "Lose"), ("wins", WINS, "Win")))]


def items(run):
    """The border, title and avatar a completed run earns."""
    return [item for item, earned in ((BORDER, run["wins"] >= 3), (TITLE, run["wins"] == WINS),
                                      (AVATAR, run["gaunter"])) if earned]
