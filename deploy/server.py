import collections
import functools
import gzip
import hashlib
import io
import itertools
import json
import os
import queue
from http.server import HTTPServer, BaseHTTPRequestHandler
import socket
import socketserver
import ssl
import sys
import re
import secrets
import threading
import time
import random
import urllib.parse
from datetime import datetime, timedelta, timezone
import xml.etree.ElementTree as ET

import arena
import quests
import seasons

# Server data dir (gwent.db / users.json / per-user data / Templates.xml).
# Override with GWENT_DATA_DIR; defaults to a "data" folder next to this script.
DATA_DIR = os.environ.get(
    "GWENT_DATA_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"),
)
DATA_FILE = os.path.join(DATA_DIR, "data.json")  # Legacy single-user fallback
USERS_FILE = os.path.join(DATA_DIR, "users.json")

# ── SQLite backend ─────────────────────────────────────────────────────────
# Set GWENT_USE_SQLITE=1 to use SQLite instead of JSON files.
# The db module is a drop-in replacement for load_data/save_data/_load_users_json.
USE_SQLITE = os.environ.get("GWENT_USE_SQLITE", "0").strip() == "1"
if USE_SQLITE:
    import db as _db
    _db.DATA_DIR = DATA_DIR
    _db.DB_PATH = os.path.join(DATA_DIR, "gwent.db")
    _db.init_db()
    print(f"[SERVER] Using SQLite backend: {_db.DB_PATH}")

# ── Online/remote play configuration ────────────────────────────────────────
# SERVER_IP: the public IP or hostname that clients with a launcher up to v1.0.3 will connect to.
# Set via environment variable, or defaults to 127.0.0.1 for localhost play.
SERVER_IP = os.environ.get("GWENT_SERVER_IP", "127.0.0.1").strip()
# Path to the game's card templates XML — update this to your data_definitions file path
CARD_TEMPLATES_FILE = os.path.join(DATA_DIR, "Data_definitions/Templates.xml")

# In-memory session deltas, now per-user: { user_id_str: {1: 0, 2: 0, 3: 0} }
session_currency_deltas = {}
_user_data_locks = {}  # Per-user file locks: { user_id_str: threading.Lock() }
_locks_lock = __import__("threading").Lock()

def _get_user_lock(user_id):
    """Get or create a threading lock for a specific user's data file."""
    uid = str(user_id)
    if uid not in _user_data_locks:
        with _locks_lock:
            if uid not in _user_data_locks:
                _user_data_locks[uid] = __import__("threading").Lock()
    return _user_data_locks[uid]

_request_locks = {}  # { user_id_str: RLock }

def _request_lock(user_id):
    """Lock held for a whole request that touches this player's data. Requests
    load the full record, change it and save it back, so two at once (e.g. a
    match ending while the client refreshes its currencies) would lose one."""
    with _locks_lock:
        return _request_locks.setdefault(str(user_id), __import__("threading").RLock())

def _one_at_a_time_per_user(method):
    """Decorator for do_GET/POST/PUT/DELETE: serialise requests by /users/{id}."""
    @functools.wraps(method)
    def wrapper(self):
        uid = _extract_user_id(self.path.split("?")[0])
        if not uid:
            return method(self)
        with _request_lock(uid):
            return method(self)
    return wrapper

