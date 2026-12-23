"""The open beta's daily quests: what they ask for and how a match counts towards
them. The rewards (40 or 60 ore) are in rewards.json. No state in here; a player's
quests are in their data, handled in server.py.
"""
import random

SLOTS = 3       # what the client shows

FACTIONS = ["Monster", "Nilfgaard", "NorthernKingdom", "Scoiatael", "Skellige"]

# Id: (type, how many, filters). The ids are the original ones. They come in pairs,
# an easier and a harder version. Not in here: 21 to 23, which need the Arena.
DAILY = {
    1: ("finish_game", 5, {}),
    2: ("finish_game", 10, {}),
    3: ("finish_game", 5, {"game_types": ["ranked"]}),
    4: ("finish_game", 10, {"game_types": ["ranked"]}),
    5: ("finish_game", 3, {"player_results": ["Win"]}),
    6: ("finish_game", 5, {"player_results": ["Win"]}),
    7: ("finish_game", 3, {"game_types": ["ranked"], "player_results": ["Win"]}),
    8: ("finish_game", 5, {"game_types": ["ranked"], "player_results": ["Win"]}),
    9: ("play_cards", 40, {}),
    10: ("play_cards", 60, {}),
    **{11 + 2 * i + j: ("finish_game", wins, {"deck_factions": [faction], "player_results": ["Win"]})
       for i, faction in enumerate(FACTIONS) for j, wins in enumerate((1, 3))},
}


def pick(active, without=None):
    """A random quest, not of the same kind as an active one or as `without`."""
    pair = lambda quest: (quest - 1) // 2
    taken = {pair(q) for q in [*active, *([without] if without else [])]}
    return random.choice([q for q in DAILY if pair(q) not in taken])


def progress(quest, mode, won, faction, cards_played):
    """How far one match takes a quest."""
    kind, _, filters = DAILY[quest]
    if mode not in filters.get("game_types", [mode]):
        return 0
    if faction not in filters.get("deck_factions", [faction]):
        return 0
    if "player_results" in filters and not won:
        return 0
    return cards_played if kind == "play_cards" else 1


def objective(quest):
    kind, value, filters = DAILY[quest]
    return {"id": quest, "type": kind, "value": value, "filters": filters,
            "required": True, "visibility": "visible", "global": False}


def definition(quest):
    return {"id": quest, "name": f"Daily quest {quest}", "type": "daily_quest", "group_id": (quest - 1) // 2,
            "date_from": "2017-11-26T00:00:00+00:00", "date_to": None, "external_rules": [],
            "objective_definitions": [objective(quest)]}
