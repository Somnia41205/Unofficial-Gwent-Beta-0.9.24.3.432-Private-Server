"""Rules of ranked play: seasons, ranks and their rewards. No state in here; the
players' standings are in db.py, the requests in server.py.

Dates, themes, ranks and "start with half your points" are those of the open beta
in 2018. One season per calendar month, so they go on by themselves.
"""
from datetime import datetime, timezone

# Points needed for ranks 1 to 21. A rank is kept until the season ends, points are not.
RANK_POINTS = [0, 300, 400, 500, 600, 700, 900, 1100, 1300, 1500, 1700, 1900,
               2100, 2300, 2500, 2700, 3000, 3300, 3600, 3900, 4200]

# Month: name, first of six frames (rank 10, 15, 20, then the three leaderboard
# tiers; the titles are the same ids - 10000), avatars {rank or "top": id}.
THEMES = {
    1:  ("Season of the Wolf",      30140, {15: 40132}),
    2:  ("Season of Love",          30210, {15: 40110}),
    3:  ("Season of the Bear",      30160, {15: 40141, 10: 40160, 20: 40161, "top": 40162}),
    4:  ("Season of the Elves",     30170, {15: 40121}),
    5:  ("Season of the Viper",     30180, {15: 40142}),
    6:  ("Season of Magic",         30190, {15: 40122}),
    7:  ("Season of the Dryad",     30110, {15: 40111}),
    8:  ("Season of the Draconid",  30120, {15: 40170}),
    9:  ("Season of the Warrior",   30100, {15: 40112}),
    10: ("Season of the Cat",       30200, {15: 40120}),
    11: ("Season of Mahakam",       30150, {15: 40130, 10: 40150, 20: 40151, "top": 40152}),
    12: ("Season of the Wild Hunt", 30130, {15: 40131}),
}

# Leaderboard rewards, best last, like the frames. They were for the first 10,000,
# 1,000 and 100 players; here a handful of people play.
TOP_POSITIONS = [10, 3, 1]


def season_at(when):
    """Id of the season running at `when`: 202612 is December 2026."""
    season = when.year * 100 + when.month
    return season if when >= start_of(season) else shift(season, -1)


def shift(season, months):
    n = season // 100 * 12 + season % 100 - 1 + months
    return n // 12 * 100 + n % 12 + 1


def start_of(season):
    """Seasons change on the first of the month at 10:00 Central European (winter) time."""
    return datetime(season // 100, season % 100, 1, 9, tzinfo=timezone.utc)


def end_of(season):
    return start_of(shift(season, 1))


def describe(season):
    """The season as the client expects it."""
    # "+00:00" and not "Z": only then does the client convert it to local time.
    return {
        "id": season,
        "name": THEMES[season % 100][0],
        "date_starts": start_of(season).isoformat(),
        "date_ends": end_of(season).isoformat(),
        "ranking_type": "standard",
        "ranks": [{"id": rank, "name": str(rank), "score_from": points,
                   "score_to": (RANK_POINTS + [10000])[rank] - 1}
                  for rank, points in enumerate(RANK_POINTS, 1)],
    }


def points_change(result, points, opponent_points=None):
    """Points for a "win", "loss" or "draw": 50 between equals, up to 70 for beating
    somebody far above you and down to 30 far below; what one wins the other loses.
    Without opponent_points (AI) the opponent counts as equal."""
    if result == "draw":
        return 0
    lead = 0 if opponent_points is None else opponent_points - points
    shift_by = max(-20, min(20, int(lead / 50)))      # the full 20 at 1000 points apart
    return 50 + shift_by if result == "win" else -(50 - shift_by)


def rank_for(points):
    return sum(points >= needed for needed in RANK_POINTS)


def _items(ids):
    return [{"id": i, "state": None, "is_non_repeatable_per_user": False} for i in ids]


def reward_definitions(season, dump):
    """The season's rewards in the format of rewards.json. Kegs, ore and scraps come
    from the newest season in `dump` (the original rewards), the cosmetics from THEMES."""
    _, frame, avatars = THEMES[season % 100]
    original = [r for r in dump if r["event_type"] in ("rank_up", "season_end")]
    newest = max((int(r["event_params"]["season_id"]) for r in original), default=0)
    kegs_and_ore = {(r["event_type"], int(r["event_params"]["rank_id"])): r["rewards"]
                    for r in original if int(r["event_params"]["season_id"]) == newest}

    def definition(n, event, params, rewards):
        return {"id": str(season * 1000 + n), "event_type": event,
                "event_params": {"season_id": str(season), **params}, "rewards": rewards}

    def rewards_of(goods):
        return {"options": [{"chance": 1, "rewards": goods, "conditions": []}],
                "slots": 1, "with_repititions": False, "chance": 0, "conditions": []}

    empty = {"item_definitions": [], "currencies": [], "cards": []}
    out = []
    for rank in range(2, len(RANK_POINTS) + 1):
        rank_up = kegs_and_ore.get(("rank_up", rank))
        if rank_up:
            out.append(definition(rank, "rank_up", {"rank_id": str(rank)}, rank_up))

        block = kegs_and_ore.get(("season_end", rank))
        goods = dict(block["options"][0]["rewards"] if block else empty)
        if rank in (10, 15, 20):
            i = frame + (rank - 10) // 5
            kegs = [d for d in goods["item_definitions"] if d["id"] == 1]
            goods["item_definitions"] = kegs + _items([i, i - 10000] + ([avatars[rank]] if rank in avatars else []))
        out.append(definition(100 + rank, "season_end", {"rank_id": str(rank)}, rewards_of(goods)))

    for tier, last in enumerate(TOP_POSITIONS):
        first = (TOP_POSITIONS + [0])[tier + 1] + 1
        i = frame + 3 + tier
        extra = [avatars["top"]] if tier == 0 and "top" in avatars else []
        out.append(definition(200 + tier, "season_end_elite_vanity",
                              {"vanity_group": 3 - tier, "position_from": first, "position_to": last},
                              rewards_of({**empty, "item_definitions": _items([i, i - 10000] + extra)})))
    return out


def ranked_items():
    """Every frame, title and avatar that is won in ranked play."""
    rank_up = [*range(30000, 30007)]
    frames = rank_up + [frame + i for _, frame, _ in THEMES.values() for i in range(6)]
    return set(frames) | {f - 10000 for f in frames} | {a for _, _, avatars in THEMES.values() for a in avatars.values()}