def _load_users_json():
    """Load the user registry from users.json (or SQLite if enabled)."""
    if USE_SQLITE:
        return _db.load_users()
    try:
        with open(USERS_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return []

def _user_data_path(user_id):
    """Return the path to a user's data file."""
    return os.path.join(DATA_DIR, f"data_{user_id}.json")

# ---------------------------------------------------------------------------
# Matchmaking state (in-memory)
# ---------------------------------------------------------------------------
_mm_tickets = {}   # { ticket_id: {id, game_version, type, platform, phase, lobby_id, user_id} }
_mm_lobbies = {}   # { lobby_id: {id, endpoint, state, users:[{id,access_key,ip},...]} }
_pairings = {}     # { account_id: {type, time, opponent: account_id, points: the opponent's, None if not ranked} }
_mm_next_id = 1
MM_TICKET_TIMEOUT = 10  # a client polls its ticket every 2 s; without polls it is gone
_mm_lock = __import__("threading").Lock()

_friends = {}  # { user_id: { friend_id: status } }  status: 1=pending_sent, 2=friends, 3=pending_received
if USE_SQLITE:
    # Load persisted friendships from SQLite. This MUST happen after the
    # declaration above, or the empty-dict assignment wipes the loaded data.
    _friends = _db.load_all_friends()
    print(f"[SERVER] Loaded {sum(len(v) for v in _friends.values())} friendship records from DB")
    # Heal asymmetric rows left by older code that persisted only one
    # direction of an accepted friendship (symptom: one side sees the friend,
    # the other side's list is empty and re-inviting is blocked).
    _healed = 0
    for _a, _fmap in list(_friends.items()):
        for _b, _st in list(_fmap.items()):
            if _st == 2 and _friends.get(_b, {}).get(_a) != 2:
                _friends.setdefault(_b, {})[_a] = 2
                _db.set_friend(_b, _a, 2)
                _healed += 1
    if _healed:
        print(f"[SERVER] Healed {_healed} asymmetric friendship rows (set reverse direction to friends)")
_friends_rev = {}  # { user_id: int } — bumped whenever a friends row for that user changes;
                   # the mod polls /internal/friends_rev/{uid} (port 8447) and refreshes
                   # the in-game contact list on change (no restart needed).

def _bump_friends_rev(*user_ids):
    for u in user_ids:
        try:
            u = int(u)
        except (TypeError, ValueError):
            continue
        _friends_rev[u] = _friends_rev.get(u, 0) + 1

_presence = {}  # { user_id: {"data": {"metadata": "..."}} }  — last presence POST per user
_last_seen = {}  # { user_id: unix_ts } — updated by the mod's invite poll, see poll_pause(); a user
                 # is reported online iff seen within PRESENCE_ONLINE_WINDOW seconds.
PRESENCE_ONLINE_WINDOW = 10
_recent_opponents = {}  # { user_id: [ {user_id, username, platform, player_result}, ... ] } (most recent first, max 20)
_game_finish_pairs = {}  # { game_id: [{user_id, won}, ...] } — correlate opponents
_mm_invitations = {}  # { inv_id: {id, game_version, user_id, invited_user_id, lobby_id, access_key, confirmation_owner, confirmation_invited, declined_by, endpoint, date_created} }
_game_invitations_pending = {}  # { target_user_id: [{"inv_id": str, "sender_id": str, "sender_name": str}] }
# Port the HOST client listens on for the direct socket game connection
MM_GAME_PORT = 7777
MM_HOST_IP = SERVER_IP

# ── XP / Level constants ─────────────────────────────────────────────────────
# The client's real level curve (decompiled from
# GwentUnity.Progression.HardcodedTable.ExperienceForLevel + ExperienceHelper).
#
# CRITICAL: ExperienceForLevel[L] is the XP REQUIRED TO COMPLETE level L (the
# WIDTH of that level's bar), NOT a cumulative running total. GetLevelInfo(L,
# experience) throws if `experience > ExperienceForLevel[L]`, which only makes
# sense if the client tracks XP *within the current level* (0..band width) and
# resets it to 0 on each level-up. For a level-L player the outcome bar's max is
# GetLevelInfo(L+1).NecessaryExperience == ExperienceForLevel[L+1].
#
# The band widths are therefore: L1=400, L2=500, L3=600, ... (each +100).
#   band(L) = 400 + 100*(L-1)
# So the bar a player fills grows every level; XP gained in a match is shown as a
# WITHIN-LEVEL delta. We MUST send experience_change as within-level values, or
# the client's ExperienceToDistribute() (= (next-from)+to on level-up) massively
# overshoots and the player appears to gain ~a full level every match.
CELLS_PER_LEVEL = 5
MAX_LEVEL       = 100

# XP per match. The client knows the values for a win and a draw (LevelDataWrapper:
# MATCH_WON_EXP, DRAW_EXP) and shows everything else as "performance". That part came
# from the original server, which counted the cards played (GameLogManagerHelper). How
# much a card and a finished round are worth is known from the later version of the
# game, which has the same 50 and 30.
XP_RESULT   = {"win": 50, "draw": 30, "loss": 0}
XP_ROUNDS   = (5, 20, 20)   # for finishing the first, second and third round
XP_PER_CARD = 3             # for every card played from the hand, and the leader

CROWN_TIERS = [6, 18, 42, 66]

def xp_band_width(level):
    """XP required to COMPLETE `level` (the width of that level's bar).
    L1=400, L2=500, L3=600, ... (+100 each). Matches the client's
    ExperienceForLevel[level+1] used as the level-`level` bar maximum."""
    if level < 1:
        level = 1
    if level >= MAX_LEVEL:
        return 0
    return 400 + 100 * (level - 1)

# Cumulative lifetime XP required to *reach* the start of each level.
# reach[1] = 0, reach[2] = 400, reach[3] = 900, reach[4] = 1500, ...
def _build_reach_table():
    table = {1: 0}
    total = 0
    for lvl in range(1, MAX_LEVEL):
        total += xp_band_width(lvl)
        table[lvl + 1] = total
    return table

XP_TO_REACH_LEVEL = _build_reach_table()
XP_MAX_TOTAL      = XP_TO_REACH_LEVEL[MAX_LEVEL]  # lifetime XP at max level

# Totals at which the daily bar pays a small reward. From the client's
# CrownPiecesTable: tier start + marked notch + 1.
SMALL_REWARD_CROWNS = {2, 4, 8, 10, 12, 14, 16, 22, 26, 30, 34, 38}

def get_crown_cap(crowns_today):
    """Return the current daily crown cap based on crowns already earned."""
    for tier in CROWN_TIERS:
        if crowns_today < tier:
            return tier
    return CROWN_TIERS[-1]  # absolute max

def compute_level_and_cells(experience):
    """Map a LIFETIME-TOTAL XP value to (level, filled_cells) using the real
    band-width curve. `experience` is the running lifetime total stored in
    data['experience']."""
    experience = max(0, int(experience))
    if experience >= XP_MAX_TOTAL:
        return MAX_LEVEL, CELLS_PER_LEVEL
    level = 1
    for lvl in range(1, MAX_LEVEL):
        if experience >= XP_TO_REACH_LEVEL[lvl + 1]:
            level = lvl + 1
        else:
            level = lvl
            break
    band = xp_band_width(level)
    into = experience - XP_TO_REACH_LEVEL[level]
    if band <= 0:
        return level, CELLS_PER_LEVEL
    filled_cells = (into * CELLS_PER_LEVEL) // band
    return level, filled_cells

def xp_within_level(experience):
    """Return XP earned *within* the current level (0 .. band width) from a
    LIFETIME-TOTAL XP value. This is what the client's experience_change
    from/to fields expect."""
    experience = max(0, int(experience))
    if experience >= XP_MAX_TOTAL:
        return 0
    level, _ = compute_level_and_cells(experience)
    return experience - XP_TO_REACH_LEVEL[level]

def match_result(won, rounds_won):
    """Two rounds won without winning the match is a draw."""
    return "win" if won else "draw" if rounds_won >= 2 else "loss"

def performance_xp(rounds, cards):
    return sum(XP_ROUNDS[:rounds]) + XP_PER_CARD * cards

def challenge_xp(report):
    """A won challenge has no XP for winning, only performance (the client shows it that
    way). Older mods don't tell rounds and cards; then it is a usual 2:0."""
    return performance_xp(int(report.get("rounds", 2)), int(report.get("hand_cards", 13)))

def match_xp(report, won, rounds_won):
    """XP for a match the mod reported. Older mods don't tell the finished rounds, and
    not which of the cards came from the hand."""
    rounds = int(report.get("rounds", 3 if rounds_won == 1 else 2))
    cards  = int(report.get("hand_cards", len(report.get("cards_played", []))))
    return XP_RESULT[match_result(won, rounds_won)] + performance_xp(rounds, cards)

def maybe_reset_daily(data):
    """Reset daily counters if the calendar day has rolled over (UTC)."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if data.get("crown_pieces_date", "") != today:
        data["crown_pieces_today"] = 0
        data["wins_today"]         = 0
        data["crown_pieces_date"]  = today

_finished_matches = {}   # { game_id: {user_id: user_id of the opponent} }, for "good game"

# Card pool cache: {rarity: [template_id, ...]}
_card_pool = None

# Faction and tier (arena.py) lookup: {template_id: int}
_faction_map = {}
_tier_map = {}
# Rarity: also of the few cards that exist but are never in a keg
_rarity_map = {}

# Maps FactionId integer values (from XML) to GOG wire strings used in API responses.
# These are NOT the C# enum names — Monsters → "Monster", NorthernRealms → "NorthernKingdom"
FACTION_INT_TO_GOG = {
    1:  "Neutral",
    2:  "Monster",
    4:  "Nilfgaard",
    8:  "NorthernKingdom",
    16: "Scoiatael",
    32: "Skellige",
}

# Auto-generated by scrape_vanity.py — paste into server.py

VANITY_ITEMS = [
    # Avatars
    {"id": 40000, "category": "Avatar"},
    {"id": 40001, "category": "Avatar"},
    {"id": 40002, "category": "Avatar"},
    {"id": 40003, "category": "Avatar"},
    {"id": 40004, "category": "Avatar"},
    {"id": 40005, "category": "Avatar"},
    {"id": 40006, "category": "Avatar"},
    {"id": 40007, "category": "Avatar"},
    {"id": 40008, "category": "Avatar"},  # default
    {"id": 40110, "category": "Avatar"},
    {"id": 40111, "category": "Avatar"},
    {"id": 40112, "category": "Avatar"},
    {"id": 40120, "category": "Avatar"},
    {"id": 40121, "category": "Avatar"},
    {"id": 40122, "category": "Avatar"},
    {"id": 40130, "category": "Avatar"},
    {"id": 40131, "category": "Avatar"},
    {"id": 40132, "category": "Avatar"},
    {"id": 40140, "category": "Avatar"},
    {"id": 40141, "category": "Avatar"},
    {"id": 40142, "category": "Avatar"},
    {"id": 40150, "category": "Avatar"},
    {"id": 40151, "category": "Avatar"},
    {"id": 40152, "category": "Avatar"},
    {"id": 40160, "category": "Avatar"},
    {"id": 40161, "category": "Avatar"},
    {"id": 40162, "category": "Avatar"},
    {"id": 40170, "category": "Avatar"},
    {"id": 45000, "category": "Avatar"},
    {"id": 45001, "category": "Avatar"},
    {"id": 45002, "category": "Avatar"},
    {"id": 45003, "category": "Avatar"},
    {"id": 45004, "category": "Avatar"},
    {"id": 45005, "category": "Avatar"},
    {"id": 45010, "category": "Avatar"},
    {"id": 45011, "category": "Avatar"},
    {"id": 45012, "category": "Avatar"},
    {"id": 45013, "category": "Avatar"},
    {"id": 45014, "category": "Avatar"},
    {"id": 45015, "category": "Avatar"},
    {"id": 45020, "category": "Avatar"},
    {"id": 45021, "category": "Avatar"},
    {"id": 45022, "category": "Avatar"},
    {"id": 46000, "category": "Avatar"},
    {"id": 46001, "category": "Avatar"},
    {"id": 46002, "category": "Avatar"},
    {"id": 46003, "category": "Avatar"},
    {"id": 46004, "category": "Avatar"},
    {"id": 48000, "category": "Avatar"},
    {"id": 49000, "category": "Avatar"},
    {"id": 49001, "category": "Avatar"},
    {"id": 49002, "category": "Avatar"},
    {"id": 49003, "category": "Avatar"},
    {"id": 49005, "category": "Avatar"},
    {"id": 49006, "category": "Avatar"},
    {"id": 49007, "category": "Avatar"},
    {"id": 49008, "category": "Avatar"},
    {"id": 49009, "category": "Avatar"},
    {"id": 49010, "category": "Avatar"},
    {"id": 49011, "category": "Avatar"},
    {"id": 49012, "category": "Avatar"},
    {"id": 49013, "category": "Avatar"},
    {"id": 49014, "category": "Avatar"},
    {"id": 49015, "category": "Avatar"},
    {"id": 49016, "category": "Avatar"},
    {"id": 49017, "category": "Avatar"},
    {"id": 49018, "category": "Avatar"},
    # Borders
    {"id": 30000, "category": "Border"},
    {"id": 30001, "category": "Border"},
    {"id": 30002, "category": "Border"},
    {"id": 30003, "category": "Border"},
    {"id": 30004, "category": "Border"},
    {"id": 30005, "category": "Border"},
    {"id": 30006, "category": "Border"},
    {"id": 30100, "category": "Border"},
    {"id": 30101, "category": "Border"},
    {"id": 30102, "category": "Border"},
    {"id": 30103, "category": "Border"},
    {"id": 30104, "category": "Border"},
    {"id": 30105, "category": "Border"},
    {"id": 30110, "category": "Border"},
    {"id": 30111, "category": "Border"},
    {"id": 30112, "category": "Border"},
    {"id": 30113, "category": "Border"},
    {"id": 30114, "category": "Border"},
    {"id": 30115, "category": "Border"},
    {"id": 30120, "category": "Border"},
    {"id": 30121, "category": "Border"},
    {"id": 30122, "category": "Border"},
    {"id": 30123, "category": "Border"},
    {"id": 30124, "category": "Border"},
    {"id": 30125, "category": "Border"},
    {"id": 30130, "category": "Border"},
    {"id": 30131, "category": "Border"},
    {"id": 30132, "category": "Border"},
    {"id": 30133, "category": "Border"},
    {"id": 30134, "category": "Border"},
    {"id": 30135, "category": "Border"},
    {"id": 30140, "category": "Border"},
    {"id": 30141, "category": "Border"},
    {"id": 30142, "category": "Border"},
    {"id": 30143, "category": "Border"},
    {"id": 30144, "category": "Border"},
    {"id": 30145, "category": "Border"},
    {"id": 30150, "category": "Border"},
    {"id": 30151, "category": "Border"},
    {"id": 30152, "category": "Border"},
    {"id": 30153, "category": "Border"},
    {"id": 30154, "category": "Border"},
    {"id": 30155, "category": "Border"},
    {"id": 30160, "category": "Border"},
    {"id": 30161, "category": "Border"},
    {"id": 30162, "category": "Border"},
    {"id": 30163, "category": "Border"},
    {"id": 30164, "category": "Border"},
    {"id": 30165, "category": "Border"},
    {"id": 30170, "category": "Border"},
    {"id": 30171, "category": "Border"},
    {"id": 30172, "category": "Border"},
    {"id": 30173, "category": "Border"},
    {"id": 30174, "category": "Border"},
    {"id": 30175, "category": "Border"},
    {"id": 30180, "category": "Border"},
    {"id": 30181, "category": "Border"},
    {"id": 30182, "category": "Border"},
    {"id": 30183, "category": "Border"},
    {"id": 30184, "category": "Border"},
    {"id": 30185, "category": "Border"},
    {"id": 30190, "category": "Border"},
    {"id": 30191, "category": "Border"},
    {"id": 30192, "category": "Border"},
    {"id": 30193, "category": "Border"},
    {"id": 30194, "category": "Border"},
    {"id": 30195, "category": "Border"},
    {"id": 30200, "category": "Border"},
    {"id": 30201, "category": "Border"},
    {"id": 30202, "category": "Border"},
    {"id": 30203, "category": "Border"},
    {"id": 30204, "category": "Border"},
    {"id": 30205, "category": "Border"},
    {"id": 30210, "category": "Border"},
    {"id": 30211, "category": "Border"},
    {"id": 30212, "category": "Border"},
    {"id": 30213, "category": "Border"},
    {"id": 30214, "category": "Border"},
    {"id": 30215, "category": "Border"},
    {"id": 35000, "category": "Border"},
    {"id": 35010, "category": "Border"},
    {"id": 35020, "category": "Border"},
    {"id": 35030, "category": "Border"},
    {"id": 36000, "category": "Border"},
    {"id": 36001, "category": "Border"},
    {"id": 36002, "category": "Border"},
    {"id": 36003, "category": "Border"},
    {"id": 36004, "category": "Border"},
    {"id": 36005, "category": "Border"},
    {"id": 36006, "category": "Border"},
    {"id": 36007, "category": "Border"},
    {"id": 36008, "category": "Border"},
    {"id": 36009, "category": "Border"},
    {"id": 38000, "category": "Border"},
    {"id": 39999, "category": "Border"},  # default
    # Titles
    {"id": 20000, "category": "Title"},
    {"id": 20001, "category": "Title"},
    {"id": 20002, "category": "Title"},
    {"id": 20003, "category": "Title"},
    {"id": 20004, "category": "Title"},
    {"id": 20005, "category": "Title"},
    {"id": 20006, "category": "Title"},
    {"id": 20007, "category": "Title"},
    {"id": 20100, "category": "Title"},
    {"id": 20101, "category": "Title"},
    {"id": 20102, "category": "Title"},
    {"id": 20103, "category": "Title"},
    {"id": 20104, "category": "Title"},
    {"id": 20105, "category": "Title"},
    {"id": 20110, "category": "Title"},
    {"id": 20111, "category": "Title"},
    {"id": 20112, "category": "Title"},
    {"id": 20113, "category": "Title"},
    {"id": 20114, "category": "Title"},
    {"id": 20115, "category": "Title"},
    {"id": 20120, "category": "Title"},
    {"id": 20121, "category": "Title"},
    {"id": 20122, "category": "Title"},
    {"id": 20123, "category": "Title"},
    {"id": 20124, "category": "Title"},
    {"id": 20125, "category": "Title"},
    {"id": 20130, "category": "Title"},
    {"id": 20131, "category": "Title"},
    {"id": 20132, "category": "Title"},
    {"id": 20133, "category": "Title"},
    {"id": 20134, "category": "Title"},
    {"id": 20135, "category": "Title"},
    {"id": 20140, "category": "Title"},
    {"id": 20141, "category": "Title"},
    {"id": 20142, "category": "Title"},
    {"id": 20143, "category": "Title"},
    {"id": 20144, "category": "Title"},
    {"id": 20145, "category": "Title"},
    {"id": 20150, "category": "Title"},
    {"id": 20151, "category": "Title"},
    {"id": 20152, "category": "Title"},
    {"id": 20153, "category": "Title"},
    {"id": 20154, "category": "Title"},
    {"id": 20155, "category": "Title"},
    {"id": 20160, "category": "Title"},
    {"id": 20161, "category": "Title"},
    {"id": 20162, "category": "Title"},
    {"id": 20163, "category": "Title"},
    {"id": 20164, "category": "Title"},
    {"id": 20165, "category": "Title"},
    {"id": 20170, "category": "Title"},
    {"id": 20171, "category": "Title"},
    {"id": 20172, "category": "Title"},
    {"id": 20173, "category": "Title"},
    {"id": 20174, "category": "Title"},
    {"id": 20175, "category": "Title"},
    {"id": 20180, "category": "Title"},
    {"id": 20181, "category": "Title"},
    {"id": 20182, "category": "Title"},
    {"id": 20183, "category": "Title"},
    {"id": 20184, "category": "Title"},
    {"id": 20185, "category": "Title"},
    {"id": 20190, "category": "Title"},
    {"id": 20191, "category": "Title"},
    {"id": 20192, "category": "Title"},
    {"id": 20193, "category": "Title"},
    {"id": 20194, "category": "Title"},
    {"id": 20195, "category": "Title"},
    {"id": 20200, "category": "Title"},
    {"id": 20201, "category": "Title"},
    {"id": 20202, "category": "Title"},
    {"id": 20203, "category": "Title"},
    {"id": 20204, "category": "Title"},
    {"id": 20205, "category": "Title"},
    {"id": 20210, "category": "Title"},
    {"id": 20211, "category": "Title"},
    {"id": 20212, "category": "Title"},
    {"id": 20213, "category": "Title"},
    {"id": 20214, "category": "Title"},
    {"id": 20215, "category": "Title"},
    {"id": 25000, "category": "Title"},
    {"id": 25010, "category": "Title"},
    {"id": 25020, "category": "Title"},
    {"id": 25030, "category": "Title"},
    {"id": 26000, "category": "Title"},
    {"id": 26001, "category": "Title"},
    {"id": 26002, "category": "Title"},
    {"id": 26003, "category": "Title"},
    {"id": 26004, "category": "Title"},
    {"id": 27000, "category": "Title"},
    {"id": 27001, "category": "Title"},
    {"id": 28000, "category": "Title"},
    {"id": 29999, "category": "Title"},  # default
]


def find_card_templates_file():
    """Try to locate data_definitions file with card templates."""
    _here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        CARD_TEMPLATES_FILE,
        os.path.join(DATA_DIR, "Data_definitions", "Templates.xml"),
        os.path.join(_here, "Data_definitions", "Templates.xml"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None

# Prebuilt decks for new full-collection accounts: name, faction, card template
# ids. The first card is the leader.
STARTER_DECKS = [
    ('Mulligan Elves', 'Scoiatael', [
        200165, 200209, 142313, 142313, 142313, 201638, 201638, 201638, 142309,
        142309, 142309, 142303, 142303, 142303, 142214, 142103, 142211, 142210,
        201615, 142102, 142204, 113209, 142203, 201636, 201636, 201636,
    ]),
    ('Cursed Adda', 'NorthernKingdom', [
        201595, 200056, 200022, 201650, 201625, 201625, 201625, 201630, 201630,
        201630, 201624, 201624, 201624, 201628, 201628, 201628, 201633, 201633,
        201633, 122207, 122205, 122203, 201618, 201620, 122206, 122104,
    ]),
    ('Wild Hunt Frost', 'Monster', [
        131101, 132106, 131102, 132104, 113309, 132102, 132214, 200026, 200026,
        200026, 132402, 132402, 132402, 132309, 132309, 200301, 200301, 132310,
        132310, 113302, 113302, 113302, 113206, 113208, 132204, 200218,
    ]),
    ('Emhyr Spies', 'Nilfgaard', [
        200162, 200032, 201776, 162102, 162105, 162213, 162210, 112215, 162211,
        162212, 162202, 162304, 162304, 162314, 162314, 162314, 162310, 162307,
        162307, 162308, 162308, 162302, 162302, 200118, 200115, 162315,
    ]),
    ('Bran Discard', 'Skellige', [
        200159, 200226, 200177, 152106, 152103, 153201, 152211, 152206, 152213,
        152209, 152214, 200145, 152316, 152316, 152316, 152314, 152314, 152314,
        200036, 200036, 200036, 200146, 200146, 152305, 152305, 152305,
    ]),
]


def make_starter_decks(cards, user_id):
    """STARTER_DECKS made of the player's own premium cards. A deck whose cards
    don't all exist in this server's card data is left out."""
    copies = {}
    for card in cards:
        definition = card["card_definition"]
        if definition["premium"]:
            copies.setdefault(definition["card_template_id"], []).append(card["id"])
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    decks = []
    for name, faction, templates in STARTER_DECKS:
        # the n-th time a card appears in the deck, use the player's n-th copy
        ids = [copies.get(t, [])[templates[:i].count(t):][:1] for i, t in enumerate(templates)]
        if not all(ids):
            continue
        decks.append({
            "id": len(decks) + 1, "name": name, "faction": faction, "is_current": not decks,
            "user_cards": [{"id": i, "card_definition": None, "state": "New"} for [i] in ids],
            "user_id": user_id, "date_created": now, "date_modified": now,
        })
    return decks


def load_card_pool():
    """Parse card templates and group by rarity. Returns {rarity: [templateId, ...]},
    with empty lists when there is no card data."""
    global _card_pool, _faction_map, _tier_map, _rarity_map, CARD_TEMPLATES_FILE
    if _card_pool is not None:
        return _card_pool

    empty = {1: [], 2: [], 4: [], 8: []}
    pool, factions, tiers, rarities = {rarity: [] for rarity in empty}, {}, {}, {}

    if not CARD_TEMPLATES_FILE or not os.path.exists(CARD_TEMPLATES_FILE):
        CARD_TEMPLATES_FILE = find_card_templates_file()

    if CARD_TEMPLATES_FILE and os.path.exists(CARD_TEMPLATES_FILE):
        try:
            with open(CARD_TEMPLATES_FILE, "r", encoding="utf-8") as f:
                content = f.read()
            wrapped = "<root>" + content + "</root>"
            root = ET.fromstring(wrapped)
            for tmpl in root.findall(".//Template[@Type='CardTemplate']"):
                tid = int(tmpl.get("Id", "0"))
                avail = tmpl.get("Availability", "0")
                if avail != "1":
                    continue
                rarity_el = tmpl.find("Rarity")
                kind_el = tmpl.find("Kind")
                if rarity_el is None or kind_el is None:
                    continue
                rarity = int(rarity_el.text)
                kind = int(kind_el.text)
                rarities[tid] = rarity
                if kind != 1:
                    continue
                if rarity in pool:
                    pool[rarity].append(tid)
                faction_el = tmpl.find("FactionId")
                if faction_el is not None:
                    factions[tid] = int(faction_el.text)
                tiers[tid] = int(tmpl.findtext("Tier", "0"))
            total = sum(len(v) for v in pool.values())
            print(f"Loaded card pool: {total} cards (Common:{len(pool[1])}, Rare:{len(pool[2])}, Epic:{len(pool[4])}, Legendary:{len(pool[8])})")
        except Exception as e:
            print(f"Warning: Could not parse card templates from {CARD_TEMPLATES_FILE}: {e}")
            return empty
    else:
        print("Warning: Card templates file not found: no kegs, starter decks or Arena.")
        return empty

    if not pool[1] and not pool[2]:
        print("Warning: No common/rare cards found.")
        return empty

    # All at once, so that a request in the meantime doesn't see half of the cards.
    _faction_map, _tier_map, _rarity_map, _card_pool = factions, tiers, rarities, pool
    return _card_pool


@functools.lru_cache(maxsize=1)
def full_collection(pool):
    """All cards a new account with everything gets, three of each bronze one, normal and premium: (cards, the
    same as JSON). They are the same for everybody, so nobody may change them. pool: load_card_pool()"""
    cards = []
    for rarity, templates in pool:
        for template in templates:
            for full_id in (template * 100, template * 100 + 1):
                for _ in range(3 if rarity in (1, 2) else 1):
                    cards.append({"id": 100001 + len(cards), "state": "New", "card_definition": {
                        "id": full_id, "card_template_id": template, "rarity": rarity, "premium": full_id % 100 == 1,
                        "is_deleted": False}})
    return cards, json.dumps(cards)


def card_definition(full_id):
    """A card as it is stored, from its full number: template * 100, + 1 for premium."""
    load_card_pool()
    return {"id": full_id, "card_template_id": full_id // 100, "rarity": _rarity_map.get(full_id // 100, 1),
            "premium": full_id % 100 == 1, "is_deleted": False}


_collection_counts = {}     # { user_id: ... }, until the account is saved again


def collection_counts(uid, data):
    """How many cards of each faction a player has, for the profile: (any, not premium, premium)."""
    if str(uid) in _collection_counts:
        return _collection_counts[str(uid)]
    load_card_pool()  # ensure _faction_map is populated
    faction_keys = ["Neutral", "Monster", "Nilfgaard", "NorthernKingdom", "Scoiatael", "Skellige"]
    any_counts, non_premium_counts, premium_counts = ({k: 0 for k in faction_keys} for _ in range(3))

    # The game works out the maximum itself (875 with the original cards): three
    # of each bronze card and one of every other. So only copies that fit into
    # a deck count, no matter whether they are premium.
    copies = {}
    for card in data["cards"]:
        template_id, version = divmod(card["card_definition"]["id"], 100)
        copies.setdefault(template_id, [0, 0])[version == 1] += 1
    for template_id, (normal, premium) in copies.items():
        faction_str = FACTION_INT_TO_GOG.get(_faction_map.get(template_id))
        if faction_str is None:
            continue
        usable = 3 if _tier_map[template_id] == 2 else 1
        any_counts[faction_str] += min(usable, normal + premium)
        non_premium_counts[faction_str] += min(usable, normal)
        premium_counts[faction_str] += min(usable, premium)
    if any(any_counts.values()):
        _collection_counts[str(uid)] = any_counts, non_premium_counts, premium_counts
    return any_counts, non_premium_counts, premium_counts


def repair_crafted_cards():
    """Cards crafted before December 2026 were stored with the full number as their
    template, as common and as not premium."""
    for user in _db.load_users():
        data, repaired = _db.load_data(user["id"]), 0
        for card in data["cards"]:
            definition = card.get("card_definition") or {}
            if "id" in definition and definition.get("card_template_id") != definition["id"] // 100:
                card["card_definition"] = card_definition(definition["id"])
                repaired += 1
        if repaired:
            _db.save_data(data, user["id"])
            print(f"[SERVER] Repaired {repaired} crafted cards of {user['username']!r}")


def generate_keg_cards():
    """
    Generate a keg following Gwent 0.9.24 rules:
    - 4 non-choosable cards: base 80% common / 20% rare, with small upgrade chances:
        each card has a 3% chance to upgrade to epic, 1% to legendary
        each card (after rarity) has a 1% chance to be premium
    - 3 choosable cards: ALL the same rarity, rolled once:
        70% rare, 20% epic, 10% legendary (no commons)
        each card has a 1% chance to be premium
    Returns (non_choosable_full_ids, choosable_full_ids) where full_id = templateId * 100 (+1 if premium)
    """
    pool = load_card_pool()

    def pick_card(rarity):
        """Pick a random template from the given rarity, fall back up if empty."""
        for r in [rarity, 2, 4, 8, 1]:
            if pool.get(r):
                return random.choice(pool[r]), r
        return None, rarity

    def full_id(template_id, premium):
        return template_id * 100 + (1 if premium else 0)

    # Non-choosable: 4 cards, individual rarity rolls with small upgrade chances
    non_choosable_full = []
    for _ in range(4):
        roll = random.random()
        if roll < 0.01:
            rarity = 8       # 1% legendary
        elif roll < 0.04:
            rarity = 4       # 3% epic
        elif roll < 0.24:
            rarity = 2       # 20% rare
        else:
            rarity = 1       # 76% common
        tmpl, _ = pick_card(rarity)
        premium = random.random() < 0.01
        non_choosable_full.append(full_id(tmpl, premium))

    # Choosable: roll rarity ONCE, all 3 cards share it
    roll = random.random()
    if roll < 0.10:
        choosable_rarity = 8    # 10% legendary
    elif roll < 0.30:
        choosable_rarity = 4    # 20% epic
    else:
        choosable_rarity = 2    # 70% rare

    choosable_full = []
    for _ in range(3):
        tmpl, _ = pick_card(choosable_rarity)
        premium = random.random() < 0.01
        choosable_full.append(full_id(tmpl, premium))

    return non_choosable_full, choosable_full


def _extract_user_id(path):
    """Extract the user ID from a /users/{id}/... URL path."""
    m = re.search(r"/users/(\d+)", path)
    return m.group(1) if m else None

def _extract_uid_from_jwt(auth_header):
    """Extract user_id (sub claim) from Bearer JWT token."""
    try:
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
            import base64, json as _json
            payload = token.split(".")[1]
            payload += "=" * (4 - len(payload) % 4)
            data = _json.loads(base64.urlsafe_b64decode(payload))
            return int(data.get("sub", 0))
    except Exception:
        pass
    return 0


DEFAULT_SETTINGS = {
    "ranked_ai": True,      # do ranked matches against the AI change the points?
    "holiday": "season",    # the Midwinter Hunt: "season" (every winter), "always" or "off"
}

def server_setting(name):
    """A setting of this server from settings.json in the data folder. Read every
    time, so a change works at once, without a restart or an update for players."""
    try:
        with open(os.path.join(DATA_DIR, "settings.json"), encoding="utf-8-sig") as f:
            return json.load(f).get(name, DEFAULT_SETTINGS[name])
    except FileNotFoundError:
        pass
    except (ValueError, AttributeError) as e:
        print(f"[SETTINGS] settings.json is not valid, using the defaults: {e}")
    return DEFAULT_SETTINGS[name]


def holiday_season(now=None):
    """This or the next season of the holiday event, as {"id", "start", "end"}, or None for
    never. Like in 2017 and 2018, the Midwinter Hunt lasts from 19 December to 9 January,
    13:00 UTC. Players can also switch it on for the rest of the year, in their settings."""
    setting = server_setting("holiday")
    now = now or datetime.now(timezone.utc)
    end = datetime(now.year, 1, 9, 13, tzinfo=timezone.utc)
    if now >= end:
        end = end.replace(year=now.year + 1)
    start = now - timedelta(days=1) if setting == "always" else datetime(end.year - 1, 12, 19, tzinfo=timezone.utc)
    if setting == "off":
        return None
    return {"id": "holiday_03", "start": start.isoformat(), "end": end.isoformat()}


def waiting_tickets():
    """Tickets of clients that are searching right now, longest waiting first."""
    now = time.time()
    return [t for t in _mm_tickets.values()
            if t["phase"] == 0 and now - t["last_poll"] < MM_TICKET_TIMEOUT]


# Ranked: how many ranks apart two players may be after so many seconds of searching.
MM_RANK_RANGE = [(0, 0), (5, 3), (10, 7), (15, 99)]


def access_keys(host, client):
    """What the two players of a match show the relay. The last part is the same for both and
    different for each match, so that the relay knows who belongs together."""
    match = "%016x" % random.getrandbits(64)
    return f"host-key-{host}-{match}", f"client-key-{client}-{match}"


# Casual and ranked players meet when both have searched this long without finding somebody in their own
# mode. Each of them is paid as if the other one had chosen the same. Whoever doesn't want that is in
# _own_mode_only; the mod says so when it asks for invitations.
MM_BOTH_MODES_AFTER = 15
_own_mode_only = set()


def find_opponent(ticket):
    """The best waiting opponent for a ticket, or None: same queue, same game version,
    closest rank, then closest points (Arena: wins), then longest waiting. Who has searched longer
    accepts a bigger difference, and one of the two accepting it is enough."""
    now = time.time()
    others = [t for t in waiting_tickets() if t["game_version"] == ticket["game_version"] and t["id"] != ticket["id"]
              and (t["account_id"] != ticket["account_id"] or not t["account_id"])]

    def distance(other):
        return (abs(other["rank"] - ticket["rank"]), abs(other["points"] - ticket["points"]), other["created"])

    def close_enough(other):
        waited = now - min(ticket["created"], other["created"])
        return distance(other)[0] <= max(ranks for seconds, ranks in MM_RANK_RANGE if waited >= seconds)

    def other_mode(other):
        return ({other["type"], ticket["type"]} == {"quick", "ranked"}
                and now - max(ticket["created"], other["created"]) >= MM_BOTH_MODES_AFTER
                and not _own_mode_only & {other["account_id"], ticket["account_id"]})

    same = min((t for t in others if t["type"] == ticket["type"] and close_enough(t)), key=distance, default=None)
    return same or min((t for t in others if other_mode(t)), key=lambda t: t["created"], default=None)


def pair_if_possible(ticket):
    """Put a ticket and the best opponent into a lobby. Runs when a search starts and
    whenever its client polls. Call with _mm_lock held."""
    global _mm_next_id
    opponent = find_opponent(ticket)
    if opponent is None:
        return
    # The older ticket is the host (listens), the newer one connects to it.
    host, client = sorted((ticket, opponent), key=lambda t: t["id"])
    lobby_id = _mm_next_id
    _mm_next_id += 1
    _mm_lobbies[lobby_id] = {
        "id": lobby_id,
        "endpoint": "ws://{}:{}".format(MM_HOST_IP, MM_GAME_PORT),
        "state": "assigned",
        "game_version": ticket["game_version"],
        "users": [{"id": str(t["user_id"]), "access_key": key, "ip": MM_HOST_IP, "platform": "GOG"}
                  for t, key in zip((host, client), access_keys(host["account_id"], client["account_id"]))],
    }
    for t, other in ((host, client), (client, host)):
        t["phase"] = 1
        t["lobby_id"] = lobby_id
        points = other["points"]
        if other["type"] != t["type"]:      # a casual player may have none; then it counts like an equal opponent
            row = ranked_row(other["account_id"])
            points = row["points"] if row else None
        _pairings[t["account_id"]] = {"type": t["type"], "time": time.time(), "opponent": other["account_id"],
                                      "points": points if t["type"] == "ranked" else None}
    if host["type"] != client["type"]:
        print(f"[MATCHMAKING] {host['type']} meets {client['type']}")
    elif ticket["type"] == "ranked":
        print(f"[MATCHMAKING] ranks {host['rank']} and {client['rank']}, "
              f"after {time.time() - host['created']:.0f} s and {time.time() - client['created']:.0f} s")


_public_info = {}     # { user_id: (visible, worn items) }, until the account is saved again
_chat = {}            # { user_id: messages on their way }, see /chat
_chatting = {}        # { user_id: until when their chat counts as going on }
_temporary_ids = {}   # { temporary ID: user_id }, see temporary_id
_temporary_of = {}    # { user_id: temporary ID }


def public_info(uid):
    """Whether a player wants to be listed as online, and {"avatar", "border", "title"}."""
    if uid not in _public_info:
        data = load_data(uid)
        worn = {"avatar": 40008, "border": 39999, "title": 29999}
        worn.update({v["category"].lower(): v["id"] for v in data.get("equipped_vanity", [])})
        _public_info[uid] = (not data.get("hide_online"), worn)
    return _public_info[uid]


def temporary_id(uid):
    """The number that stands for a player in the online list, until the server restarts. User
    IDs work as passwords, so they can't be in there. It only opens the public pages, and
    works for friend requests and challenges (see TEMPORARY_ID)."""
    if uid in _temporary_of:
        return _temporary_of[uid]
    number = random.randrange(10**16, 7 * 10**16)   # longer than user IDs, and GOG's library takes 56 bits
    _temporary_ids[number] = uid
    _temporary_of[uid] = number
    return number


def is_online(uid):
    return time.time() - _last_seen.get(uid, 0) < PRESENCE_ONLINE_WINDOW


def cached(seconds):
    """Decorator for a function without arguments whose answer may be a little old. With many players,
    it would otherwise be worked out for every single request."""
    def decorate(function):
        kept, lock = [0, None], threading.Lock()

        @functools.wraps(function)
        def wrapper():
            with lock:
                if time.time() >= kept[0]:
                    kept[:] = time.time() + seconds, function()
                return kept[1]
        wrapper.forget = lambda: kept.__setitem__(0, 0)
        return wrapper
    return decorate


@cached(1)
def online_ids():
    return {uid for uid in list(_last_seen) if is_online(uid)}


POLLS_PER_SECOND = 50


def poll_pause(uid):
    """How many seconds the mod should wait before it asks again. Every 2 seconds, unless so many players
    are online that the server would have too much to do; then not more often than every 20 seconds.
    Two who chat with each other don't notice. Older versions of the mod always wait 2 seconds."""
    if time.time() < _chatting.get(uid, 0):
        return 2
    return min(max(2, len(online_ids()) // POLLS_PER_SECOND), 20)


NEW_LAUNCHER = "github.com/Somnia41205"
NOTICE_ID = "1"      # as the number of an invitation; real ones are higher
# The game puts it into: Would you like to play a casual match against <b>...</b>?
NOTICE = ("everyone who has the new launcher?</b>\n\nIt brings ranked play, the Arena, daily quests and opponents when nobody "
          "is online, and it keeps itself up to date. Your account stays.\n\n<b>" + NEW_LAUNCHER + "</b>\n\n"
          "Press No to close this message.<alpha=#00><b>")


def release_is_out():
    """The new launcher can be downloaded: release.py made this file, and it was copied here."""
    return os.path.isfile(os.path.join(STATIC_DIR, "update.json"))


def tell_about_new_launcher(uid):
    """Once: launchers up to v1.0.3 can't update themselves, and all their game can show is an invitation."""
    if USE_SQLITE and release_is_out() and _db.get_user_by_id(uid) and not _sign_in(uid)["told"]:
        queue = _game_invitations_pending.setdefault(uid, [])
        if not any(invitation["inv_id"] == NOTICE_ID for invitation in queue):
            queue.append({"inv_id": NOTICE_ID, "sender_id": "0", "sender_name": NOTICE})


SEARCHING_SHOWN = 10


@cached(1)
def _searching():
    """[(user ID, {"name", "type"})] of players who are looking for a match."""
    with _mm_lock:
        searching = [(t["account_id"], t["type"]) for t in waiting_tickets() if t["account_id"]][:SEARCHING_SHOWN + 1]
    names = {who: _db.get_user_by_id(who) if USE_SQLITE and public_info(who)[0] else None for who, _ in searching}
    return [(who, {"name": names[who]["username"] if names[who] else "", "type": kind}) for who, kind in searching]


def searching_players(uid=None):
    """Who else is looking for a match right now: [{"name", "type"}], without the name of players who don't
    want to be listed. A few are enough to say that it's worth searching."""
    return [player for who, player in _searching() if who != uid][:SEARCHING_SHOWN]


@cached(2)
def online_players():
    """Who is in the game right now and wants to be seen, for the launcher and the game:
    [{"name", "status", "id", "avatar", "border", "title"}]. The id is a temporary one.
    status is "menus", "playing", or "searching:<queue>"."""
    with _mm_lock:
        searching = {t["account_id"]: t["type"] for t in waiting_tickets()}
    players = []
    for uid in list(_last_seen):
        if not is_online(uid):
            continue
        user = _db.get_user_by_id(uid) if USE_SQLITE else None
        if user is None or not public_info(uid)[0]:
            continue
        if uid in searching:
            status = "searching:" + searching[uid]
        else:
            metadata = _presence.get(uid, {}).get("data", {}).get("metadata", "")
            status = "playing" if '"Game"' in metadata else "menus"
        players.append(dict(public_info(uid)[1], name=user["username"], status=status, id=str(temporary_id(uid))))
    return sorted(players, key=lambda p: p["name"].lower())


# ---- Signing in ----
# An account that has been used with a launcher newer than v1.0.3 has a sign-in code. The launcher gets
# it by itself and keeps it; players only need it to sign in on another PC. Accounts without one are
# opened by their user ID, as before. Opponents can see user IDs, so next to a code the ID only works
# at the address where the code was used last: older launchers there go on working.
CODE_LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"    # without those that look alike


def clean_code(text):
    return re.sub(r"[^A-Z0-9]", "", str(text).upper())


def _place(user_id, address):
    return hashlib.sha256(f"{user_id} {address}".encode()).hexdigest()[:16]


def _sign_in(user_id):
    return _db.get_sign_in(user_id) if USE_SQLITE else {"code": None, "code_used_from": None}


def may_use(user, secret, address):
    """Whether secret, a sign-in code or a user ID, opens this account from this address."""
    saved, place = _sign_in(user["id"]), _place(user["id"], address)
    if saved["code"] and clean_code(secret) == saved["code"]:
        if saved["code_used_from"] != place:
            _db.set_sign_in(user["id"], code_used_from=place)
        return True
    return str(secret) == str(user["id"]) and (not saved["code"] or saved["code_used_from"] == place)


def code_of(user, address):
    """The account's sign-in code, a new one if it has none yet."""
    code = _sign_in(user["id"])["code"]
    if not code and USE_SQLITE:
        code = "".join(secrets.choice(CODE_LETTERS) for _ in range(16))
        _db.set_sign_in(user["id"], code=code, code_used_from=_place(user["id"], address))
    return code


def find_user_by_login(username, secret, address):
    """The account with this username if secret opens it, see may_use()."""
    if USE_SQLITE:
        user = _db.get_user_by_username(username)
    else:
        user = next((u for u in _load_users_json()
                     if u.get("username", "").lower() == username.lower()), None)
    return user if user and may_use(user, secret, address) else None


def load_data(user_id=None):
    if USE_SQLITE:
        return _db.load_data(user_id)
    default = {
        "cards": [],
        "decks": [],
        "next_card_id": 100001,
        "currencies": [
            {"currency": {"id": 1, "name": "Gold"}, "amount": 1000, "expiration": []},
            {"currency": {"id": 2, "name": "Scraps"}, "amount": 10000, "expiration": []},
            {"currency": {"id": 3, "name": "Powder"}, "amount": 2000, "expiration": []}
        ],
        "inventory": {},
        "card_packs": {},
        "favourite_card_id": 11210101,
        "favourite_faction": "",
        "accomplishments": []
    }
    # Determine which file to load
    if user_id:
        filepath = _user_data_path(user_id)
    else:
        filepath = DATA_FILE  # fallback for non-user-specific routes
    lock = _get_user_lock(user_id or "default")
    with lock:
        if os.path.exists(filepath):
            with open(filepath, "r") as f:
                saved = json.load(f)
            # Merge: fill in any missing keys from default without overwriting saved data
            changed = False
            for key, val in default.items():
                if key not in saved:
                    saved[key] = val
                    changed = True
            if changed:
                with open(filepath, "w") as f:
                    json.dump(saved, f, indent=2)
            return saved
        # Create new data file from defaults
        with open(filepath, "w") as f:
            json.dump(default, f, indent=2)
    return default

def save_data(data, user_id=None):
    if USE_SQLITE:
        _db.save_data(data, user_id)
        _public_info.pop(int(user_id or 0), None)
        _collection_counts.pop(str(user_id), None)
        return
    if user_id:
        filepath = _user_data_path(user_id)
    else:
        filepath = DATA_FILE
    lock = _get_user_lock(user_id or "default")
    with lock:
        with open(filepath, "w") as f:
            json.dump(data, f, indent=2)

def get_currency(data, currency_id):
    for c in data["currencies"]:
        if c["currency"]["id"] == currency_id:
            return c
    return None

def _get_user_deltas(user_id):
    """Get or create per-user session currency deltas."""
    uid = str(user_id) if user_id else "default"
    if uid not in session_currency_deltas:
        session_currency_deltas[uid] = {1: 0, 2: 0, 3: 0}
    return session_currency_deltas[uid]

def apply_currency_modifications(modifications, user_id=None):
    deltas = _get_user_deltas(user_id)
    for mod in modifications:
        cid = mod["id"]
        if cid in deltas:
            deltas[cid] += mod["amount"]


# ── Reward definitions ───────────────────────────────────────────────────────
# rewards.json is the verbatim GOG-server `/rewards` response captured from the
# live game: 975 entries spanning level_up, rank_up, season_end, accomplishment,
# quest_*, registration, etc. We serve it as-is on GET /rewards, and pay from it.
# It is CDPR's data, so the repo ships an empty one: a host puts the real file
# into the data dir, which is also the only place a packaged host can read it.
REWARDS_FILES = [
    os.path.join(DATA_DIR, "rewards.json"),
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "rewards.json"),
]

_rewards_dump_cache = None

@functools.lru_cache(maxsize=2)
def reward_table(of_seasons):
    """The answer with all rewards, 400 KB for every player who starts the game: (JSON, status, the same
    compressed)."""
    dump = load_rewards_dump()
    # The original ranked rewards belong to the seasons of 2017 and 2018.
    items = [r for r in dump["items"] if r.get("event_type") not in ("rank_up", "season_end", "season_end_elite_vanity")]
    for season in of_seasons:
        items += seasons.reward_definitions(season, dump["items"])
    text = json.dumps({**dump, "items": items, "total_count": len(items)})
    return text, 200, gzip.compress(text.encode())


def load_rewards_dump():
    """Lazy-load the rewards.json dump, caching it for the process lifetime."""
    global _rewards_dump_cache
    if _rewards_dump_cache is None:
        for path in REWARDS_FILES:
            try:
                with open(path, "r", encoding="utf-8-sig") as f:
                    dump = json.load(f)
            except FileNotFoundError:
                continue
            except Exception as e:
                print(f"[REWARDS] Failed to load {path}: {e}")
                continue
            if dump.get("items"):
                print(f"[REWARDS] {len(dump['items'])} definitions from {path}")
                _rewards_dump_cache = dump
                break
        else:
            print("[REWARDS] no reward definitions found: levels, daily tiers and "
                  "challenges will pay nothing")
            _rewards_dump_cache = {"items": [], "total_count": 0,
                                   "limit": 2000, "page_token": "1",
                                   "next_page_token": None}
    return _rewards_dump_cache


def find_reward(event_type, **params):
    """Return the `rewards` block of the matching definition, or None."""
    for entry in load_rewards_dump().get("items", []):
        if entry.get("event_type") != event_type:
            continue
        have = entry.get("event_params") or {}
        if all(have.get(k) == v for k, v in params.items()):
            return entry.get("rewards")
    return None


def roll_reward(block):
    """Pick the options a rewards block pays: everything with chance 1, then
    weighted draws without repetition until all slots are filled."""
    if not block:
        return []
    options = block.get("options") or []
    slots   = block.get("slots") or 1
    picked  = [o for o in options if o.get("chance", 1) >= 1][:slots]
    rest    = [o for o in options if 0 < o.get("chance", 1) < 1]
    while rest and len(picked) < slots:
        choice = random.choices(rest, weights=[o["chance"] for o in rest])[0]
        rest.remove(choice)
        picked.append(choice)
    return [o.get("rewards") or {} for o in picked]


RARITY_BY_NAME = {"Common": 1, "Rare": 2, "Epic": 4, "Legendary": 8}

def _pick_reward_card(card):
    """Resolve a reward card to its full id. The dump names either a fixed
    `card_definition_id` or, for a random card, an optional `card_rarity`."""
    if "card_definition_id" in card:
        return int(card["card_definition_id"])
    pool = load_card_pool()
    rarity = RARITY_BY_NAME.get(card.get("card_rarity"))
    if rarity is None:   # any card: same odds as a keg's non-choosable cards
        rarity = random.choices([1, 2, 4, 8], weights=[76, 20, 3, 1])[0]
    return random.choice(pool[rarity]) * 100 + (1 if card.get("premium") else 0)


NO_GOODS = {"currencies": [], "items": [], "cards": []}
# The last three are the Midwinter Hunt's. Those of the older events can't be won, so everybody has them.
WON_ITEMS = seasons.ranked_items() | {arena.BORDER, arena.TITLE, arena.AVATAR} | {25020, 35020, 45020}

# What an inventory counts, by the original item definition ids. Clients need to know them.
TICKET = 4      # for the Arena, called Mirror Shard in the game
ITEM_DEFINITIONS = {
    1: {"id": 1,
        "item_template": {"id": 1, "name": "Card Keg", "category": "CardPack", "consumable": True},
        "parameters": {"chooseable_count": 1, "non_chooseable_count": 4,
                       "chooseable_restrictions": {"rarity": 2, "premium": False}}},
    TICKET: {"id": TICKET,
             "item_template": {"id": TICKET, "name": "Arena Ticket", "category": "ArenaTicket", "consumable": True},
             "parameters": {}},
}

_granted_item_ids = itertools.count(int(time.time() * 1000))

def owns_vanity(data, item_id):
    """Accounts with a "ranked_items" list have to win those items, in ranked play, the
    Arena and the holiday event. Older and full-collection accounts have no such list and own everything."""
    return item_id not in WON_ITEMS or item_id in data.get("ranked_items", [item_id])


def use_item(data, item_def_id):
    """Take one keg or ticket out of the inventory. Returns False if there is none."""
    inventory, key = data.setdefault("inventory", {}), str(item_def_id)
    if not inventory.get(key):
        return False
    inventory[key] -= 1
    if not inventory[key]:
        del inventory[key]
    return True


def grant_goods(data, rewards):
    """Add everything in `rewards` (a list of reward dicts) to the player's data.

    Returns the goods for the broker: {"currencies": [{id, amount}],
    "items": [{id, item_def_id}], "cards": [{id, card_definition_id, rarity,
    premium}]}. Amounts of the same currency are merged."""
    amounts, items, cards = {}, [], []
    for reward in rewards:
        for curr in (reward.get("currencies") or []):
            amount = curr.get("amount") or curr.get("min_amount") or 0
            if curr.get("step"):    # Arena rewards are a range
                amount = random.randrange(curr["min_amount"], curr["max_amount"] + 1, curr["step"])
            owned  = get_currency(data, curr["id"])
            if owned and amount:
                owned["amount"] += amount
                amounts[curr["id"]] = amounts.get(curr["id"], 0) + amount

        for it in (reward.get("item_definitions") or []):
            item_def_id = int(it["id"])
            # Card kegs are counted in the inventory. Everything else is a
            # border/title/avatar, and every account already owns all of those,
            # except the ones to be won (see owns_vanity).
            if item_def_id == 1:
                inv = data.setdefault("inventory", {})
                inv["1"] = inv.get("1", 0) + 1
            elif item_def_id in WON_ITEMS and item_def_id not in data.get("ranked_items", [item_def_id]):
                data["ranked_items"].append(item_def_id)
            items.append({"id": next(_granted_item_ids), "item_def_id": item_def_id})

        for card in (reward.get("cards") or []):
            for _ in range(int(card.get("amount") or 1)):
                full_id     = _pick_reward_card(card)
                template_id = full_id // 100
                is_premium  = (full_id % 100) == 1
                pool        = load_card_pool()
                rarity      = next((r for r in (8, 4, 2, 1) if template_id in pool.get(r, [])), 1)
                new_id = data["next_card_id"]
                data["next_card_id"] = new_id + 1
                data["cards"].append({
                    "id": new_id,
                    "card_definition": {
                        "id":               full_id,
                        "card_template_id": template_id,
                        "rarity":           rarity,
                        "premium":          is_premium,
                        "is_deleted":       False,
                    },
                    "state": "New",
                })
                cards.append({"id": new_id, "card_definition_id": full_id,
                              "rarity": rarity, "premium": is_premium})
    return {"currencies": [{"id": cid, "amount": a} for cid, a in amounts.items()],
            "items": items, "cards": cards}


def award_match_progress(data, won, rounds_won, xp, daily=True):
    """Give one finished match its XP and crowns, and pay the levels and daily
    rewards reached with them. Changes `data`; returns the before/after values
    and the goods in the form the broker needs. daily=False: no crowns and no
    win of the day."""
    maybe_reset_daily(data)

    xp_before = data.get("experience", 0)
    data["experience"] = xp_before + xp
    level_before, cells_before = compute_level_and_cells(xp_before)
    level_after,  cells_after  = compute_level_and_cells(data["experience"])
    data["level"]        = level_after
    data["filled_cells"] = cells_after

    # Crown pieces = rounds won, up to the end of the current daily tier.
    crowns_before = data.get("crown_pieces_today", 0)
    crowns_after  = max(crowns_before, min(crowns_before + rounds_won * daily, get_crown_cap(crowns_before)))
    data["crown_pieces_today"] = crowns_after
    # "win of the day" only counts actual match wins.
    data["wins_today"] = data.get("wins_today", 0) + (1 if won and daily else 0)

    level_rewards = []
    for level in range(level_before + 1, level_after + 1):
        level_rewards += roll_reward(find_reward("level_up", level=level))
    tier_rewards = []
    for total in range(crowns_before + 1, crowns_after + 1):
        if total in CROWN_TIERS:
            tier_rewards += roll_reward(find_reward("progression_tier_finished",
                                                    daily_progression_stage=CROWN_TIERS.index(total) + 1))
        elif total in SMALL_REWARD_CROWNS:
            tier_rewards += roll_reward(find_reward("progression_small_reward"))

    # XP goes out WITHIN-LEVEL, not as lifetime totals: the client tracks XP in
    # the current level (0..band width) and resets it on a level-up, so totals
    # would make it show about a full level too much per match.
    return {
        "level_goods":   grant_goods(data, level_rewards),
        "tier_goods":    grant_goods(data, tier_rewards),
        "xp_before":     xp_within_level(xp_before),
        "xp_after":      xp_within_level(data["experience"]),
        "level_before":  level_before,
        "level_after":   level_after,
        "cells_before":  cells_before,
        "cells_after":   cells_after,
        "crowns_before": crowns_before,
        "crowns_after":  crowns_after,
        "wins_today":    data["wins_today"],
    }


# ── Daily quests (rules in quests.py) ──────────────────────────────────

_quests_checked = {}   # { user_id: day (UTC) this player got their daily quest check }


def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def quest_book(data):
    """{"active": [{"id", "quest", "value", "date"}], "granted": day, "swapped": day}"""
    return data.setdefault("quests", {"active": [], "granted": "", "swapped": ""})


def add_quest(book, without=None):
    entry = {"id": next(_granted_item_ids), "quest": quests.pick([q["quest"] for q in book["active"]], without),
             "value": 0, "date": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    book["active"].append(entry)
    return entry


def grant_daily_quest(data):
    """One new quest a day, for players who come online with a free slot."""
    book = quest_book(data)
    if book["granted"] == today() or len(book["active"]) >= quests.SLOTS:
        return None
    book["granted"] = today()
    return add_quest(book)


def user_quest(uid, entry, state="active"):
    """A player's daily quest, or their Arena run, as the client expects it."""
    if entry["quest"] == arena.QUEST:
        kind, objectives = "arena", arena.objectives(entry)
    else:
        kind, objectives = "daily_quest", [(quests.objective(entry["quest"]), entry["value"])]
    return {"id": entry["id"], "user_id": int(uid), "state": state,
            "date_created": entry["date"], "date_modified": entry["date"],
            "quest_definition": {"id": entry["quest"], "type": kind},
            "user_quest_objectives": [{"current_value": value,
                                       "current_percentage": value * 100 // objective["value"],
                                       "quest_objective_definition": objective} for objective, value in objectives],
            "global_quest_objectives": []}


def current_deck(data):
    """The deck the player has selected, or None. Accounts from before have several
    marked as current, so the one changed last counts."""
    decks = data.get("decks", [])
    selected = [d for d in decks if d.get("is_current")]
    if selected:
        return max(selected, key=lambda d: d.get("date_modified") or d.get("date_created") or "")
    return decks[0] if decks else None


def deck_faction(data):
    faction = (current_deck(data) or {}).get("faction", "")
    return "NorthernKingdom" if faction == "NorthernRealms" else faction


def profile_wins(data):
    return {faction: data.get("wins", {}).get(faction, 0) for faction in quests.FACTIONS}


def progress_quests(uid, data, mode, won, cards_played, run_completed=False):
    """Count a finished match towards the player's quests and pay the completed ones.
    Returns the changed quests for the broker."""
    if mode not in ("quick", "ranked", "arena"):
        return []
    faction = deck_faction(data)
    book, changed = quest_book(data), []
    for entry in list(book["active"]):
        steps = quests.progress(entry["quest"], mode, won, faction, cards_played, run_completed)
        if not steps:
            continue
        needed = quests.DAILY[entry["quest"]][1]
        entry["value"] = min(needed, entry["value"] + steps)
        change = {"quest": user_quest(uid, entry)}
        if entry["value"] == needed:
            book["active"].remove(entry)
            change = {"quest": user_quest(uid, entry, "complete"),
                      "goods": grant_goods(data, roll_reward(
                          find_reward("quest_complete", quest_definition_id=entry["quest"])))}
        changed.append(change)
    return changed


def grant_quests_to_online_players():
    """A new day has started while people are playing."""
    for uid in list(_rank_ready):
        if _quests_checked.get(uid) == today() or time.time() - _last_seen.get(uid, 0) >= PRESENCE_ONLINE_WINDOW:
            continue
        _quests_checked[uid] = today()
        with _request_lock(uid):
            data = load_data(uid)
            entry = grant_daily_quest(data)
            if entry:
                save_data(data, uid)
        if entry:
            trigger_broker({"type": "quests", "target_user_id": str(uid),
                            "quests": [{"quest": user_quest(uid, entry)}]}, data)


# ── Arena (rules in arena.py) ──────────────────────────────────────────


def arena_pool():
    """The cards the Arena offers, {tier: [template ids]}."""
    load_card_pool()
    pool = {}
    for card, tier in _tier_map.items():
        if card not in arena.SPIES:
            pool.setdefault(tier, []).append(card)
    return pool


def arena_run(data):
    """The player's run if one is going on. A finished one stays in the data until the next."""
    run = data.get("arena")
    return run if run and run["state"] == "active" else None


def start_arena(data):
    """Use a ticket for a new run. Returns the run, or None without a ticket."""
    if not use_item(data, TICKET):
        return None
    data["arena"] = {"id": next(_granted_item_ids), "quest": arena.QUEST, "state": "active",
                     "date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     "deck": [], "offer": arena.offer(arena_pool(), 0),     # full card ids
                     "wins": 0, "losses": 0, "beaten": [], "gaunter": False}
    return data["arena"]


def arena_deck(run):
    """The run's deck as the client expects it."""
    return {"id": run["id"], "user_quest_id": run["id"], "type": "arena",
            "state": "deck_building" if run["offer"] else "ready",
            "card_definitions": [{"id": card} for card in run["deck"]]}


def arena_choice(run):
    """What the player has to choose from next. No action means the deck is complete."""
    if not run["offer"]:
        return {"actions": []}
    return {"actions": [{"type": "select_card_definition", "current_step_id": len(run["deck"]) + 1,
                         "total_steps_count": arena.CARDS + 1,
                         "current_step": {"choice": [{"id": card} for card in run["offer"]], "limit": 1}}]}


def arena_battle_deck(cards):
    """Full card ids, the leader last, as the game's BattleDeck."""
    *cards, leader = [{"TemplateId": card // 100, "IsPremium": card % 100 == 1} for card in cards]
    return {"FactionId": _faction_map[leader["TemplateId"]], "Leader": leader, "Cards": cards, "Name": "Arena"}


def progress_arena(uid, data, won, rounds_won, cards_played, opponent):
    """Count a finished match towards the player's run. Returns the change for the broker."""
    run = arena_run(data)
    if run is None:
        return []
    if won:
        run["wins"] += 1
        run["beaten"].insert(0, opponent)
    elif rounds_won < 2:        # two rounds won without winning the match is a draw
        run["losses"] += 1
    run["gaunter"] = run["gaunter"] or arena.GAUNTER in cards_played
    if run["wins"] < arena.WINS and run["losses"] < arena.LOSSES:
        return [{"quest": user_quest(uid, run)}]
    return [end_arena(uid, data, "complete")]


def end_arena(uid, data, state):
    """Pay the player's run and close it: "complete", or "abandoned" by giving up."""
    run = data["arena"]
    run["state"] = state
    rewards = roll_reward(find_reward("quest_complete_optional_objective",
                                      quest_objective_definition_id=arena.QUEST + 1, value=run["wins"]))
    # The card for 9 wins was premium in the beta. The reward data is from after it.
    rewards = [{**r, "cards": [{**card, "premium": True} for card in r.get("cards") or []]} for r in rewards]
    if state == "complete":
        rewards.append({"item_definitions": [{"id": i} for i in arena.items(run) if not owns_vanity(data, i)]})
    return {"quest": user_quest(uid, run, state), "goods": grant_goods(data, rewards)}


# ── Ranked play (rules in seasons.py) ──────────────────────────────────

_rank_ready = set()   # players whose client has loaded the seasons and can show a season end
_settle_lock = threading.Lock()


def current_season():
    return seasons.season_at(datetime.now(timezone.utc))


def known_seasons():
    """Seasons to tell clients about: they need the last ones to show how a season
    ended, and the next to switch over while the game is open."""
    now = current_season()
    return [seasons.shift(now, n) for n in range(-3, 3)]


def season_reward(season, event_type, **params):
    for entry in seasons.reward_definitions(season, load_rewards_dump().get("items", [])):
        have = entry["event_params"]
        if entry["event_type"] == event_type and all(have[k] == v for k, v in params.items()):
            return roll_reward(entry["rewards"])
    return []


def rank_up_goods(data, season, rank_from, rank_to):
    rewards = []
    for rank in range(rank_from + 1, rank_to + 1):
        rewards += season_reward(season, "rank_up", rank_id=str(rank))
    return grant_goods(data, rewards)


def join_season(uid, data):
    """The player's row of the current season. Whoever is new to the season starts
    with half of the points they had last, and is paid for the ranks that gives.
    Returns (row, goods); the caller must save `data`."""
    season, rows = current_season(), _db.get_rankings(uid)
    if rows and rows[0]["season"] == season:
        return rows[0], NO_GOODS
    points = rows[0]["points"] // 2 if rows else 0
    row = {"season": season, "user_id": int(uid), "points": points, "rank": seasons.rank_for(points),
           "wins": 0, "losses": 0, "draws": 0}
    _db.save_ranking(row)
    return row, rank_up_goods(data, season, 1, row["rank"])


def award_rank_progress(uid, data, won, rounds_won, opponent_points=None, counts=True):
    """Change the points for a finished ranked match and pay the ranks reached.
    counts=False: nothing changes, but the client gets the "no change" it waits for."""
    row, goods = join_season(uid, data)
    before = dict(row)
    if counts:
        result = match_result(won, rounds_won)
        row[{"win": "wins", "draw": "draws", "loss": "losses"}[result]] += 1
        row["points"] = max(0, row["points"] + seasons.points_change(result, row["points"], opponent_points))
        row["rank"] = max(row["rank"], seasons.rank_for(row["points"]))
        _db.save_ranking(row)
    if row["rank"] > before["rank"]:
        reached = rank_up_goods(data, row["season"], before["rank"], row["rank"])
        goods = {kind: goods[kind] + reached[kind] for kind in goods}
    return {"season": {"season_id": row["season"],
                       "score_from": before["points"], "score_to": row["points"],
                       "rank_from": before["rank"], "rank_to": row["rank"]},
            "rank_goods": goods}


CONTINENTS = {continent: countries.split() for continent, countries in {
    "EU": "AD AL AT AX BA BE BG BY CH CY CZ DE DK EE ES FI FO FR GB GG GI GR HR HU IE IM IS IT JE LI LT LU LV MC MD ME "
          "MK MT NL NO PL PT RO RS RU SE SI SJ SK SM UA VA XK",
    "NA": "AG AI AW BB BL BM BQ BS BZ CA CR CU CW DM DO GD GL GP GT HN HT JM KN KY LC MF MQ MS MX NI PA PM PR SV SX TC "
          "TT US VC VG VI",
    "AS": "AE AF AM AZ BD BH BN BT CC CN CX GE HK ID IL IN IO IQ IR JO JP KG KH KP KR KW KZ LA LB LK MM MN MO MV MY NP "
          "OM PH PK PS QA SA SG SY TH TJ TM TR TW UZ VN YE",
    "SA": "AR BO BR CL CO EC FK GF GY PE PY SR UY VE",
    "OC": "AS AU CK FJ FM GU KI MH MP NC NF NR NU NZ PF PG PN PW SB TK TL TO TV UM VU WF WS",
    "AF": "AO BF BI BJ BW CD CF CG CI CM CV DJ DZ EG EH ER ET GA GH GM GN GQ GW KE KM LR LS LY MA MG ML MR MU MW MZ NA "
          "NE NG RE RW SC SD SH SL SN SO SS ST SZ TD TG TN TZ UG YT ZA ZM ZW",
    "AN": "AQ BV GS HM TF",
}.items()}


def continent_of(country):
    return next((c for c, countries in CONTINENTS.items() if country.upper() in countries), "Unknown")


def ranking_record(row, position=0, name="", continental_position=0):
    """A row in the form of the client's RankedLeaderboardRecord."""
    data = load_data(row["user_id"])
    title = next((v["id"] for v in data.get("equipped_vanity", []) if v["category"] == "Title"), None)
    return {"username": name, "score": row["points"], "position": str(position or "-"),
            "level": data.get("level", 1), "rank_id": row["rank"], "wins_count": row["wins"],
            "losses_count": row["losses"], "draws_count": row["draws"], "leaderboard": "all_platforms",
            "platform": "GOG", "continent": data.get("continent", "Unknown"),
            "continental_position": str(continental_position or "-"), "title": title}


_leaderboards = {}      # { (season, continent): (until when it is good enough, rows) }
LEADERBOARD_SECONDS = 5


def leaderboard(season, continent=None):
    until, rows = _leaderboards.get((int(season), continent), (0, None))
    if time.time() >= until:
        rows = _db.leaderboard(season, continent)
        _leaderboards[int(season), continent] = time.time() + LEADERBOARD_SECONDS, rows
    return rows


def ranking_position(season, uid):
    return next((r["position"] for r in leaderboard(season) if r["user_id"] == int(uid)), 0)


def own_ranking_record(row):
    """The bottom row of the leaderboard: also with the position in the player's region."""
    uid, season = row["user_id"], row["season"]
    regional = next((r["position"] for r in leaderboard(season, load_data(uid).get("continent", "Unknown"))
                     if r["user_id"] == uid), 0)
    user = _db.get_user_by_id(uid)
    return ranking_record(row, ranking_position(season, uid), user["username"] if user else "", regional)


def settle_seasons():
    """Pay everybody whose season is over, once. Works from the stored rows, so it
    doesn't matter whether the server was running when the season ended."""
    with _settle_lock:
        unpaid = _db.unpaid_rankings(current_season())
        positions = {s: {r["user_id"]: r["position"] for r in _db.leaderboard(s)} for s in {r["season"] for r in unpaid}}
        for row in unpaid:
            season, uid = row["season"], row["user_id"]
            position = positions[season].get(uid, 0)
            rewards = []
            for rank in range(2, row["rank"] + 1):
                rewards += season_reward(season, "season_end", rank_id=str(rank))
            for last in seasons.TOP_POSITIONS:
                if 0 < position <= last:
                    rewards += season_reward(season, "season_end_elite_vanity", position_to=last)
            with _request_lock(uid):
                data = load_data(uid)
                goods = grant_goods(data, rewards)
                _db.save_ranking({**row, "end_goods": json.dumps(goods)})
                save_data(data, uid)
            print(f"[SEASON] {season} ended for user {uid}: rank {row['rank']}, position {position or '-'}")


def announce_season_ends():
    """Show ended seasons to the players who are in the game and haven't seen it."""
    for row in _db.unannounced_rankings():
        uid, season = row["user_id"], row["season"]
        if uid not in _rank_ready or time.time() - _last_seen.get(uid, 0) >= PRESENCE_ONLINE_WINDOW:
            continue
        _db.set_announced(season, uid)
        if season not in known_seasons():
            continue        # too long ago; the client would refuse a season it doesn't know
        trigger_broker({"type": "season_end", "target_user_id": str(uid), "season_id": season,
                        "user": ranking_record(row, ranking_position(season, uid)),
                        "goods": json.loads(row["end_goods"])}, load_data(uid))


def season_loop():
    while True:
        try:
            settle_seasons()
            announce_season_ends()
            grant_quests_to_online_players()
        except Exception as e:
            print(f"[SEASON] {type(e).__name__}: {e}")
            _db.rollback()
        time.sleep(5)


def ranked_row(uid):
    """The player's row of the current season, None if they aren't in it."""
    rows = _db.get_rankings(uid) if USE_SQLITE else []
    return rows[0] if rows and rows[0]["season"] == current_season() else None


def finish_match(uid, game_id, mode, source, won, rounds_won, xp, opponent_points=None, cards_played=(), opponent=None):
    """Record a finished match, pay it, and tell the player's client. Each match
    pays a player once, also if it is reported twice. Returns False if it was
    already paid. cards_played: the template ids; opponent: {"user_id", "username"}."""
    with _request_lock(uid):
        if USE_SQLITE and uid and game_id and not _db.record_match(
                game_id, uid, mode, source, won, rounds_won):
            print(f"[GAME FINISH] game_id={game_id} user={uid} already paid, ignoring")
            return False
        data = load_data(uid)
        progress = award_match_progress(data, won, rounds_won, xp, daily=mode != "arena")
        if won and mode in ("quick", "ranked"):     # for the profile page
            faction = deck_faction(data)
            data.setdefault("wins", {})[faction] = data.get("wins", {}).get(faction, 0) + 1
        if USE_SQLITE and uid and mode == "ranked":
            counts = source != "client" or server_setting("ranked_ai")
            progress.update(award_rank_progress(uid, data, won, rounds_won, opponent_points, counts))
        run = progress_arena(uid, data, won, rounds_won, cards_played, opponent) if mode == "arena" else []
        progress["quests"] = run + progress_quests(uid, data, mode, won, len(cards_played),
                                                   any(r["quest"]["state"] == "complete" for r in run))
        save_data(data, uid)
    print(f"[GAME FINISH] game_id={game_id} user={uid} mode={mode} won={won} {progress}")
    trigger_broker({"game_id": game_id,
                    "target_user_id": str(uid) if uid else None,
                    **progress}, data)
    return True


def trigger_broker(payload, data):
    """Hand a result to broker.py, which pushes it to the player's client."""
    payload["currency_totals"] = {str(c["currency"]["id"]): c["amount"]
                                  for c in data.get("currencies", [])}
    try:
        import socket as _socket
        s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        s.connect(("127.0.0.1", 8446))
        trigger = json.dumps(payload)
        header = "POST / HTTP/1.1\r\nContent-Length: " + str(len(trigger)) + "\r\n\r\n"
        s.sendall(header.encode() + trigger.encode())
        s.recv(64)
        s.close()
    except Exception as e:
        print(f"[BROKER TRIGGER] Failed: {e}")


# The only requests that take a temporary ID: the public pages of a player, the name, and a friend request.
TEMPORARY_ID = re.compile(r"(?<=/users/)\d+(?=/(?:cards/)?public(?:\?|$))|(?<=[?&]ids=)\d+(?=&|$)|(?<=/friends/)\d+(?=\?|$)")


class Door:
    """How fast players are let in. To start the game takes 25 requests, but to play takes few, so in a rush
    the server makes newcomers wait instead of everybody. The launcher asks again by itself. What somebody
    who is let in has the server do comes only seconds later. That's why their number is limited, and the
    limit follows the delay of all requests."""
    MOST, LEAST = 8.0, 0.3      # players per second

    def __init__(self):
        self.lock, self.rate, self.places, self.last = threading.Lock(), self.MOST, self.MOST, time.monotonic()

    def lets_in(self, delay, now=None):
        with self.lock:
            now = now or time.monotonic()
            passed, self.last = now - self.last, now
            if delay > 0.5:
                self.rate = max(self.LEAST, self.rate * 0.85 ** passed)
            elif delay < 0.2:
                self.rate = min(self.MOST, self.rate + 0.03 * passed)
            self.places = min(self.MOST, self.places + self.rate * passed)
            if self.places < 1:
                return False
            self.places -= 1
            return True


class RequestHandler(BaseHTTPRequestHandler):
    """Every connection has a thread, but only a few of them work at a time. If hundreds did, Python would
    be busy with switching between them. Reading and sending is done outside of that, so that a player
    with a slow connection holds up nobody."""
    timeout = 60    # for each read, so that a silent connection doesn't keep its thread
    WORKING = threading.BoundedSemaphore(8)
    working = False
    delay = 0.0     # how many seconds requests wait for their turn at the moment, smoothed
    door = Door()
    important = False   # doesn't wait for its turn

    def setup(self):
        super().setup()
        self.network, self.wfile, self.connection_file = self.wfile, io.BytesIO(), self.rfile

    def parse_request(self):
        if not super().parse_request():
            return False
        if self.headers.get("Expect", "").lower() == "100-continue":
            self.network.write(b"HTTP/1.1 100 Continue\r\n\r\n")      # the game would wait a second for it
        self.rfile = io.BytesIO(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        if self.important:
            return True
        came = time.monotonic()
        self.WORKING.acquire()
        self.working = True
        waited = time.monotonic() - came
        RequestHandler.delay += (waited - RequestHandler.delay) / 10
        # With many of those, the server would only work for players who have given up.
        return waited < 3 or not self.has_left()

    def has_left(self):
        """Whether the other side has closed the connection already."""
        if isinstance(self.connection, ssl.SSLSocket):
            return False        # from nginx on this machine
        self.connection.settimeout(0)
        try:
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except BlockingIOError:
            return False
        except OSError:
            return True
        finally:
            self.connection.settimeout(self.timeout)

    def handle_one_request(self):
        try:
            super().handle_one_request()
        finally:
            if self.working:
                self.working = False
                self.WORKING.release()

    def finish(self):
        try:
            self.network.write(self.wfile.getvalue())
        finally:
            self.connection_file.close()
            self.network.close()

    def full(self):
        """Answers that there is no room at the moment, if that's so."""
        if self.door.lets_in(self.delay):
            return False
        self.send_json({"error": "Very many players want to play right now. Try again in a minute"}, status=503)
        return True


class GwentHandler(RequestHandler):
    new_launcher = False    # this route is the one of launchers up to v1.0.3

    def match_address(self, lobby):
        """Where this player finds the relay."""
        return lobby["endpoint"]

    def address(self):
        """Where the request comes from. nginx, on this machine, says whom it is asking for."""
        address = self.client_address[0]
        return self.headers.get("X-Real-IP", address) if address == "127.0.0.1" else address

    def parse_request(self):
        """Puts the user ID in the place of a temporary one. The answer gets the temporary one again."""
        self.hidden_id = None
        if not super().parse_request():
            return False
        m = TEMPORARY_ID.search(self.path)
        uid = m and _temporary_ids.get(int(m.group()))
        if uid:
            self.hidden_id = (str(uid).encode(), m.group().encode())
            self.path = self.path[:m.start()] + str(uid) + self.path[m.end():]
        return True

    def log_message(self, format, *args):
        # Sign-in codes and tokens don't belong in a log. Players share it when they ask for help.
        if "/token" in self.path:
            return
        print(f"{self.command} {self.path} - {args[0]}")

    def send_json(self, obj, status=200):
        self.send_text(json.dumps(obj), status)

    def send_text(self, text, status=200, zipped=None):
        """JSON that is text already. zipped: the same compressed, if that is there already."""
        body = text.encode()
        if self.hidden_id:
            body = body.replace(*self.hidden_id)
        small = len(body) > 2000 and "gzip" in self.headers.get("Accept-Encoding", "")
        if small:
            body = zipped or gzip.compress(body, 1)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if small:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", len(body))
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    def collection_response(self, items):
        return {"items": items, "total_count": len(items), "limit": 100, "page_token": "", "next_page_token": ""}

    def get_user_products(self):
        return json.loads('{"items":[],"total_count":0,"limit":"9223372036854775807","page_token":1,"next_page_token":null}')

    def get_shop_products(self):
        products = {
            "items": [
                {
                    "id": "49085943257433578",
                    "platform_specific_id": None,
                    "platform": "GOG",
                    "consumable": True,
                    "country": None,
                    "prices": [{"currency": "VIRTUAL", "price": 100, "display_price": "100",
                                "available_from": "2010-01-01T01:00:00+0000",
                                "available_to": "2077-01-01T01:00:00+0000", "type": "normal"}],
                    "image_url": "",
                    "translated_product_info": {"language": "en-US", "name": "Gwent Card Keg",
                                                "description": "A keg containing 5 cards.",
                                                "category_name": "Card Packs"},
                    "items": [{"item_id": 1, "count": 1, "type": "inventory_item"}],
                    "category": {"id": "CardPacks"}
                },
                {
                    "id": "317845682944953259",
                    "platform_specific_id": None,
                    "platform": "GOG",
                    "consumable": True,
                    "country": None,
                    "prices": [{"currency": "VIRTUAL", "price": 100, "display_price": "100",
                                "available_from": "2010-01-01T01:00:00+0000",
                                "available_to": "2077-01-01T01:00:00+0000", "type": "normal"}],
                    "image_url": "",
                    "translated_product_info": {"language": "en-US", "name": "500 Meteorite Powder",
                                                "description": "Transmute cards to premium.",
                                                "category_name": "Powder"},
                    "items": [{"item_id": 3, "count": 500, "type": "inventory_currency"}],
                    "category": {"id": "Gems"}
                },
                {
                    "id": "1000000",
                    "platform_specific_id": None,
                    "platform": "GOG",
                    "consumable": True,
                    "country": None,
                    "prices": [{"currency": "VIRTUAL", "price": 150, "display_price": "150",
                                "available_from": "2010-01-01T01:00:00+0000",
                                "available_to": "2077-01-01T01:00:00+0000", "type": "normal"}],
                    "image_url": "",
                    "translated_product_info": {"language": "en-US", "name": "Mirror Shard",
                                                "description": "A ticket for one Arena run.",
                                                "category_name": "Arena"},
                    "items": [{"item_id": TICKET, "count": 1, "type": "inventory_item"}],
                    "category": {"id": "ArenaTickets"}
                }
            ],
            "limit": "9223372036854775807",
            "page_token": 1,
            "next_page_token": None
        }
        # The game shows the Arena when tickets are for sale. A draft needs the card data.
        if not arena_pool():
            products["items"].pop()
        products["total_count"] = len(products["items"])
        return products

    def handle_transaction(self, body, uid=None):
        try:
            products = body.get("products", [])
            data = load_data(uid)

            catalog = {p["id"]: p for p in self.get_shop_products()["items"]}
            total_price = 0
            for p in products:
                product = catalog.get(str(p.get("product_id")))
                if product is None:
                    self.send_json({"error": "unknown_product",
                                    "error_description": f"Unknown product {p.get('product_id')}"}, status=404)
                    return
                total_price += product["prices"][0]["price"] * int(p.get("count", 1))

            gold = get_currency(data, 1)
            if gold["amount"] < total_price:
                # The client refreshes its balance on this error code.
                self.send_json({"error": "invalid_currency_amount",
                                "error_description": "Not enough ore"}, status=400)
                return
            gold["amount"] -= total_price

            # Deliver what the product contains: kegs or a currency.
            for p in products:
                for item in catalog[str(p["product_id"])]["items"]:
                    count = item["count"] * int(p.get("count", 1))
                    if item["type"] == "inventory_currency":
                        get_currency(data, item["item_id"])["amount"] += count
                    else:
                        inventory = data.setdefault("inventory", {})
                        key = str(item["item_id"])
                        inventory[key] = inventory.get(key, 0) + count
            save_data(data, uid)

            transaction_id = int(time.time() * 1000)
            self.send_json({
                "transaction": {
                    "id": transaction_id,
                    "user_id": str(uid or "50069134988124048"),
                    "user_tracking_number": str(transaction_id),
                    "date_started": "2026-02-22T00:00:00+0000",
                    "date_modified": "2026-02-22T00:00:00+0000",
                    "state": "Finished",
                    "reason": None,
                    "total_price": total_price,
                    "currency": "VIRTUAL",
                    "country": None,
                    "products": [
                        {
                            "id": i + 1,
                            "platform_product": {
                                "product_id": p.get("product_id", 0),
                                "platform": "GOG",
                                "platform_specific_id": None,
                                "image_url": ""
                            },
                            "count": p.get("count", 1)
                        }
                        for i, p in enumerate(products)
                    ]
                },
                "platform_payload": {
                    "order_id": str(transaction_id),
                    "checkout_url": None,
                    "signed_offers": []
                }
            })
        except Exception as e:
            print(f"Transaction error: {e}")
            self.send_response(500)
            self.end_headers()

    # --- GET ---
    def send_static(self, path):
        """Answers that are the same for everyone. False if path has none."""
        if path == "/item_definitions":
            self.send_json(self.collection_response(list(ITEM_DEFINITIONS.values())))
            return True
        for pattern, name in STATIC_FILES:
            m = re.match(pattern, self.headers.get("Host", "") + path)
            if not m:
                continue
            name = name or m.group(1)
            file = os.path.join(STATIC_DIR, *name.split("/"))
            if ".." in name or not os.path.isfile(file):
                break
            with open(file, encoding="utf-8") as f:
                self.send_text(f.read())
            return True
        return False

    @_one_at_a_time_per_user
    def do_GET(self):
        path = self.path.split("?")[0]
        if self.send_static(path):
            return
        uid = _extract_user_id(path)

        # ---- Who is online (launcher) ----
        if path == "/online":
            players = online_players()
            first = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("first")
            if first:       # the launcher has no room for more; whoever is searching comes first
                players = sorted(players, key=lambda p: not p["status"].startswith("searching"))[:int(first[0])]
            self.send_json({"players": players, "count": len(online_players()), "searching": searching_players()})
            return

        data = load_data(uid)

        # NOTE: More specific routes must come before less specific ones.
        # e.g. /cards/public before /cards, /public (host-aware) before generic /public

        # ---- Settings of this server (mod) ----
        if path == "/settings":
            self.send_json({"ranked_ai": server_setting("ranked_ai"), "holiday": holiday_season()})
            return

        # ---- GOG Auth API (auth.gog.com) ----
        # GET /token — returns fake OAuth token; extracts user_id from the
        # incoming refresh_token (format: "privateserver_{user_id}"), or checks
        # username + sign-in code or user ID when the mod signs in directly.
        if path == "/token":
            import base64 as _b64
            from urllib.parse import urlparse, parse_qs as _parse_qs
            qs = _parse_qs(urlparse(self.path).query)
            incoming_refresh = qs.get("refresh_token", [""])[0]
            if qs.get("grant_type") == ["password"]:
                user = find_user_by_login(qs.get("username", [""])[0], qs.get("password", [""])[0], self.address())
                if user is None:
                    print(f"[AUTH] sign-in refused for {qs.get('username')}")
                    self.send_json({"error": "invalid_grant"}, status=401)
                    return
                incoming_refresh = f"privateserver_{user['id']}"
                if _sign_in(user["id"])["code"]:
                    incoming_refresh += "_" + _place(_sign_in(user["id"])["code"], "token")
            # Extract user_id from the "privateserver_{user_id}" token. Launchers up to v1.0.3 make it
            # themselves. With a code there is a proof behind it, so the ID alone isn't enough.
            m = re.match(r"^privateserver_(\d+)(?:_(\w+))?$", incoming_refresh)
            if m:
                user_id, code = m.group(1), _sign_in(m.group(1))["code"]
                if code and m.group(2) != _place(code, "token") and not may_use({"id": user_id}, user_id, self.address()):
                    print(f"[AUTH] refused: {user_id} has a sign-in code and is used elsewhere")
                    self.send_json({"error": "invalid_grant"}, status=401)
                    return
                if not self.new_launcher:
                    tell_about_new_launcher(int(user_id))
            else:
                user_id = str(uid or "50069134988124048")
            # Build a fake JWT with user_id in the 'sub' claim —
            # the SDK parses the access_token as a JWT to extract user_id
            jwt_header = _b64.urlsafe_b64encode(json.dumps({"alg":"HS256","typ":"JWT"}).encode()).rstrip(b"=").decode()
            jwt_payload = _b64.urlsafe_b64encode(json.dumps({
                "sub": user_id,
                "iat": int(time.time()),
                "exp": int(time.time()) + 3600,
                "jti": secrets.token_hex(16)
            }).encode()).rstrip(b"=").decode()
            jwt_sig = _b64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
            fake_access = f"{jwt_header}.{jwt_payload}.{jwt_sig}"
            # Echo back the same refresh token so the SDK keeps using it
            fake_session = str(abs(hash(time.time())) % (10**19))
            self.send_json({
                "access_token": fake_access,
                "refresh_token": incoming_refresh if incoming_refresh else f"privateserver_{user_id}",
                "token_type": "bearer",
                "expires_in": 3600,
                "session_id": fake_session,
                "user_id": user_id
            })
            return

        # ---- GOG Users API (users.gog.com) ----
        # GET /users?ids=<id1>,<id2>  — returns user profile info from users.json
        # GET /users?username=<name> — the search in the contacts window. Friends and recent
        # opponents know each other's ID anyway; for everyone else it is a temporary one.
        if path == "/users":
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            requested_ids = []
            if "ids" in qs:
                requested_ids = [i.strip() for i in qs["ids"][0].split(",")]
            found = _db.get_user_by_username(qs["username"][0].strip()) if "username" in qs and USE_SQLITE else None
            if found:
                me = int(_extract_uid_from_jwt(self.headers.get("Authorization", "")) or 0)
                known = found["id"] in _friends.get(me, {}) or any(o["user_id"] == found["id"] for o in _recent_opponents.get(me, []))
                if found["id"] != me:
                    requested_ids = [found["id"]]
                    if not known:
                        self.hidden_id = (str(found["id"]).encode(), str(temporary_id(found["id"])).encode())

            # Load all known users
            all_users = _load_users_json()
            users_by_id = {str(u["id"]): u for u in all_users}

            items = []
            for rid in requested_ids:
                user_cfg = users_by_id.get(str(rid))
                if user_cfg:
                    avatar_img = user_cfg.get("avatar_image_id", "")
                    # SDK requires all avatar fields to be present (even if empty strings)
                    dummy_img = avatar_img or "00000000000000000000000000000000000000000000000000000000000000000000"
                    base_url = f"https://images.gog.com/{dummy_img}"
                    avatar_block = {
                        "gog_image_id": dummy_img,
                        "small": f"{base_url}_avs.jpg",
                        "small_2x": f"{base_url}_avs2.jpg",
                        "medium": f"{base_url}_avm.jpg",
                        "medium_2x": f"{base_url}_avm2.jpg",
                        "large": f"{base_url}_avl.jpg",
                        "large_2x": f"{base_url}_avl2.jpg",
                        "sdk_img_32": f"{base_url}_sdk_img32.jpg",
                        "sdk_img_64": f"{base_url}_sdk_img64.jpg",
                        "sdk_img_184": f"{base_url}_sdk_img184.jpg",
                        "menu_small": f"{base_url}_menu_user_av_small.jpg",
                        "menu_small_2": f"{base_url}_menu_user_av_small2.jpg",
                        "menu_big": f"{base_url}_menu_user_av_big.jpg",
                        "menu_big_2": f"{base_url}_menu_user_av_big2.jpg"
                    }
                    items.append({
                        "id": str(rid),
                        "username": user_cfg.get("username", "Player"),
                        "created_date": user_cfg.get("created_date", "2017-01-01T00:00:00+00:00"),
                        "avatar": avatar_block,
                        "is_employee": False,
                        "tags": ["playgwent"]
                    })

            # The SDK's GetUsersInfoListener tries "items" first, then falls
            # back to parsing the whole response as a single user object.
            # Return the single-user format when only one ID was requested.
            if len(items) == 1:
                self.send_json(items[0])
            else:
                self.send_json({
                    "total_count": len(items),
                    "limit": 250,
                    "items": items
                })
            return

        # ---- Cards ----
        # /users/{id}/cards/public  — MUST be before /users/{id}/cards
        if re.match(r"^/users/\d+/cards/public$", path):
            any_counts, non_premium_counts, premium_counts = collection_counts(uid, data)
            favourite_card_id = data.get("favourite_card_id", 11210101)
            favourite_faction_id = data.get("favourite_faction") or "Neutral"
            self.send_json({
                "collection": {
                    "any":         any_counts,
                    "non_premium": non_premium_counts,
                    "premium":     premium_counts
                },
                "favourite_card": {"card_definition": {"id": favourite_card_id}},
                "favourite_faction": favourite_faction_id
            })

        elif re.match(r"^/users/\d+/cards$", path):
            if USE_SQLITE and data.cards_text is not None:      # as it is in the database
                empty = json.dumps(self.collection_response([])).replace('"total_count": 0', '"total_count": %d'
                                                                        % data.cards_text.count('"card_definition": '))
                self.send_text(empty.replace('"items": []', '"items": ' + data.cards_text, 1))
            else:
                self.send_json(self.collection_response(data["cards"]))

        # ---- Decks ----
        elif re.match(r"^/users/\d+/decks$", path):
            self.send_json(self.collection_response(data["decks"]))

        # ---- Currencies ----
        elif re.match(r"^/users/\d+/currencies$", path):
            deltas = _get_user_deltas(uid)
            for c in data["currencies"]:
                cid = c["currency"]["id"]
                if cid in deltas:
                    c["amount"] = max(0, c["amount"] + deltas[cid])
            # Reset this user's deltas
            if any(deltas.values()):
                session_currency_deltas[str(uid) if uid else "default"] = {1: 0, 2: 0, 3: 0}
                save_data(data, uid)
            self.send_json(self.collection_response(data["currencies"]))

        # ---- Shop ----
        elif re.match(r"^/platforms/GOG/products$", path):
            self.send_json(self.get_shop_products())
            
        elif re.match(r"^/users/\d+/seasons$", path):
            rows = _db.get_rankings(uid) if USE_SQLITE else []
            _rank_ready.add(int(uid))
            self.send_json(self.collection_response(
                [{"season_id": r["season"], "rank_id": r["rank"], "leaderboard": "all_platforms"} for r in rows]))

        # ---- What many players wear, for contact lists of more than five ----
        elif path == "/users/public":
            from urllib.parse import urlparse, parse_qs
            wanted = parse_qs(urlparse(self.path).query).get("user_ids", [""])[0].split(",")
            self.send_json(self.collection_response([
                {"user_id": number, "public_profile_hidden": False, "platform": "GOG", "equipped": [
                    {"id": item, "item_definition": {"id": item, "item_template": {
                        "id": item, "name": "", "category": kind.capitalize(), "consumable": False}, "parameters": {}},
                     "state": "Equipped", "user_id": number}
                    for kind, item in public_info(_temporary_ids.get(number, number))[1].items()]}
                for number in (int(w) for w in wanted if w.isdigit())]))

        # ---- Public profile — host-aware, must distinguish profile vs rankings/inventory ----
        elif re.match(r"^/users/\d+/public$", path):
            host = self.headers.get("Host", "")
            print(f"[DEBUG /public] uid={uid} host={host}")
            if "profile" in host:
                maybe_reset_daily(data)
                self.send_json({
                    "id": str(uid or "50069134988124048"),
                    "progress_bar": {"level": data.get("level", 1), "crown_pieces": data.get("crown_pieces_today", 0)},
                    "accomplishments": data.get("accomplishments", []),
                    "stats": {
                        "wins": profile_wins(data),
                        "ggs_sent_count": data.get("ggs_sent", 0),
                        "ggs_received_count": data.get("ggs_received", 0)
                    },
                    "public_profile_hidden": False,
                    "platform": "GOG"
                })
            elif "inventory" in host:
                equipped_vanity = data.get("equipped_vanity", [
                    {"id": 40008, "category": "Avatar"},
                    {"id": 39999, "category": "Border"},
                    {"id": 29999, "category": "Title"},])
                equipped = []
                for v in equipped_vanity:
                    equipped.append({
                        "id": v["id"],
                        "item_definition": {
                            "id": v["id"],
                            "item_template": {
                                "id": v["id"],
                                "name": "",
                                "category": v["category"],
                                "consumable": False
                            },
                            "parameters": {}
                        },
                        "state": "Equipped",
                        "user_id": str(uid or "50069134988124048")
                    })
                self.send_json({"equipped": equipped})
            else:
                # rankings + inventory domains
                rows = _db.get_rankings(uid) if USE_SQLITE else []
                season = current_season()
                current = next((r for r in rows if r["season"] == season), {"rank": 1, "season": season})
                best = max(rows, key=lambda r: (r["rank"], r["season"]), default=current)
                self.send_json({
                    "current_season": {"rank_id": current["rank"], "season_id": current["season"]},
                    "best_season": {"rank_id": best["rank"], "season_id": best["season"]}
                })
                
        # Bare user lookup — seawolf-profile login check
        elif re.match(r"^/users/\d+$", path):
            maybe_reset_daily(data)
            now        = datetime.now(timezone.utc)
            end_of_day = now.replace(hour=23, minute=59, second=59, microsecond=0)
            expires_in = int((end_of_day - now).total_seconds())
            self.send_json({
                 "id": str(uid or "50069134988124048"),
                        # within-level XP, matching the semantics ProfileManager
                        # stores from the match-end profile_progress notification
                        "experience": xp_within_level(data.get("experience", 0)),
                        "progress_bar": {
                            "level":        data.get("level", 1),
                            "filled_cells": data.get("filled_cells", 0),
                            "wins_count":   data.get("wins_today", 0),
                            "date_created": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "date_expires": end_of_day.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "expires_in":   expires_in,
                            "crown_pieces": data.get("crown_pieces_today", 0),
                        },
                        "accomplishments": data.get("accomplishments", []),
                        "stats": {
                            "wins": profile_wins(data),
                            "ggs_sent_count": data.get("ggs_sent", 0),
                            "ggs_received_count": data.get("ggs_received", 0)
                        },
                        "equipped_items": [
                            {
                                "id": 40008,
                                "item_definition": {
                                    "id": 40008,
                                    "item_template": {
                                        "id": 40008,
                                        "name": "Default Avatar",
                                        "category": "Avatar",
                                        "consumable": False
                                    },
                                    "parameters": {}
                                },
                                "state": "Equipped",
                                "user_id": str(uid or "50069134988124048")
                            }
                        ],
                        "public_profile_hidden": False,
                        "platform": "GOG"
                    })

        # ---- Ranked seasons ----
        elif re.match(r"^/rankings/seasons$", path):   # ?is_current=1
            self.send_json(self.collection_response([seasons.describe(current_season())]))

        elif re.match(r"^/seasons$", path):
            self.send_json(self.collection_response([seasons.describe(s) for s in known_seasons()]))

        elif USE_SQLITE and re.match(r"^/seasons/\d+/leaderboards/\w+/users$", path):
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            number = lambda key, default: max(1, int(qs.get(key, [default])[0]))
            limit, page = number("limit", 100), number("page", 1)
            rows = leaderboard(path.split("/")[2], qs.get("continent", [None])[0])
            shown = rows[(page - 1) * limit:page * limit]
            self.send_json({"items": [ranking_record(r, r["position"], r["username"]) for r in shown],
                            "total_count": len(rows), "limit": limit, "page_token": str(page),
                            "next_page_token": str(page + 1) if page * limit < len(rows) else None})

        elif USE_SQLITE and re.match(r"^/seasons/\d+/users/\d+$", path):
            season, who = int(path.split("/")[2]), int(path.split("/")[4])
            row = next((r for r in _db.get_rankings(who) if r["season"] == season), None)
            if row:
                self.send_json(own_ranking_record(row))
            else:
                self.send_json({"error": "not in this season"}, status=404)

        # ---- Quests (gwent-quests.gog.com) ----
        # These must be answered: a timeout here signs the player out.
        elif re.match(r"^/quest_definitions$", path):
            self.send_json(self.collection_response([quests.definition(q) for q in quests.DAILY]))

        elif re.match(r"^/users/\d+/quests$", path):   # ?state=active, when signing in
            _quests_checked[int(uid)] = today()
            if grant_daily_quest(data):
                save_data(data, uid)
            active = quest_book(data)["active"] + ([data["arena"]] if arena_run(data) else [])
            self.send_json(self.collection_response([user_quest(uid, q) for q in active]))

        elif re.match(r"^/users/\d+/quests/\d+$", path):
            number, run = int(path.split("/")[-1]), data.get("arena")
            entry = next((q for q in quest_book(data)["active"] if q["id"] == number), None)
            if entry:
                self.send_json(user_quest(uid, entry))
            elif run and run["id"] == number:       # also just finished, after a match
                self.send_json(user_quest(uid, run, run["state"]))
            else:
                self.send_json({"error": "no such quest"}, status=404)

        # ---- Arena: the deck of the current run ----
        elif re.match(r"^/users/\d+/quest_decks$", path):      # ?user_quest_id=
            self.send_json(self.collection_response([arena_deck(data["arena"])] if arena_run(data) else []))

        elif arena_run(data) and re.match(r"^/users/\d+/quest_decks/\d+/building$", path):
            self.send_json(arena_choice(data["arena"]))

        elif path == "/arena/opponent":     # a deck for the AI (mod)
            self.send_json(arena_battle_deck(arena.random_deck(arena_pool())))

        # ---- User products / payment methods ----
        elif re.match(r"^/users/\d+/products$", path):
            self.send_json(self.get_user_products())

        elif re.match(r"^/users/\d+/platforms/GOG/payment_methods$", path):
            self.send_json({"items": {}})

        # ---- User items (inventory / kegs) ----
        elif re.match(r"^/users/\d+/items$", path):
            inventory = data.get("inventory", {})
            items = []
            for item_id, count in inventory.items():
                for i in range(count):
                    items.append({
                        "id": int(item_id) * 1000 + i + 1,
                        "item_definition": ITEM_DEFINITIONS[int(item_id)],
                        "state": "New",
                        "user_id": int(uid or "50069134988124048")
                    })
            equipped_vanity = data.get("equipped_vanity", [
                {"id": 40008, "category": "Avatar"},
                {"id": 39999, "category": "Border"},
                {"id": 29999, "category": "Title"},])
            equipped_ids = {v["id"] for v in equipped_vanity}
            for v in VANITY_ITEMS:
                if not owns_vanity(data, v["id"]):
                    continue
                items.append({
                    "id": v["id"],
                    "item_definition": {
                        "id": v["id"],
                        "item_template": {
                            "id": v["id"],
                            "name": "",
                            "category": v["category"],
                            "consumable": False
                        },
                        "parameters": {}
                    },
                    "state": "Equipped" if v["id"] in equipped_ids else "New",
                    "user_id": int(uid or "50069134988124048")
                })

            self.send_json(self.collection_response(items))

        # ---- Card pack contents ----
        elif re.match(r"^/user(s)?/\d+/card_packs/\d+$", path):
            pack_id = path.split("/")[-1]
            packs = data.get("card_packs", {})
            pack = packs.get(str(pack_id), None)
            if pack:
                self.send_json({
                    "id": int(pack_id),
                    "non_choosable_card_definitions": [{"id": c, "is_hidden": False} for c in pack["non_choosable"]],
                    "choosable_card_definitions": [{"id": c, "is_hidden": False} for c in pack["choosable"]],
                    "date_created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
                })
            else:
                non_ch, ch = generate_keg_cards()
                self.send_json({
                    "id": int(pack_id),
                    "non_choosable_card_definitions": [{"id": c, "is_hidden": False} for c in non_ch],
                    "choosable_card_definitions": [{"id": c, "is_hidden": False} for c in ch],
                    "date_created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
                })
                
        # ---- Reward definitions (fetched once on login) ----
        # Serve the full GOG-server dump verbatim. RewardDefinitionsHolder
        # initialises from this once at login and the challenge-selection menu
        # reads the per-accomplishment payouts from it.
        # Matchmaking — poll ticket
        elif re.match(r"^/tickets/\d+$", path):
            ticket_id = int(path.split("/")[-1])
            with _mm_lock:
                ticket = _mm_tickets.get(ticket_id)
                if ticket:
                    ticket["last_poll"] = time.time()
                    if ticket["phase"] == 0:
                        pair_if_possible(ticket)
                lobby = _mm_lobbies.get(ticket["lobby_id"]) if ticket and ticket["lobby_id"] else None
            if ticket is None:
                self.send_response(404)
                self.end_headers()
                return
            # Find this ticket's access_key from the lobby users list
            access_key = None
            if lobby:
                for u in lobby.get("users", []):
                    if str(u["id"]) == str(ticket["user_id"]):
                        access_key = u["access_key"]
                        break
            resp = {
                "id": ticket["id"],
                "game_version": ticket["game_version"],
                "type": ticket["type"],
                "platform": ticket["platform"],
                "phase": ticket["phase"],
                "lobby_id": ticket["lobby_id"],
                "endpoint": self.match_address(lobby) if lobby else None,
                "access_key": access_key,
            }
            self.send_json(resp)
            return

        # Matchmaking — get lobby
        elif re.match(r"^/lobbies/\d+$", path):
            lobby_id = int(path.split("/")[-1])
            with _mm_lock:
                lobby = _mm_lobbies.get(lobby_id)
            if lobby is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_json(dict(lobby, endpoint=self.match_address(lobby)))
            return

        # Friend invite — get invitation status
        elif re.match(r"^/invitations/\d+$", path):
            inv_id = int(path.split("/")[-1])
            auth = self.headers.get("Authorization", "")
            caller_uid = _extract_uid_from_jwt(auth)
            with _mm_lock:
                inv = _mm_invitations.get(inv_id)
                if inv is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                # Return caller-specific access_key from the lobby
                access_key = None
                if inv["lobby_id"]:
                    lobby = _mm_lobbies.get(inv["lobby_id"])
                    if lobby:
                        for u in lobby.get("users", []):
                            if str(u["id"]) == str(caller_uid):
                                access_key = u["access_key"]
                                break
                resp = {
                    "id": inv["id"],
                    "game_version": inv["game_version"],
                    "user_id": inv["user_id"],
                    "invited_user_id": inv["invited_user_id"],
                    "lobby_id": inv["lobby_id"],
                    "access_key": access_key,
                    "confirmation_owner": inv["confirmation_owner"],
                    "confirmation_invited": inv["confirmation_invited"],
                    "declined_by": inv["declined_by"],
                    "endpoint": self.match_address(inv) if inv.get("endpoint") else None,
                    "date_created": inv.get("date_created"),
                }
            print(f"[FriendInvite] GET /invitations/{inv_id} caller={caller_uid} -> access_key={access_key}")
            self.send_json(resp)
            return


        # Friends list (Galaxy SDK)
        elif re.match(r"^/users/\d+/friends", path):
            owner_id = int(path.split("/")[2])
            friends_map = _friends.get(owner_id, {})
            items = []
            for fid, status in friends_map.items():
                if status != 2:  # Only return accepted friends
                    continue
                # Look up username from users table
                user_info = _db.get_user_by_id(fid) if USE_SQLITE else None
                username = user_info["username"] if user_info else ""
                items.append({"user": {"id": str(fid), "username": username}})
            self.send_json({"items": items, "total_count": len(items)})
            return

        # The opponents beaten in the current Arena run. The client asks for more pages
        # until it has as many as it has wins, or gets an empty one.
        elif re.match(r"^/users/\d+/opponents", path) and "game_type=arena" in self.path:
            from urllib.parse import urlparse, parse_qs
            first_page = parse_qs(urlparse(self.path).query).get("page", ["1"]) == ["1"]
            beaten = data["arena"]["beaten"] if data.get("arena") and first_page else []
            self.send_json({"items": [{**o, "platform": "GOG", "player_result": "win"} for o in beaten]})

        # Recent opponents (games-log)
        elif re.match(r"^/users/\d+/opponents", path):
            caller_uid = int(path.split("/")[2])
            opps = _recent_opponents.get(caller_uid, [])
            limit = 5
            qs = self.path.split("?")[1] if "?" in self.path else ""
            for p in qs.split("&"):
                if p.startswith("limit="):
                    try: limit = int(p.split("=")[1])
                    except: pass
            # Fill in missing usernames from DB
            filled = []
            for o in opps[:limit]:
                if not o.get("username") and USE_SQLITE:
                    row = _db.get_user_by_id(o["user_id"])
                    if row:
                        o = dict(o, username=row["username"])
                filled.append(o)
            self.send_json({"items": filled})
            return

        elif re.match(r"^/rewards$", path):
            self.send_text(*reward_table(tuple(known_seasons())))

        # ---- Debug: grant all cards ----
        elif re.match(r"^/debug/grant_all_cards$", path):
            pool = load_card_pool()
            from collections import Counter
            existing_counts = Counter(c["card_definition"]["id"] for c in data["cards"])
            new_cards = []

            def add_card(template_id, rarity, premium, copies=1):
                full_id = template_id * 100 + (1 if premium else 0)
                have = existing_counts[full_id]
                for _ in range(max(0, copies - have)):
                    new_id = data["next_card_id"]
                    data["next_card_id"] += 1
                    new_cards.append({
                        "id": new_id,
                        "card_definition": {
                            "id": full_id,
                            "card_template_id": template_id,
                            "rarity": rarity,
                            "premium": premium,
                            "is_deleted": False
                        },
                        "state": "New"
                    })
                    existing_counts[full_id] += 1

            for rarity, template_ids in pool.items():
                is_bronze = rarity in (1, 2)  # Common/Rare = bronze; Epic/Legendary = silver/gold
                copies_standard = 3 if is_bronze else 1
                copies_premium = 3 if is_bronze else 1

                for template_id in template_ids:
                    add_card(template_id, rarity, premium=False, copies=copies_standard)
                    add_card(template_id, rarity, premium=True,  copies=copies_premium)

            data["cards"].extend(new_cards)
            save_data(data, uid)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(f"Granted {len(new_cards)} cards. Collection now has {len(data['cards'])} total.".encode())

        # ---- Remote config for GOGGalaxySDK ----
        elif re.match(r"^/components/GOGGalaxySDK/clients/\d+$", path):
            self.send_json({
                "version": "1.113.0",
                "content": {
                    "broker": {"ssl": False, "host": SERVER_IP, "port": 8445},
                    "broker_enabled": True,
                    "remote_configuration_enabled": False,
                    "logging_appenders": [],
                    "user_overrides": []
                },
                "bases": []
            })

        # ---- Remote config for GOGGalaxyCommunicationService ----
        elif re.match(r"^/components/GOGGalaxyCommunicationService/clients/\d+$", path):
            self.send_json({
                "version": "1.0.0",
                "content": {
                    "broker": {"ssl": False, "host": SERVER_IP, "port": 8445},
                    "broker_enabled": True,
                    "remote_configuration_enabled": False,
                    "logging_appenders": [],
                    "user_overrides": []
                },
                "bases": []
            })

        # --- Stub endpoints for Galaxy SDK social features ---
        # These are called during login; returning empty lists prevents errors.
        # (removed dead /friends stub — handled earlier in do_GET)
        elif re.match(r"^/users/\d+/invites", path):
            owner_id = int(path.split("/")[2])
            friends_map = _friends.get(owner_id, {})
            items = []
            for fid, status in friends_map.items():
                if status == 3:  # pending_received
                    items.append({"user_id": str(fid), "date_created": "2026-01-01T00:00:00Z"})
            self.send_json({"items": items})
        elif re.match(r"^/users/\d+/opponents", path):
            caller_uid = int(path.split("/")[2])
            opps = _recent_opponents.get(caller_uid, [])
            limit = 5
            qs = self.path.split("?")[1] if "?" in self.path else ""
            for p in qs.split("&"):
                if p.startswith("limit="):
                    try: limit = int(p.split("=")[1])
                    except: pass
            filled = []
            for o in opps[:limit]:
                if not o.get("username") and USE_SQLITE:
                    row = _db.get_user_by_id(o["user_id"])
                    if row:
                        o = dict(o, username=row["username"])
                filled.append(o)
            self.send_json({"items": filled})
        elif re.match(r"^/users/\d+/clients/\d+/properties", path):
            self.send_json({})

        # Game invitations: pending poll (mod uses this instead of Galaxy SDK)
        elif re.match(r"^/users/\d+/game_invitations/pending$", path):
            target_id = int(path.split("/")[2])
            queue = _game_invitations_pending.get(target_id, [])
            if queue:
                inv = queue.pop(0)
                print(f"[GameInvite] Delivered pending invite to {target_id}: {inv}")
                self.send_json(inv)
            else:
                self.send_json({})

        # Chat rooms messages (Galaxy SDK)
        elif re.match(r"^/rooms/", path) or re.match(r"^/users/\d+/rooms", path):
            self.send_json({"messages": [], "items": []})

        # Presence: GET /statuses?user_id=XXXX (presence.gog.com)
        elif path == "/statuses":
            from urllib.parse import parse_qs, urlparse
            qs = parse_qs(urlparse(self.path).query)
            user_ids = qs.get("user_id", [])
            items = []
            _now = __import__("time").time()
            for uid_str in user_ids:
                uid_int = int(uid_str)
                online = (_now - _last_seen.get(uid_int, 0)) < PRESENCE_ONLINE_WINDOW
                status = "online" if online else "offline"
                stored = _presence.get(uid_int)
                if online and stored:
                    metadata = stored.get("data", {}).get("metadata", '{"status":"online"}')
                else:
                    metadata = '{"status":"%s"}' % status
                items.append({
                    "user_id": uid_str,
                    "client_id": "46899977096215655",
                    "platform": "gog",
                    "status": status,
                    "data": {"metadata": metadata},
                })
            print(f"[Presence] /statuses {user_ids} -> {[i['status'] for i in items]}")
            self.send_json({"items": items})

        else:
            print(f"[UNHANDLED GET] {self.path}")
            self.send_response(404)
            self.end_headers()

    # --- POST ---
    @_one_at_a_time_per_user
    def do_POST(self):
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(length) if length else b""

        if path in ("/register", "/login") and self.full():
            return

        # ---- User registration (handled before uid/data parsing) ----
        if path == "/register":
            try:
                body = json.loads(raw_body) if raw_body else {}
                username = body.get("username", "").strip()
                if not username:
                    self.send_json({"error": "username is required"}, status=400)
                    return
                # Check for duplicate username
                if USE_SQLITE:
                    if _db.get_user_by_username(username):
                        self.send_json({"error": "username already taken"}, status=409)
                        return
                else:
                    users = _load_users_json()
                    if any(u.get("username", "").lower() == username.lower() for u in users):
                        self.send_json({"error": "username already taken"}, status=409)
                        return
                # Generate a unique user ID (GOG-style large int)
                new_id = int(time.time() * 1000000) + random.randint(0, 999999)
                new_user = {
                    "id": new_id,
                    "username": username,
                    "created_date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                    "avatar_image_id": ""
                }
                if not USE_SQLITE:
                    users.append(new_user)
                    lock = _get_user_lock("users_json")
                    with lock:
                        with open(USERS_FILE, "w") as f:
                            json.dump(users, f, indent=2)
                # Create their data file with defaults
                data = load_data(str(new_id))
                data["inventory"] = {str(TICKET): 1}    # one Arena run for free, as in the original
                # Full collection option: grant all cards + max currencies
                full_collection_wanted = body.get("full_collection", False)
                if not full_collection_wanted:
                    data["ranked_items"] = []
                else:
                    new_cards, text = full_collection(tuple((rarity, tuple(ids)) for rarity, ids in load_card_pool().items()))
                    data["cards"] = new_cards
                    data["next_card_id"] += len(new_cards)
                    # Max currencies
                    for cur in data.get("currencies", []):
                        cur["amount"] = 99999
                    # Seed starter decks (idempotent: only when the account has
                    # none yet). Full-collection accounts get the prebuilt decks
                    # so they can jump straight into a match.
                    if not data.get("decks"):
                        data["decks"] = make_starter_decks(data["cards"], new_id)
                    seeded = len(data["decks"])
                    print(f"[REGISTER] Granted {len(new_cards)} cards + max currencies + {seeded} starter decks to {username!r}")
                # Both at once: without its cards, an account would only keep its name from being used.
                if USE_SQLITE:
                    _db.save_user(new_user, commit=False)
                    if full_collection_wanted:
                        data.cards_text = text
                save_data(data, str(new_id))
                print(f"[REGISTER] New user: id={new_id} username={username!r} full_collection={full_collection_wanted}")
                self.send_json({
                    "id": new_id,
                    "username": username,
                    "refresh_token": f"privateserver_{new_id}",
                    **({"code": code_of(new_user, self.address())} if self.new_launcher else {}),
                    "message": "Registration successful. Use this info to configure your client."
                }, status=201)
            except Exception as e:
                if USE_SQLITE:
                    _db.rollback()
                print(f"[REGISTER] Error: {e}")
                import traceback; traceback.print_exc()
                self.send_json({"error": str(e)}, status=500)
            return

        # ---- A chat message to a friend who is in the game. It is passed on with the ----
        # ---- answer to the friend's next poll and then forgotten.                   ----
        if path == "/chat":
            body = json.loads(raw_body) if raw_body else {}
            user = find_user_by_login(str(body.get("username", "")), body.get("code") or body.get("id"), self.address())
            to, text = int(body.get("to") or 0), str(body.get("text", ""))[:500]
            delivered = bool(user and text and is_online(to) and _friends.get(user["id"], {}).get(to) == 2)
            if delivered:
                _chat.setdefault(to, collections.deque(maxlen=50)).append({"from": str(user["id"]), "text": text})
                _chatting[to] = _chatting[user["id"]] = time.time() + 120
            self.send_json({"delivered": delivered})
            return

        # ---- Show or hide a player in /online. Without "visible" it only tells ----
        if path == "/online/visibility":
            body = json.loads(raw_body) if raw_body else {}
            user = find_user_by_login(str(body.get("username", "")), body.get("code") or body.get("id"), self.address())
            if user is None:
                self.send_json({"error": "Username and user ID do not match"}, status=404)
                return
            if "visible" in body:
                with _request_lock(user["id"]):
                    data = load_data(user["id"])
                    data["hide_online"] = not body["visible"]
                    save_data(data, user["id"])
            self.send_json({"visible": public_info(user["id"])[0]})
            return

        # ---- Username change ----
        if path == "/change_username":
            try:
                body = json.loads(raw_body) if raw_body else {}
                user_id = body.get("user_id")
                new_username = body.get("new_username", "").strip()
                if not user_id or not new_username:
                    self.send_json({"error": "user_id and new_username are required"}, status=400)
                    return
                # Check for duplicate username
                if USE_SQLITE:
                    existing = _db.get_user_by_username(new_username)
                    if existing and existing["id"] != user_id:
                        self.send_json({"error": "Username already taken"}, status=409)
                        return
                    user = _db.get_user_by_id(str(user_id))
                    if not user or not may_use(user, body.get("code") or user_id, self.address()):
                        self.send_json({"error": "User not found"}, status=404)
                        return
                    user["username"] = new_username
                    _db.save_user(user)
                else:
                    users = _load_users_json()
                    if any(u.get("username", "").lower() == new_username.lower()
                           and u.get("id") != user_id for u in users):
                        self.send_json({"error": "Username already taken"}, status=409)
                        return
                    found = False
                    for u in users:
                        if u.get("id") == user_id:
                            u["username"] = new_username
                            found = True
                            break
                    if not found:
                        self.send_json({"error": "User not found"}, status=404)
                        return
                    lock = _get_user_lock("users_json")
                    with lock:
                        with open(USERS_FILE, "w") as f:
                            json.dump(users, f, indent=2)
                print(f"[USERNAME] Changed user {user_id} username to {new_username!r}")
                self.send_json({"username": new_username}, status=200)
            except Exception as e:
                print(f"[USERNAME] Error: {e}")
                import traceback; traceback.print_exc()
                self.send_json({"error": str(e)}, status=500)
            return

        # ---- Login ----
        # {"code"}, or {"username", "id"} for accounts without a code. Newer launchers get the code
        # back and use it from then on.
        if path == "/login":
            try:
                body = json.loads(raw_body) if raw_body else {}
                username, user_id, code = (str(body.get(k) or "").strip() for k in ("username", "id", "code"))
                if not code and not user_id.isdigit():
                    self.send_json({"error": "Enter your user ID. It is a number"}, status=400)
                    return
                if code:
                    user = _db.get_user_by_code(clean_code(code)) if USE_SQLITE else None
                    problem = "There is no account with this sign-in code on this server"
                else:
                    user = _db.get_user_by_id(user_id) if USE_SQLITE else find_user_by_login(username, user_id, "")
                    problem = "Username and user ID do not match"
                    if user and username and user["username"].lower() != username.lower():
                        user = None
                if user and not may_use(user, code or user_id, self.address()):
                    user = None
                    problem = ("This account has a sign-in code. It is in the settings of the launcher you used last"
                               if self.new_launcher else
                               "This account is used with the new launcher now. Get it at " + NEW_LAUNCHER)
                if not user:
                    self.send_json({"error": problem}, status=404)
                    return
                print(f"[LOGIN] user={user['username']!r} id={user['id']}")
                self.send_json({
                    "id": user["id"],
                    "username": user["username"],
                    "refresh_token": f"privateserver_{user['id']}",
                    **({"code": code_of(user, self.address())} if self.new_launcher else {}),
                    "message": "Login successful."
                }, status=200)
            except Exception as e:
                print(f"[LOGIN] Error: {e}")
                import traceback; traceback.print_exc()
                self.send_json({"error": str(e)}, status=500)
            return

        uid = _extract_user_id(path)
        data = load_data(uid)
        body = json.loads(raw_body) if raw_body else {}

        # Heartbeat (login/logout ping from seawolf-profile)
        if re.match(r"^/users/\d+/heartbeat$", path):
            self.send_json({})

        # Presence / rich-presence status (presence.gog.com/users/{id}/status).
        # The Galaxy SDK POSTs {"data":{"metadata":"{\"status\":\"Menus\"}"}}
        # to report 'now playing'. On the REAL presence server this 401s
        # harmlessly on Windows, but when our launcher redirects presence to
        # us we MUST return 2xx: a 401 here makes the SDK invalidate its access
        # token and enter a refresh storm that ends in 'not logged on' and a
        # mid-session sign-out on the Deck. Return an empty 200 (no body needed).
        elif re.match(r"^/users/\d+/status$", path):
            uid_status = int(path.split("/")[2])
            _presence[uid_status] = body if body else {"data": {"metadata": '{"status":"online"}'}}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        # Craft card
        elif re.match(r"^/users/\d+/cards/craft$", path):
            apply_currency_modifications(body.get("expected_currency_modification", []), uid)
            new_id = data["next_card_id"]
            data["next_card_id"] += 1
            new_card = {
                "id": new_id,
                "card_definition": card_definition(int(body["card_definition_id"])),
                "state": "New"
            }
            data["cards"].append(new_card)
            save_data(data, uid)
            self.send_json({"user_currency": {"id": 2, "name": "Scraps"}, "user_card": new_card})

        # Mill single card
        elif re.match(r"^/users/\d+/cards/\d+/mill$", path):
            card_id = int(path.split("/")[-2])
            milled_card = next((c for c in data["cards"] if c["id"] == card_id), None)
            is_premium = milled_card and milled_card["card_definition"].get("premium", False)
            rarity = milled_card["card_definition"].get("rarity", 1) if milled_card else 1
            scraps_profit = {1: 10, 2: 20, 4: 50, 8: 200}
            powder_profit = {1: 5, 2: 10, 4: 25, 8: 50}
            apply_currency_modifications([{"id": 2, "amount": scraps_profit.get(rarity, 10)}], uid)
            if is_premium:
                apply_currency_modifications([{"id": 3, "amount": powder_profit.get(rarity, 10)}], uid)
            data["cards"] = [c for c in data["cards"] if c["id"] != card_id]
            save_data(data, uid)
            self.send_json({"user_currency": {"currency": {"id": 2, "name": "Scraps"},
                                               "amount": get_currency(data, 2)["amount"], "expiration": []}})

        # Mill spares
        elif re.match(r"^/users/\d+/cards/mill$", path):
            ids_to_mill = [item.get("id") for item in body.get("items", [])]
            scraps_profit = {1: 10, 2: 20, 4: 50, 8: 200}
            powder_profit = {1: 10, 2: 20, 4: 50, 8: 200}
            for card in data["cards"]:
                if card["id"] in ids_to_mill:
                    rarity = card["card_definition"].get("rarity", 1)
                    is_premium = card["card_definition"].get("premium", False)
                    apply_currency_modifications([{"id": 2, "amount": scraps_profit.get(rarity, 10)}], uid)
                    if is_premium:
                        apply_currency_modifications([{"id": 3, "amount": powder_profit.get(rarity, 10)}], uid)
            data["cards"] = [c for c in data["cards"] if c["id"] not in ids_to_mill]
            save_data(data, uid)
            self.send_json({"user_currency": {"currency": {"id": 2, "name": "Scraps"},
                                               "amount": get_currency(data, 2)["amount"], "expiration": []}})

        # Upgrade card to premium
        elif re.match(r"^/users/\d+/cards/\d+/upgrade$", path):
            card_id = int(path.split("/")[-2])
            apply_currency_modifications(body.get("expected_currency_modification", []), uid)
            for card in data["cards"]:
                if card["id"] == card_id:
                    card["card_definition"]["premium"] = True
                    old_id = card["card_definition"]["id"]
                    base_id = (old_id // 100) * 100
                    card["card_definition"]["id"] = base_id + 1
                    save_data(data, uid)
                    self.send_json(card)
                    return
            self.send_response(404)
            self.end_headers()

        # Save deck
        elif re.match(r"^/users/\d+/decks$", path):
            deck = body
            deck["id"] = len(data["decks"]) + 1
            deck["date_created"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            deck["date_modified"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            if deck.get("is_current"):
                for other in data["decks"]:
                    if other.get("is_current"):
                        other["is_current"] = False
            data["decks"].append(deck)
            save_data(data, uid)
            self.send_json(deck)

        # Purchase transaction
        elif re.match(r"^/users/\d+/transactions$", path):
            self.handle_transaction(body, uid)

        # Deliver purchased items
        elif re.match(r"^/users/\d+/transactions/\d+/delivery$", path):
            self.send_json({})

        # Use an Arena ticket
        elif re.match(r"^/users/\d+/items/\d+/consumption$", path) and "quest_definition_id" in body:
            run = arena_run(data) or start_arena(data)
            if run is None:
                self.send_json({"error": "no ticket"}, status=404)
                return
            save_data(data, uid)
            self.send_json({"user_quest_id": run["id"]})
            trigger_broker({"type": "quests", "target_user_id": str(uid),
                            "quests": [{"quest": user_quest(uid, run)}]}, data)

        # Arena: the deck exists as soon as the ticket is used, so there is nothing to create
        elif arena_run(data) and re.match(r"^/users/\d+/quest_decks$", path):
            self.send_json(arena_deck(data["arena"]))

        elif arena_run(data) and re.match(r"^/users/\d+/quest_decks/\d+/building/actions/select_card_definition$", path):
            run, card = data["arena"], body["step_params"]["card_definition_ids"][0]
            if body["step_id"] != len(run["deck"]) + 1 or card not in run["offer"]:
                self.send_json({"error": "this card is not on offer"}, status=400)
                return
            run["deck"].append(card)
            run["offer"] = arena.offer(arena_pool(), len(run["deck"]))
            save_data(data, uid)
            self.send_json(arena_choice(run))

        # Consume item (open keg)
        elif re.match(r"^/users/\d+/items/\d+/consumption$", path):
            pack_id = int(time.time() * 1000)
            non_choosable, choosable = generate_keg_cards()
            if "card_packs" not in data:
                data["card_packs"] = {}
            data["card_packs"][str(pack_id)] = {
                "non_choosable": non_choosable,
                "choosable": choosable
            }
            use_item(data, 1)
            save_data(data, uid)
            self.send_json({"user_card_pack_id": pack_id})
        
        # A finished match against the AI (AiMatch.cs in the mod). It ran on the
        # player's own PC, so there is no relay to report it. It pays the same as
        # a match against a person.
        elif re.match(r"^/users/\d+/ai_matches$", path):
            paid = finish_match(uid, int(body["game_id"]), body["mode"], "client",
                                bool(body["won"]), int(body["rounds_won"]),
                                match_xp(body, body["won"], int(body["rounds_won"])),
                                cards_played=body.get("cards_played", []),
                                opponent={"user_id": 0, "username": body.get("opponent", "")})
            self.send_json({"status": "ok" if paid else "duplicate"})

        #Save accomplishments/quest rewards and progression
        elif re.match(r"^/users/\d+/accomplishments$", path):
            acc_type   = body.get("type", "")
            print(f"[ACCOMPLISHMENT] type={acc_type!r} body={body}")
            if acc_type:
                accomplishments = data.setdefault("accomplishments", [])
                # The accomplishment's own reward is paid only the FIRST time.
                # Repeats must still notify, or the outcome screen never completes.
                goods = {"currencies": [], "items": [], "cards": []}
                new_acc = next((a for a in accomplishments if a.get("type") == acc_type), None)
                if new_acc is None:
                    new_acc = {
                        "id": str(int(time.time() * 1000)),
                        "type": acc_type
                    }
                    accomplishments.append(new_acc)
                    goods = grant_goods(data, roll_reward(find_reward("accomplishment", accomplishment=acc_type)))
                # Sent for won challenges and event matches, and for steps of the
                # tutorials, which are no match. A challenge has no crowns: its outcome
                # screen shows the reward and the XP, and no daily bar.
                won_match = acc_type.startswith(("challenge_faction_", "holiday_"))
                progress = award_match_progress(data, True, 2, challenge_xp(body) if won_match else 0, daily=False)
                save_data(data, uid)
                trigger_broker({"acc_type": acc_type,
                                "target_user_id": str(uid) if uid else None,
                                **goods, **progress}, data)
            self.send_json(new_acc if acc_type else {})

        #Save favourite faction
        elif re.match(r"^/users/\d+/factions/favourite$", path):
            faction_fav = body.get("faction")
            if faction_fav:
                data["favourite_faction"] = faction_fav
                save_data(data, uid)
            self.send_json({})
        
        #Save favourite card        
        elif re.match(r"^/users/\d+/cards/favourite$", path):
            card_def_id = body.get("card_definition_id")
            if card_def_id:
                data["favourite_card_id"] = card_def_id
                save_data(data, uid)
            self.send_json({})  

        # Choose card from card pack
        elif re.match(r"^/users/\d+/card_packs/\d+/choice$", path):
            pack_id = path.split("/")[-2]
            chosen_index = body.get("chosen_card_index", 0)
            packs = data.get("card_packs", {})
            pack = packs.get(str(pack_id), {})
            non_choosable = pack.get("non_choosable", [])
            choosable = pack.get("choosable", [])

            all_full_ids = list(non_choosable)
            if choosable and 0 <= chosen_index < len(choosable):
                all_full_ids.append(choosable[chosen_index])

            new_cards = []
            pool = load_card_pool()
            for full_id in all_full_ids:
                template_id = full_id // 100
                is_premium = (full_id % 100) == 1
                rarity = 1
                for r in [8, 4, 2, 1]:
                    if template_id in pool.get(r, []):
                        rarity = r
                        break
                new_id = data["next_card_id"]
                data["next_card_id"] += 1
                new_card = {
                    "id": new_id,
                    "card_definition": {
                        "id": full_id, "card_template_id": template_id,
                        "rarity": rarity, "premium": is_premium, "is_deleted": False
                    },
                    "state": "New"
                }
                data["cards"].append(new_card)
                new_cards.append(new_card)

            if str(pack_id) in packs:
                del packs[str(pack_id)]
            save_data(data, uid)
            self.send_json(self.collection_response(new_cards))

        # The mod tells the player's country when signing in; only the continent is kept
        elif re.match(r"^/users/\d+/region$", path):
            if data.get("continent") != continent_of(str(body.get("country", ""))):
                data["continent"] = continent_of(str(body.get("country", "")))
                save_data(data, uid)
            self.send_json({"continent": data["continent"]})

        # Quests — give up the Arena run. It is paid for the wins so far.
        elif arena_run(data) and path == f"/users/{uid}/quests/{data['arena']['id']}/abandonment":
            ended = end_arena(uid, data, "abandoned")
            save_data(data, uid)
            self.send_json({})
            trigger_broker({"type": "quests", "target_user_id": str(uid), "quests": [ended]}, data)

        # Quests — swap one for another, once a day
        elif re.match(r"^/users/\d+/quests/\d+/abandonment$", path):
            book = quest_book(data)
            entry = next((q for q in book["active"] if q["id"] == int(path.split("/")[-2])), None)
            if entry is None or book["swapped"] == today():
                self.send_json({"error": "this quest cannot be swapped"}, status=403)
                return
            book["active"].remove(entry)
            book["swapped"] = today()
            new = add_quest(book, without=entry["quest"])
            save_data(data, uid)
            self.send_json({})
            trigger_broker({"type": "quests", "target_user_id": str(uid),
                            "quests": [{"quest": user_quest(uid, new)}]}, data)

        # Ranked — join the season (the client does this when Ranked is opened)
        elif USE_SQLITE and re.match(r"^/seasons/\d+/leaderboards/\w+/users$", path):
            uid = _extract_uid_from_jwt(self.headers.get("Authorization", ""))
            if int(path.split("/")[2]) != current_season() or not _db.get_user_by_id(uid):
                self.send_json({"error": "season is not running"}, status=404)
                return
            with _request_lock(uid):
                data = load_data(uid)
                row, goods = join_season(uid, data)
                save_data(data, uid)
            self.send_json(own_ranking_record(row), status=201)
            # The client waits for this, also if there is nothing to give.
            trigger_broker({"type": "season_join", "target_user_id": str(uid),
                            "season_id": row["season"], "goods": goods}, data)

        # Matchmaking — create ticket
        elif re.match(r"^/tickets$", path):
            global _mm_next_id
            # Extract the caller's user ID from the auth header if present,
            # fallback to a counter-based ID
            auth = self.headers.get("Authorization", "")
            account_id = _extract_uid_from_jwt(auth)
            row = ranked_row(account_id) if body.get("type") == "ranked" else None
            run = arena_run(load_data(account_id)) if body.get("type") == "arena" else None
            with _mm_lock:
                ticket_id = _mm_next_id
                _mm_next_id += 1
                ticket = {
                    "id": ticket_id,
                    "game_version": body.get("game_version", ""),
                    "type": body.get("type", "quick"),
                    "platform": body.get("platform", "GOG"),
                    "phase": 0,
                    "lobby_id": None,
                    "user_id": ticket_id,  # unique per-ticket user identifier
                    "account_id": account_id,
                    "rank": row["rank"] if row else 1,
                    "points": row["points"] if row else run["wins"] if run else 0,
                    "created": time.time(),
                    "last_poll": time.time(),
                }
                for old in [i for i, t in _mm_tickets.items() if time.time() - t["last_poll"] > 3600]:
                    _mm_lobbies.pop(_mm_tickets.pop(old).get("lobby_id"), None)
                _mm_tickets[ticket_id] = ticket

                pair_if_possible(ticket)

            resp = {
                "id": ticket["id"],
                "game_version": ticket["game_version"],
                "type": ticket["type"],
                "platform": ticket["platform"],
                "phase": ticket["phase"],
                "lobby_id": ticket["lobby_id"],
            }
            self.send_json(resp, status=201)

        # Friend invite — create invitation
        elif re.match(r"^/invitations$", path):
            auth = self.headers.get("Authorization", "")
            caller_uid = _extract_uid_from_jwt(auth)
            with _mm_lock:
                inv_id = _mm_next_id
                _mm_next_id += 1
                inv = {
                    "id": inv_id,
                    "game_version": body.get("game_version", ""),
                    "user_id": caller_uid,
                    "invited_user_id": body.get("invited_user_id"),
                    "lobby_id": None,
                    "access_key": None,
                    "confirmation_owner": False,
                    "confirmation_invited": False,
                    "declined_by": [],
                    "endpoint": None,
                    "date_created": __import__("datetime").datetime.utcnow().isoformat() + "Z",
                }
                _mm_invitations[inv_id] = inv
            resp = dict(inv)
            print(f"[FriendInvite] Created invitation {inv_id} by user {caller_uid}")
            self.send_json(resp, status=201)

        # Friend invite — accept invitation
        elif re.match(r"^/invitations/\d+/acceptance$", path):
            inv_id = int(path.split("/")[-2])
            auth = self.headers.get("Authorization", "")
            caller_uid = _extract_uid_from_jwt(auth)
            with _mm_lock:
                inv = _mm_invitations.get(inv_id)
                if inv is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                inv["invited_user_id"] = caller_uid
            print(f"[FriendInvite] Invitation {inv_id} accepted by user {caller_uid}")
            self.send_json(inv)

        # Friend invite — confirm invitation (both sides call this)
        elif re.match(r"^/invitations/\d+/confirmation$", path):
            inv_id = int(path.split("/")[-2])
            auth = self.headers.get("Authorization", "")
            caller_uid = _extract_uid_from_jwt(auth)
            with _mm_lock:
                inv = _mm_invitations.get(inv_id)
                if inv is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                if caller_uid == inv["user_id"]:
                    inv["confirmation_owner"] = True
                else:
                    inv["confirmation_invited"] = True
                # Once both confirmed, create lobby
                if inv["confirmation_owner"] and inv["confirmation_invited"] and inv["lobby_id"] is None:
                    lobby_id = _mm_next_id
                    _mm_next_id += 1
                    host_key, client_key = access_keys(inv["user_id"], inv["invited_user_id"])
                    lobby = {
                        "id": lobby_id,
                        "endpoint": "ws://{}:{}".format(MM_HOST_IP, MM_GAME_PORT),
                        "state": "assigned",
                        "game_version": inv["game_version"],
                        "users": [
                            {"id": str(inv["user_id"]), "access_key": host_key, "ip": MM_HOST_IP, "platform": "GOG"},
                            {"id": str(inv["invited_user_id"]), "access_key": client_key, "ip": MM_HOST_IP, "platform": "GOG"},
                        ]
                    }
                    _mm_lobbies[lobby_id] = lobby
                    inv["lobby_id"] = lobby_id
                    inv["endpoint"] = lobby["endpoint"]
                    inv["access_key"] = host_key  # owner gets host key; invited gets client key on GET
                    print(f"[FriendInvite] Both confirmed inv {inv_id}, lobby {lobby_id} created")
            self.send_response(200)
            self.end_headers()

        # Friend invite — decline invitation
        elif re.match(r"^/invitations/\d+/declination$", path):
            inv_id = int(path.split("/")[-2])
            auth = self.headers.get("Authorization", "")
            caller_uid = _extract_uid_from_jwt(auth)
            with _mm_lock:
                inv = _mm_invitations.get(inv_id)
                if inv is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                if inv["declined_by"] is None:
                    inv["declined_by"] = []
                inv["declined_by"].append(caller_uid)
            print(f"[FriendInvite] Invitation {inv_id} declined by user {caller_uid}")
            self.send_response(200)
            self.end_headers()

        elif re.match(r"^/games/\d+/gg$", path):
            # "Good game" on the results screen: once per match and player, 5 ore for the
            # opponent, who also sees who sent it. AI opponents don't mind.
            game_id = int(path.split("/")[2])
            sender = _db.get_user_by_username(str(body.get("username", ""))) if USE_SQLITE else None
            opponent = _finished_matches.get(game_id, {}).pop(sender["id"], None) if sender else None
            if sender:
                with _request_lock(sender["id"]):
                    data = load_data(sender["id"])
                    data["ggs_sent"] = data.get("ggs_sent", 0) + 1
                    save_data(data, sender["id"])
            if opponent:
                with _request_lock(opponent):
                    data = load_data(opponent)
                    data["ggs_received"] = data.get("ggs_received", 0) + 1
                    get_currency(data, 1)["amount"] += 5
                    save_data(data, opponent)
                trigger_broker({"type": "good_game", "context": {"game_id": game_id}, "target_user_id": str(opponent),
                                "payload": {"sender": {"id": str(temporary_id(sender["id"])), "username": sender["username"]}}}, data)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        # Game invitations (mod bypasses Galaxy SDK; sender_id in body)
        elif re.match(r"^/users/\d+/game_invitations$", path):
            target_id = int(path.split("/")[2])
            # Mod sends sender_id in body; fall back to JWT sub if absent
            sender_id = int(body.get("sender_id", 0)) if body.get("sender_id") else 0
            if not sender_id:
                auth = self.headers.get("Authorization", "")
                import base64 as _b64, json as _json
                try:
                    payload_b64 = auth.split(".")[1]
                    payload_b64 += "=" * (-len(payload_b64) % 4)
                    sender_id = int(_json.loads(_b64.b64decode(payload_b64))["sub"])
                except Exception:
                    sender_id = 0
            sender_info = _db.get_user_by_id(sender_id) if USE_SQLITE and sender_id else None
            sender_name = sender_info["username"] if sender_info else ""
            connection_string = str(body.get("connection_string", body.get("connectionString", "")))
            _game_invitations_pending.setdefault(target_id, []).append({
                "inv_id": connection_string,
                "sender_id": str(sender_id),
                "sender_name": sender_name,
            })
            print(f"[GameInvite] POST /users/{target_id}/game_invitations from {sender_id} ({sender_name}) conn={connection_string}")
            self.send_json({"id": str(target_id) + "_" + str(sender_id), "status": "sent"})

        # Chat rooms (Galaxy SDK - chat.gog.com)
        elif re.match(r"^/users/\d+/rooms", path):
            owner_id = int(path.split("/")[2])
            participants = body.get("participants", [])
            all_ids = sorted([str(owner_id)] + [str(p) for p in participants])
            # Room ID must be a numeric ulong for OnChatRoomWithUserRetrieveSuccess.
            # XOR of sorted participant IDs is deterministic, symmetric, and fits in 56 bits.
            numeric_ids = sorted([owner_id] + [int(p) for p in participants])
            room_id = numeric_ids[0] ^ numeric_ids[1] if len(numeric_ids) >= 2 else numeric_ids[0]
            print(f"[Chat] POST /users/{owner_id}/rooms participants={participants} -> room_id={room_id}")
            participant_objs = []
            for uid in ([owner_id] + [int(p) for p in participants]):
                user_info = _db.get_user_by_id(uid) if USE_SQLITE else None
                uname = user_info["username"] if user_info else ""
                participant_objs.append({"user": {"id": str(uid), "username": uname}})
            self.send_json({
                "id": room_id,
                "name": "",
                "participants": participant_objs,
                "messages": [],
                "total_count": 0,
            })

        elif re.match(r"^/users/\d+/friends/\d+", path):
            # SDK sends POST to accept/respond to friend invitations
            parts = path.split("/")
            owner_id = int(parts[2])
            friend_id = int(parts[4])
            body = json.loads(raw_body) if raw_body else {}
            req_status = body.get("status", 3)
            print(f"[Friends] POST /users/{owner_id}/friends/{friend_id} status={req_status}")
            if req_status == 3:
                # Accept: mark both sides as friends (status=2)
                _friends.setdefault(owner_id, {})[friend_id] = 2
                _friends.setdefault(friend_id, {})[owner_id] = 2
                _db.accept_friend(owner_id, friend_id)
                _bump_friends_rev(owner_id, friend_id)
                print(f"[Friends] Accepted: {owner_id} <-> {friend_id} are now friends")
            else:
                _friends.setdefault(owner_id, {})[friend_id] = req_status
                if USE_SQLITE:
                    _db.set_friend(owner_id, friend_id, req_status)
                _bump_friends_rev(owner_id, friend_id)
            self.send_json({"status": "ok"})

        else:
            print(f"[UNHANDLED POST] {self.path}")
            self.send_response(404)
            self.end_headers()

    # --- PUT ---
    @_one_at_a_time_per_user
    def do_PUT(self):
        path = self.path.split("?")[0]
        uid = _extract_user_id(path)
        data = load_data(uid)
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length)) if length else {}

        if re.match(r"^/users/\d+/decks/\d+$", path):
            deck_id = int(path.split("/")[-1])
            for i, d in enumerate(data["decks"]):
                if d["id"] == deck_id:
                    if "faction" in body:
                        body["id"] = deck_id
                        body["date_modified"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
                        data["decks"][i] = body
                        # is_current must be exclusive: selecting a deck clears the
                        # flag on all others, or /internal/user_battle_deck always
                        # returns the first starter deck for everyone.
                        if body.get("is_current"):
                            for j, other in enumerate(data["decks"]):
                                if j != i and other.get("is_current"):
                                    other["is_current"] = False
                        save_data(data, uid)
                        self.send_json(body)
                        return
                    else:
                        self.send_json({})
                        return
            self.send_response(404)
            self.end_headers()
            
        elif re.match(r"^/users/\d+/cards$", path):
            updates = {item["user_card_id"]: item["state"] for item in body.get("items", [])}
            for card in data["cards"]:
                if card["id"] in updates:
                    card["state"] = updates[card["id"]]
            save_data(data, uid)
            self.send_json({})   
            
        elif re.match(r"^/users/\d+/items/\d+$", path):
            item_id = int(path.split("/")[-1])
            new_state = body.get("state", "")
            
            if new_state == "Equipped":
                # Find which category this item belongs to
                category = next((v["category"] for v in VANITY_ITEMS if v["id"] == item_id), None)
                if category:
                    # Load current equipped_vanity, defaulting to the three defaults
                    equipped_vanity = data.get("equipped_vanity", [
                        {"id": 40008, "category": "Avatar"},
                        {"id": 39999, "category": "Border"},
                        {"id": 29999, "category": "Title"},
                    ])
                    # Replace the entry for this category
                    equipped_vanity = [v for v in equipped_vanity if v["category"] != category]
                    equipped_vanity.append({"id": item_id, "category": category})
                    data["equipped_vanity"] = equipped_vanity
                    save_data(data, uid)

            # Return the item with updated state
            self.send_json({
                "id": item_id,
                "item_definition": {
                    "id": item_id,
                    "item_template": {
                        "id": item_id,
                        "name": "",
                        "category": category if new_state == "Equipped" else "",
                        "consumable": False
                    },
                    "parameters": {}
                },
                "state": new_state,
                "user_id": str(uid or "50069134988124048")
            })
        elif re.match(r"^/transactions$", path):
            params = self.path.split("?")[1] if "?" in self.path else ""
            if "transaction_id=" in params:
                self.send_json({})
            else:
                self.send_json({"items": [], "total_count": 0})
        elif re.match(r"^/users/\d+/friends/\d+$", path):
            parts = path.split("/")
            owner_id = int(parts[2])
            friend_id = int(parts[4])
            status = body.get("status", 1)
            # Record the friend request/acceptance
            existing = _friends.get(owner_id, {}).get(friend_id)
            if status == 1 and _friends.get(friend_id, {}).get(owner_id) == 2:
                # The other side already considers us a friend (asymmetric row
                # from older data) — complete the friendship instead of leaving
                # this side stuck pending forever.
                _friends.setdefault(owner_id, {})[friend_id] = 2
                _db.accept_friend(owner_id, friend_id)
                _bump_friends_rev(owner_id, friend_id)
                print(f"[Friends] Healed asymmetric pair on invite: {owner_id} <-> {friend_id} now friends")
                self.send_json({"user_id": owner_id, "user_id_2": friend_id, "status": 2})
                return
            if status == 1 and existing == 3:
                # Don't overwrite pending_received with sent — they already invited us
                print(f"[Friends] Keeping pending_received for {owner_id}<-{friend_id} (they already invited us)")
            else:
                _friends.setdefault(owner_id, {})[friend_id] = status
                _db.set_friend(owner_id, friend_id, status)
            # If sending a request (status=1), mark as pending on the other side
            if status == 1:
                other_existing = _friends.get(friend_id, {}).get(owner_id)
                if other_existing not in (2, 3):  # Don't overwrite accepted or pending_received
                    _friends.setdefault(friend_id, {})[owner_id] = 3
                    _db.set_friend(friend_id, owner_id, 3)
            # If accepting (status=2), mark both as friends
            elif status == 2:
                _friends.setdefault(friend_id, {})[owner_id] = 2
                _db.accept_friend(owner_id, friend_id)
            _bump_friends_rev(owner_id, friend_id)
            print(f"[Friends] PUT /users/{owner_id}/friends/{friend_id} status={status}")
            # Push broker notification to recipient
            if status == 1:
                # Friend request sent — notify recipient via friends topic
                sender_info = _db.get_user_by_id(owner_id) if USE_SQLITE else None
                sender_name = sender_info["username"] if sender_info else ""
                try:
                    import socket as _socket
                    s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
                    s.connect(("127.0.0.1", 8446))
                    trigger = json.dumps({
                        "type": "friend_invite",
                        "target_user_id": str(friend_id),
                        "notification": {
                            "type": "friend_invitation_received",
                            "sender_id": str(owner_id),
                            "sender_username": sender_name,
                        }
                    })
                    header = "POST / HTTP/1.1\r\nContent-Length: " + str(len(trigger)) + "\r\n\r\n"
                    s.sendall(header.encode() + trigger.encode())
                    s.recv(128)
                    s.close()
                    print(f"[Friends] Triggered broker notification for friend invite to {friend_id}")
                except Exception as e:
                    print(f"[Friends] Failed to trigger broker: {e}")
            self.send_json({"user_id": owner_id, "user_id_2": friend_id, "status": status})
        else:
            print(f"[UNHANDLED PUT] {self.path}")
            self.send_response(404)
            self.end_headers()
    # --- DELETE ---
    @_one_at_a_time_per_user
    def do_DELETE(self):
        path = self.path.split("?")[0]
        uid = _extract_user_id(path)
        data = load_data(uid)
        if re.match(r"^/tickets/\d+$", path):
            ticket_id = int(path.split("/")[-1])
            with _mm_lock:
                _mm_tickets.pop(ticket_id, None)
            self.send_response(200)
            self.end_headers()
        elif re.match(r"^/invitations/\d+$", path):
            inv_id = int(path.split("/")[-1])
            with _mm_lock:
                _mm_invitations.pop(inv_id, None)
            self.send_response(200)
            self.end_headers()
        elif re.match(r"^/users/\d+/decks/\d+$", path):
            deck_id = int(path.split("/")[-1])
            data["decks"] = [d for d in data["decks"] if d["id"] != deck_id]
            save_data(data, uid)
            self.send_response(200)
            self.end_headers()
        elif re.match(r"^/users/\d+/friends/\d+$", path):
            parts = path.split("/")
            owner_id = int(parts[2])
            friend_id = int(parts[4])
            _friends.get(owner_id, {}).pop(friend_id, None)
            _friends.get(friend_id, {}).pop(owner_id, None)
            _bump_friends_rev(owner_id, friend_id)
            _db.delete_friend(owner_id, friend_id)
            print(f"[Friends] DELETE /users/{owner_id}/friends/{friend_id}")
            self.send_response(200)
            self.end_headers()
        else:
            print(f"[UNHANDLED DELETE] {self.path}")
            self.send_response(404)
            self.end_headers()


def _pairing(user_id, game_id):
    """The entry of _pairings a match came from. The relay stamps game_id with the unix time
    the match started, so an older pairing that never got played is ignored.
    Friend matches have no ticket and come out as "unknown"."""
    pairing = _pairings.get(int(user_id))
    if pairing and -5 <= game_id - pairing["time"] < 120:
        return pairing
    return {"type": "unknown", "opponent": 0, "points": None}


# ── Internal game-finish handler (plain HTTP on port 8444, called by relay.py) ──
class InternalHandler(RequestHandler):
    important = True    # results of matches, from relay.py

    def log_message(self, format, *args):
        pass  # suppress access log

    # ── Faction normalization for BattleDeck JSON ──
    FACTION_ALIASES = {
        "northernkingdom": "NorthernRealms", "northernkingdoms": "NorthernRealms",
        "northern_kingdom": "NorthernRealms", "northern_kingdoms": "NorthernRealms",
        "northernrealm": "NorthernRealms", "northernrealms": "NorthernRealms",
        "neutral": "Neutral", "monsters": "Monsters", "monster": "Monsters",
        "nilfgaard": "Nilfgaard", "scoiatael": "Scoiatael", "skellige": "Skellige",
    }

    def do_GET(self):
        m = re.match(r"^/internal/user_battle_deck/(\d+)$", self.path)
        if m:
            uid = m.group(1)
            try:
                data = load_data(uid)
                if _pairings.get(int(uid), {}).get("type") == "arena" and arena_run(data):
                    self._send_json(200, arena_battle_deck(data["arena"]["deck"]))
                    return
                card_map = {c["id"]: c["card_definition"] for c in data.get("cards", []) if c.get("card_definition")}
                deck = current_deck(data)
                if not deck:
                    self._send_json(404, {"error": "no decks"})
                    return
                user_cards = deck.get("user_cards", [])
                leader = None
                cards = []
                for i, uc in enumerate(user_cards):
                    cd = card_map.get(uc["id"])
                    if not cd:
                        continue
                    entry = {"TemplateId": cd["card_template_id"], "IsPremium": bool(cd.get("premium", False))}
                    if i == 0:
                        leader = entry
                    else:
                        cards.append(entry)
                if leader is None:
                    self._send_json(404, {"error": "no leader"})
                    return
                raw_faction = deck.get("faction", "Neutral")
                key = raw_faction.replace(" ", "").replace("-", "").lower()
                faction = self.FACTION_ALIASES.get(key, raw_faction)
                battle_deck = {"FactionId": faction, "Leader": leader, "Cards": cards, "Name": deck.get("name", "Deck")}
                self._send_json(200, battle_deck)
            except Exception as e:
                print(f"[INTERNAL] user_battle_deck error: {e}")
                self._send_json(500, {"error": str(e)})
        elif re.match(r"^/internal/friends_rev/\d+$", self.path):
            uid = int(self.path.split("/")[-1])
            self._send_json(200, {"rev": str(_friends_rev.get(uid, 0))})
        elif re.match(r"^/internal/game_invitations/pending/\d+(\?|$)", self.path):
            target_id = int(self.path.split("?")[0].split("/")[-1])
            (_own_mode_only.add if "own_mode_only" in self.path else _own_mode_only.discard)(target_id)
            queue = _game_invitations_pending.get(target_id, [])
            # Piggyback the friends revision so the mod's poll loop needs only
            # this one request per cycle (values are strings for the mod's
            # Dictionary<string,string> deserializer).
            fmap = _friends.get(target_id, {})
            rev = {
                "friends_rev": str(_friends_rev.get(target_id, 0)),
                # Authoritative state for the mod's contact-list sync (comma-joined
                # so the payload stays a flat Dictionary<string,string> for the mod):
                # friends_list = accepted friends; pending_list = incoming requests.
                "friends_list": ",".join(str(fid) for fid, st in fmap.items() if st == 2),
                "pending_list": ",".join(str(fid) for fid, st in fmap.items() if st == 3),
                # How many others are in the game, even those who don't want to be listed,
                # and whether this player is.
                "online": str(len(online_ids() - {target_id})),
                "visible": str(public_info(target_id)[0]).lower(),
            }
            pause = poll_pause(target_id)
            if pause > 2:
                rev["pause"] = str(pause)
            searching = searching_players(target_id)
            if searching:
                rev["searching"] = json.dumps(searching)
            if target_id in _chat:
                rev["chat"] = json.dumps(list(_chat.pop(target_id)))
            _last_seen[target_id] = time.time() + pause - 2     # nobody disappears while waiting as told
            if queue:
                inv = dict(queue.pop(0))
                if inv["inv_id"] == NOTICE_ID:
                    _db.set_sign_in(target_id, told="yes")
                inv.update(rev)
                print(f"[GameInvite] Delivered pending invite to {target_id}: {inv}")
                self._send_json(200, inv)
            else:
                self._send_json(200, rev)
        else:
            self.send_response(404)
            self.end_headers()

    def _send_json(self, code, obj):
        body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", len(body))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if re.match(r"^/internal/game_invitations/\d+$", self.path):
            target_id = int(self.path.split("/")[-1])
            target_id = _temporary_ids.get(target_id, target_id)
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length)) if length else {}
            sender_id = int(body.get("sender_id", 0) or 0)
            sender_info = _db.get_user_by_id(sender_id) if USE_SQLITE and sender_id else None
            sender_name = sender_info["username"] if sender_info else str(sender_id)
            connection_string = str(body.get("connection_string", ""))
            _game_invitations_pending.setdefault(target_id, []).append({
                "inv_id": connection_string,
                "sender_id": str(sender_id),
                "sender_name": sender_name,
            })
            print(f"[GameInvite] Internal POST /internal/game_invitations/{target_id} from {sender_id} ({sender_name}) conn={connection_string}")
            self._send_json(200, {"status": "sent"})
        elif self.path == "/internal/game_finish":
            length = int(self.headers.get("Content-Length", 0))
            body   = json.loads(self.rfile.read(length)) if length else {}
            # rounds_won: how many rounds THIS player won (0, 1, or 2).
            # won: whether this player won the match. Default derives from
            # rounds_won (>=2 means match win) for backward compatibility with
            # callers that only send rounds_won.
            rounds_won = int(body.get("rounds_won", 1) or 0)
            won        = bool(body.get("won", rounds_won >= 2))
            game_id    = int(body.get("game_id", 0) or 0)
            uid        = body.get("user_id")  # Optional; relay can pass this
            pairing = _pairing(uid or 0, game_id)
            opponent = _db.get_user_by_id(pairing["opponent"]) if USE_SQLITE else None
            if not finish_match(uid, game_id, pairing["type"], "relay", won, rounds_won,
                                match_xp(body, won, rounds_won), pairing["points"],
                                body.get("cards_played", []),
                                {"user_id": pairing["opponent"], "username": opponent["username"] if opponent else ""}):
                self._send_json(200, {"status": "duplicate"})
                return

            # Record opponent pairing for recent-opponents list
            if game_id and uid:
                _game_finish_pairs.setdefault(game_id, [])
                _urow = _db.get_user_by_id(int(uid)) if USE_SQLITE else None
                _uname = _urow["username"] if _urow else ""
                entry = {"user_id": int(uid), "won": won, "username": _uname}
                _game_finish_pairs[game_id].append(entry)
                # When both players have reported, record each as the other's opponent
                pair = _game_finish_pairs[game_id]
                if len(pair) >= 2:
                    for i, me in enumerate(pair):
                        for j, them in enumerate(pair):
                            if i == j:
                                continue
                            opp_entry = {
                                "user_id": them["user_id"],
                                "username": them["username"],
                                "platform": "GOG",
                                "player_result": "win" if me["won"] else "lose" if them["won"] else "draw",
                            }
                            opps = _recent_opponents.setdefault(me["user_id"], [])
                            # Prepend (most recent first), dedupe, cap at 20
                            opps = [o for o in opps if o["user_id"] != them["user_id"]]
                            opps.insert(0, opp_entry)
                            _recent_opponents[me["user_id"]] = opps[:20]
                    del _game_finish_pairs[game_id]
                    _finished_matches[game_id] = {pair[0]["user_id"]: pair[1]["user_id"], pair[1]["user_id"]: pair[0]["user_id"]}
                    while len(_finished_matches) > 100:
                        _finished_matches.pop(next(iter(_finished_matches)), None)

            body_resp = b"OK"
            self.send_response(200)
            self.send_header("Content-Length", len(body_resp))
            self.end_headers()
            self.wfile.write(body_resp)
        else:
            self.send_response(404)
            self.end_headers()


import threading as _threading

class ThreadedHTTPServer(socketserver.ThreadingMixIn, HTTPServer):
    """Every connection has a thread to itself, but one that is done takes the next connection. To make
    a new one for each request would cost more than most requests do."""
    daemon_threads = True
    request_queue_size = 1024
    KEEP = 32       # so many wait for more; there can be more at work

    def __init__(self, *args):
        super().__init__(*args)
        self.waiting, self.counting, self.jobs = 0, threading.Lock(), queue.SimpleQueue()

    def process_request(self, request, client_address):
        with self.counting:
            is_free = self.waiting > 0
            self.waiting -= is_free
        if is_free:
            self.jobs.put((request, client_address))
        else:
            threading.Thread(target=self.work, args=(request, client_address), daemon=True).start()

    def work(self, request, client_address):
        while True:
            self.process_request_thread(request, client_address)
            if USE_SQLITE:
                _db.release()
            with self.counting:
                if self.waiting >= self.KEEP:
                    return
                self.waiting += 1
            request, client_address = self.jobs.get()

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if isinstance(error, OSError):      # a broken connection, or something that isn't a game
            print(f"[SERVER] {client_address[0]}: {error}")
        else:
            super().handle_error(request, client_address)

class _ThreadedInternalServer(ThreadedHTTPServer):
    """8447 and 8444"""


class InviteHandler(InternalHandler):
    """The part of InternalHandler that players' clients need. Port 8447 is open
    to the internet, so everything else (match results!) stays on 8444."""
    important = False

    def _allowed(self):
        if self.path.startswith(("/internal/game_invitations/", "/internal/friends_rev/")):
            return True
        # Closing with an unread body would reset the connection before the 404 arrives.
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.send_response(404)
        self.end_headers()
        return False

    def do_GET(self):
        if self._allowed():
            super().do_GET()

    def do_POST(self):
        if self._allowed():
            super().do_POST()


DIRECT_PORT = 8448   # must match DirectConnect.cs in the mod

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

# by service host and path
STATIC_FILES = [
    (r"^seawolf-(config|deck|inventory)\.gog\.com/card_definitions/prices$", "card_definitions/prices"),
    (r"^seawolf-config\.gog\.com/(game/[\w.-]+(?:/[\w.-]+)*)$", None),
    (r"^[^/]*/(update\.json)$", None),      # see updater.py of the launcher
]


class DirectHandler(GwentHandler):
    """Plain HTTP for clients whose mod connects directly, without the launcher's
    proxies or certificates. The game's own requests carry the service in the
    path (/host/seawolf-deck.gog.com/users/1/cards), because /public means
    something else on each service. GOG's library can't do that, but its
    requests are unambiguous."""
    new_launcher = True

    def parse_request(self):
        if not super().parse_request():
            return False
        self.reached_at = self.headers.get("Host", "").rsplit(":", 1)[0]
        m = re.match(r"^/host/([\w.-]+)(/.*)$", self.path)
        if m:
            self.headers.replace_header("Host", m.group(1))
            self.path = m.group(2)
        return True

    def match_address(self, lobby):
        """At the address this player uses for the server. A host can have several: this PC
        itself, the local network, the internet."""
        return f"ws://{self.reached_at}:{MM_GAME_PORT}" if self.reached_at else super().match_address(lobby)


if __name__ == "__main__":
    if USE_SQLITE:
        repair_crafted_cards()

    # Launchers up to v1.0.3 pretend that this server is GOG's, so they need TLS on port 443.
    # nginx passes that on to 8443, or this server takes 443 itself.
    tls_port = int(os.environ.get("GWENT_TLS_PORT", 8443))
    _cert_dir = os.environ.get("GWENT_CERT_DIR", "")
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(os.path.join(_cert_dir, "fake.crt"), os.path.join(_cert_dir, "fake.key"))
        old_server = ThreadedHTTPServer(("0.0.0.0", tls_port), GwentHandler)
    except OSError as e:    # the port is not free, or there is no certificate
        print(f"[SERVER] No connections from launchers up to v1.0.3 (port {tls_port}): {e}")
    else:
        # The handshake happens in the connection's own thread, where it can't hold up others.
        old_server.socket = context.wrap_socket(old_server.socket, server_side=True, do_handshake_on_connect=False)
        _threading.Thread(target=old_server.serve_forever, daemon=True).start()
        print(f"[SERVER] Connections from launchers up to v1.0.3 on port {tls_port}")

    internal_server = _ThreadedInternalServer(("127.0.0.1", 8444), InternalHandler)
    _threading.Thread(target=internal_server.serve_forever, daemon=True).start()
    print("[SERVER] Internal game-finish listener on 127.0.0.1:8444")
    internal_server2 = _ThreadedInternalServer(("0.0.0.0", 8447), InviteHandler)
    _threading.Thread(target=internal_server2.serve_forever, daemon=True).start()
    print("[SERVER] Game-invite listener on 0.0.0.0:8447")

    if USE_SQLITE:
        _threading.Thread(target=season_loop, daemon=True).start()

    print(f"Gwent server running on port {DIRECT_PORT}")
    ThreadedHTTPServer(("0.0.0.0", DIRECT_PORT), DirectHandler).serve_forever()
