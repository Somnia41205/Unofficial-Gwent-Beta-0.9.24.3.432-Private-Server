"""
SQLite storage backend for Gwent Beta Private Server.

Drop-in replacement for the per-user JSON file storage. Each user's game data
is stored as a JSON blob in SQLite, providing atomic writes and no file-lock
issues.

Usage in server.py:
    from db import load_data, save_data, load_users, save_user, register_user, get_user_by_id
"""

import json
import os
import sqlite3
import threading

# ---------------------------------------------------------------------------
# Database path — same directory as the data files
# ---------------------------------------------------------------------------
DATA_DIR = os.environ.get("GWENT_DATA_DIR",
                          os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(DATA_DIR, "gwent.db")

# Default data for new users (same as the old load_data default)
DEFAULT_USER_DATA = {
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

# ---------------------------------------------------------------------------
# Connection pool — every thread has a connection to itself while it needs one
# ---------------------------------------------------------------------------
_local = threading.local()
_unused = []


def _get_conn():
    """This thread's SQLite connection."""
    if getattr(_local, "conn", None) is None:
        try:
            _local.conn = _unused.pop()
        except IndexError:
            # With many players at once, a change can wait for a while until it is its turn.
            conn = sqlite3.connect(DB_PATH, timeout=60, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")   # safe with WAL; doesn't wait for the disk after every change
            conn.execute("PRAGMA foreign_keys=ON")
            conn.row_factory = sqlite3.Row
            _local.conn = conn
    return _local.conn


def release():
    """At the end of a thread that served a request: another one may use its connection."""
    conn, _local.conn = getattr(_local, "conn", None), None
    if conn is not None:
        conn.rollback()
        _unused.append(conn)


def init_db():
    """Create tables if they don't exist. Call once at server startup."""
    conn = _get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id          INTEGER PRIMARY KEY,
            username    TEXT NOT NULL UNIQUE COLLATE NOCASE,
            avatar_image_id TEXT NOT NULL DEFAULT '',
            created_date    TEXT NOT NULL,
            data        TEXT NOT NULL DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS friends (
            user_id     INTEGER NOT NULL,
            friend_id   INTEGER NOT NULL,
            status      INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (user_id, friend_id)
        );

        -- One row per player and finished match. source: 'relay' (played online)
        -- or 'client' (reported by the player's own game, e.g. against an AI).
        CREATE TABLE IF NOT EXISTS matches (
            game_id     INTEGER NOT NULL,
            user_id     INTEGER NOT NULL,
            mode        TEXT NOT NULL,
            source      TEXT NOT NULL,
            won         INTEGER NOT NULL,
            rounds_won  INTEGER NOT NULL,
            date        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (game_id, user_id)
        );

        -- One row per player and ranked season they joined. `end_goods` is what the
        -- season's end paid (JSON), NULL until then; `announced`: the player saw it.
        CREATE TABLE IF NOT EXISTS rankings (
            season      INTEGER NOT NULL,
            user_id     INTEGER NOT NULL,
            points      INTEGER NOT NULL,
            rank        INTEGER NOT NULL,
            wins        INTEGER NOT NULL DEFAULT 0,
            losses      INTEGER NOT NULL DEFAULT 0,
            draws       INTEGER NOT NULL DEFAULT 0,
            end_goods   TEXT,
            announced   INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (season, user_id)
        );
    """)
    # Columns that older databases don't have; older servers ignore them.
    #   code: the account's sign-in code, see may_use() in server.py
    #   code_used_from: where it was used last (a hash of the address)
    #   told: whether an old launcher's player has heard of the new one
    have = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
    #   continent: the one in data, for the regional leaderboards
    for column in ("code", "code_used_from", "told", "continent"):
        if column not in have:
            conn.execute(f"ALTER TABLE users ADD COLUMN {column} TEXT")
            if column == "continent":
                conn.execute("UPDATE users SET continent = json_extract(data, '$.continent')")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_code ON users (code)")
    conn.commit()


def rollback():
    """Drop what this thread changed without committing, e.g. after an error."""
    _get_conn().rollback()


# ---------------------------------------------------------------------------
# User registry operations (replaces users.json)
# ---------------------------------------------------------------------------

def load_users():
    """Return list of all users (same shape as old users.json)."""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT id, username, avatar_image_id, created_date FROM users"
    ).fetchall()
    return [
        {
            "id": r["id"],
            "username": r["username"],
            "avatar_image_id": r["avatar_image_id"],
            "created_date": r["created_date"],
        }
        for r in rows
    ]


def get_user_by_id(user_id):
    """Look up a single user by ID. Returns dict or None."""
    conn = _get_conn()
    row = conn.execute(
        "SELECT id, username, avatar_image_id, created_date FROM users WHERE id=?",
        (int(user_id),)
    ).fetchone()
    if row is None:
        return None
    return {
        "id": row["id"],
        "username": row["username"],
        "avatar_image_id": row["avatar_image_id"],
        "created_date": row["created_date"],
    }


def get_user_by_username(username):
    """Look up a user by username (case-insensitive). Returns dict or None."""
    conn = _get_conn()
    row = conn.execute(
        "SELECT id, username, avatar_image_id, created_date FROM users WHERE username=? COLLATE NOCASE",
        (username,)
    ).fetchone()
    if row is None:
        return None
    return {
        "id": row["id"],
        "username": row["username"],
        "avatar_image_id": row["avatar_image_id"],
        "created_date": row["created_date"],
    }


def save_user(user_dict, commit=True):
    """Insert or update a user in the registry. Without commit, a save_data() has to follow."""
    conn = _get_conn()
    conn.execute(
        """INSERT INTO users (id, username, avatar_image_id, created_date, data)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               username=excluded.username,
               avatar_image_id=excluded.avatar_image_id,
               created_date=excluded.created_date""",
        (
            int(user_dict["id"]),
            user_dict["username"],
            user_dict.get("avatar_image_id", ""),
            user_dict.get("created_date", ""),
            json.dumps(DEFAULT_USER_DATA),
        )
    )
    if commit:
        conn.commit()


def get_sign_in(user_id):
    """{"code", "code_used_from", "told"}, each of them None if it isn't set."""
    row = _get_conn().execute("SELECT code, code_used_from, told FROM users WHERE id=?", (int(user_id),)).fetchone()
    return dict(row) if row else {"code": None, "code_used_from": None, "told": None}


def set_sign_in(user_id, **values):
    conn = _get_conn()
    for column, value in values.items():
        assert column in ("code", "code_used_from", "told")
        conn.execute(f"UPDATE users SET {column}=? WHERE id=?", (value, int(user_id)))
    conn.commit()


def get_user_by_code(code):
    row = _get_conn().execute("SELECT id FROM users WHERE code=?", (code,)).fetchone()
    return get_user_by_id(row["id"]) if row else None


# ---------------------------------------------------------------------------
# Per-user game data (replaces data_{user_id}.json)
# ---------------------------------------------------------------------------

class UserData(dict):
    """A player's data. The cards are nearly all of it, but few requests need them, so they stay
    text until somebody asks for them. In the database it is one JSON object as ever."""
    cards_text = None
    BEFORE, AFTER = '{"cards": ', '"decks": '      # save_data() writes these two first

    @classmethod
    def from_json(cls, text):
        end = text.find("], " + cls.AFTER) + 1
        if not text.startswith(cls.BEFORE + "[") or not end:
            return cls(json.loads(text))
        data = cls(json.loads("{" + text[end + 2:]))
        data.cards_text = text[len(cls.BEFORE):end]
        return data

    def to_json(self):      # also for a plain dict
        text = getattr(self, "cards_text", None)
        cards = text if text is not None else json.dumps(self["cards"])
        rest = {k: v for k, v in dict.items(self) if k not in ("cards", "decks")}
        return "%s%s, %s%s, %s" % (UserData.BEFORE, cards, UserData.AFTER, json.dumps(self["decks"]), json.dumps(rest)[1:])

    def _read_cards(self, key="cards"):
        if key == "cards" and self.cards_text is not None:
            text, self.cards_text = self.cards_text, None
            super().__setitem__("cards", json.loads(text))

    # Whoever goes through everything, or copies it, gets the cards as well.
    def __iter__(self):
        self._read_cards()
        return super().__iter__()

    def keys(self):
        self._read_cards()
        return super().keys()

    def values(self):
        self._read_cards()
        return super().values()

    def items(self):
        self._read_cards()
        return super().items()

    def update(self, *args, **more):
        for key, value in dict(*args, **more).items():
            self[key] = value

    def __getitem__(self, key):
        self._read_cards(key)
        return super().__getitem__(key)

    def get(self, key, default=None):
        self._read_cards(key)
        return super().get(key, default)

    def __contains__(self, key):
        return key == "cards" and self.cards_text is not None or super().__contains__(key)

    def __setitem__(self, key, value):
        if key == "cards":
            self.cards_text = None
        super().__setitem__(key, value)


def load_data(user_id=None):
    """Load a user's game data. Creates default data if user has none.

    Returns a mutable dict — caller mutates it, then calls save_data().
    Same interface as the old JSON-file load_data().
    """
    import copy
    if not user_id:
        # Legacy fallback — shouldn't happen in multi-user mode
        return UserData(copy.deepcopy(DEFAULT_USER_DATA))

    conn = _get_conn()
    row = conn.execute(
        "SELECT data FROM users WHERE id=?", (int(user_id),)
    ).fetchone()

    if row is None:
        # User doesn't exist yet — create with defaults
        return UserData(copy.deepcopy(DEFAULT_USER_DATA))

    try:
        saved = UserData.from_json(row["data"])
    except (json.JSONDecodeError, TypeError):
        saved = UserData(copy.deepcopy(DEFAULT_USER_DATA))

    # Merge any missing default keys (forward compat)
    for key, val in DEFAULT_USER_DATA.items():
        if key not in saved:
            saved[key] = copy.deepcopy(val)

    return saved


def save_data(data, user_id=None):
    """Persist a user's game data dict to SQLite.

    Same interface as the old JSON-file save_data().
    """
    if not user_id:
        return
    conn = _get_conn()
    conn.execute("UPDATE users SET data=?, continent=? WHERE id=?",
                 (UserData.to_json(data), data.get("continent"), int(user_id)))
    conn.commit()


# ---------------------------------------------------------------------------
# Finished matches
# ---------------------------------------------------------------------------

def record_match(game_id, user_id, mode, source, won, rounds_won):
    """Store a player's result. Returns False if it was already stored.

    Does NOT commit: the save_data() that pays the match commits both, so a
    crash in between can neither lose the reward nor pay it twice."""
    conn = _get_conn()
    cur = conn.execute(
        """INSERT OR IGNORE INTO matches (game_id, user_id, mode, source, won, rounds_won)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (int(game_id), int(user_id), mode, source, int(won), int(rounds_won))
    )
    if cur.rowcount == 0:
        conn.rollback()   # nothing to save, so end the transaction here
        return False
    return True


# ---------------------------------------------------------------------------
# Ranked seasons
# ---------------------------------------------------------------------------

def get_rankings(user_id):
    """The player's row of every season they joined, newest first."""
    return [dict(r) for r in _get_conn().execute(
        "SELECT * FROM rankings WHERE user_id=? ORDER BY season DESC", (int(user_id),))]


def save_ranking(row):
    """Insert or replace a row. Like record_match(), it does NOT commit: the
    save_data() with the rewards that belong to it does."""
    columns = ("season", "user_id", "points", "rank", "wins", "losses", "draws", "end_goods", "announced")
    _get_conn().execute(
        f"INSERT OR REPLACE INTO rankings ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))})",
        [row.get(c, 0) if c != "end_goods" else row.get(c) for c in columns])


def leaderboard(season, continent=None):
    """Everybody (from this continent) who played a ranked match in the season, best
    first, with their name and position. Equal points share a position."""
    rows = [dict(r) for r in _get_conn().execute(
        """SELECT r.*, u.username FROM rankings r JOIN users u ON u.id = r.user_id
           WHERE season=? AND wins + losses + draws > 0
             AND (? IS NULL OR u.continent = ?)
           ORDER BY points DESC, wins DESC, username""", (int(season), continent, continent))]
    for i, row in enumerate(rows):
        tied = i and row["points"] == rows[i - 1]["points"]
        row["position"] = rows[i - 1]["position"] if tied else i + 1
    return rows


def unpaid_rankings(before_season):
    return [dict(r) for r in _get_conn().execute(
        "SELECT * FROM rankings WHERE season < ? AND end_goods IS NULL", (int(before_season),))]


def unannounced_rankings():
    return [dict(r) for r in _get_conn().execute(
        "SELECT * FROM rankings WHERE end_goods IS NOT NULL AND announced = 0 ORDER BY season")]


def set_announced(season, user_id):
    conn = _get_conn()
    conn.execute("UPDATE rankings SET announced=1 WHERE season=? AND user_id=?", (int(season), int(user_id)))
    conn.commit()


# ---------------------------------------------------------------------------
# Friends operations
# ---------------------------------------------------------------------------

def get_friends(user_id):
    """Return dict {friend_id: status} for a user."""
    conn = _get_conn()
    rows = conn.execute(
        "SELECT friend_id, status FROM friends WHERE user_id=?",
        (int(user_id),)
    ).fetchall()
    return {r["friend_id"]: r["status"] for r in rows}


def set_friend(user_id, friend_id, status):
    """Set or update a friendship status."""
    conn = _get_conn()
    conn.execute(
        """INSERT INTO friends (user_id, friend_id, status)
           VALUES (?, ?, ?)
           ON CONFLICT(user_id, friend_id) DO UPDATE SET status=excluded.status""",
        (int(user_id), int(friend_id), int(status))
    )
    conn.commit()


def delete_friend(user_id, friend_id):
    """Remove a friendship (both directions)."""
    conn = _get_conn()
    conn.execute(
        "DELETE FROM friends WHERE user_id=? AND friend_id=?",
        (int(user_id), int(friend_id))
    )
    conn.execute(
        "DELETE FROM friends WHERE user_id=? AND friend_id=?",
        (int(friend_id), int(user_id))
    )
    conn.commit()


def accept_friend(user_id, friend_id):
    """Accept a friend request — set both directions to status=2."""
    conn = _get_conn()
    conn.execute(
        """INSERT INTO friends (user_id, friend_id, status)
           VALUES (?, ?, 2)
           ON CONFLICT(user_id, friend_id) DO UPDATE SET status=2""",
        (int(user_id), int(friend_id))
    )
    conn.execute(
        """INSERT INTO friends (user_id, friend_id, status)
           VALUES (?, ?, 2)
           ON CONFLICT(user_id, friend_id) DO UPDATE SET status=2""",
        (int(friend_id), int(user_id))
    )
    conn.commit()


def load_all_friends():
    """Load all friendships into a dict for server startup.
    Returns {user_id: {friend_id: status}}."""
    conn = _get_conn()
    rows = conn.execute("SELECT user_id, friend_id, status FROM friends").fetchall()
    result = {}
    for r in rows:
        result.setdefault(r["user_id"], {})[r["friend_id"]] = r["status"]
    return result


# ---------------------------------------------------------------------------
# Migration helper — import existing JSON files into SQLite
# ---------------------------------------------------------------------------

def migrate_from_json(data_dir, users_json_path=None):
    """Import users.json + data_*.json files into SQLite.

    Safe to run multiple times — uses INSERT OR REPLACE.
    """
    import glob
    import copy

    init_db()
    conn = _get_conn()

    # 1. Import users.json
    users = []
    ujp = users_json_path or os.path.join(data_dir, "users.json")
    if os.path.exists(ujp):
        with open(ujp, "r") as f:
            users = json.load(f)
        print(f"[MIGRATE] Loaded {len(users)} users from {ujp}")
    else:
        print(f"[MIGRATE] No users.json found at {ujp}")

    # 2. For each user, load their data file and insert
    for u in users:
        uid = u["id"]
        data_file = os.path.join(data_dir, f"data_{uid}.json")
        if os.path.exists(data_file):
            with open(data_file, "r") as f:
                user_data = json.load(f)
        else:
            user_data = copy.deepcopy(DEFAULT_USER_DATA)
            print(f"[MIGRATE] No data file for user {uid}, using defaults")

        conn.execute(
            """INSERT OR REPLACE INTO users (id, username, avatar_image_id, created_date, data)
               VALUES (?, ?, ?, ?, ?)""",
            (
                int(uid),
                u.get("username", f"User_{uid}"),
                u.get("avatar_image_id", ""),
                u.get("created_date", ""),
                json.dumps(user_data),
            )
        )
        print(f"[MIGRATE] Imported user {uid} ({u.get('username', '?')})")

    # 3. Check for orphaned data files (no users.json entry)
    for data_file in glob.glob(os.path.join(data_dir, "data_*.json")):
        fname = os.path.basename(data_file)
        uid_str = fname.replace("data_", "").replace(".json", "")
        try:
            uid = int(uid_str)
        except ValueError:
            continue
        if not any(u["id"] == uid for u in users):
            with open(data_file, "r") as f:
                user_data = json.load(f)
            conn.execute(
                """INSERT OR IGNORE INTO users (id, username, avatar_image_id, created_date, data)
                   VALUES (?, ?, ?, ?, ?)""",
                (uid, f"User_{uid}", "", "", json.dumps(user_data))
            )
            print(f"[MIGRATE] Imported orphaned data file for user {uid}")

    conn.commit()
    total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    print(f"[MIGRATE] Done. {total} users in database.")


# ---------------------------------------------------------------------------
# CLI: run as script to migrate
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import sys
    args = sys.argv[1:]
    if args[:1] in (["code"], ["forget-code"]) and len(args) == 2:
        # For a player who lost the sign-in code. After forget-code the user ID opens the account once more.
        init_db()
        account = get_user_by_username(args[1]) or sys.exit("No account with this name.")
        if args[0] == "forget-code":
            set_sign_in(account["id"], code=None, code_used_from=None)
        print("User ID:", account["id"], " Sign-in code:", get_sign_in(account["id"])["code"] or "none")
        sys.exit()
    data_dir = args[0] if args else DATA_DIR
    print(f"[MIGRATE] Migrating from {data_dir} into {DB_PATH}")
    migrate_from_json(data_dir)
