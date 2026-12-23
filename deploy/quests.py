"""The open beta's daily quests: what they ask for and how a match counts towards
them. The rewards (40 to 80 ore) are in rewards.json. No state in here; a player's
quests are in their data, handled in server.py.
"""
import random

import arena

SLOTS = 3       # what the client shows

FACTIONS = ["Monster", "Nilfgaard", "NorthernKingdom", "Scoiatael", "Skellige"]

# Id: (type, how many, filters). The ids are the original ones. They come in pairs,
# an easier and a harder version; the last three belong together.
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
    21: ("finish_quest", 1, {"quest_id": arena.QUEST}),
    22: ("finish_game", 3, {"game_types": ["arena"], "player_results": ["Win"]}),
    23: ("finish_game", 5, {"game_types": ["arena"], "player_results": ["Win"]}),
}


def group(quest):
    return min((quest - 1) // 2, 10)


def pick(active, without=None):
    """A random quest, not of the same kind as an active one or as `without`."""
    taken = {group(q) for q in [*active, *([without] if without else [])]}
    return random.choice([q for q in DAILY if group(q) not in taken])


def progress(quest, mode, won, faction, cards_played, run_completed):
    """How far one match takes a quest. run_completed: it was the last of an Arena run."""
    kind, _, filters = DAILY[quest]
    if kind == "finish_quest":
        return int(run_completed)
    if mode not in filters.get("game_types", [mode]):
        return 0
    # Faction quests never counted in the Arena, where a deck has cards of all factions.
    if "deck_factions" in filters and (mode == "arena" or faction not in filters["deck_factions"]):
        return 0
    if "player_results" in filters and not won:
        return 0
    return cards_played if kind == "play_cards" else 1


def objective(quest):
    kind, value, filters = DAILY[quest]
    return {"id": quest, "type": kind, "value": value, "filters": filters,
            "required": True, "visibility": "visible", "global": False}


def definition(quest):
    return {"id": quest, "name": f"Daily quest {quest}", "type": "daily_quest", "group_id": group(quest),
            "date_from": "2017-11-26T00:00:00+00:00", "date_to": None, "external_rules": [],
            "objective_definitions": [objective(quest)]}
