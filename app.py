import sqlite3
from flask import Flask, request, render_template, url_for, session, redirect, flash, jsonify, g
from hashlib import sha256
from functools import wraps
import datetime
import json
import os
import re
import secrets
import threading
import time
import uuid as uuid_lib
import dotenv
import requests

dotenv.load_dotenv()
app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY")


"""
convention for json payload (POST /tags/add)

{
    "username": "username",   # either username or uuid is required
    "uuid": "uuid",           # optional, looked up from mojang if missing
    "tag": "tags",
    "notes": "notes"
}

api routes take an "api-key" header (or a logged in website session)
"""

API_KEY_HEADER = "api-key"
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}$")
BACKFILL_INTERVAL = 60 * 60  # seconds between retries for players with no uuid yet


def connect(path="database.db") -> tuple[sqlite3.Connection, sqlite3.Cursor]:
    # creates db if it doesn't exist
    con = sqlite3.connect(path)
    cursor = con.cursor()
    return con, cursor


# ---------------------------------------------------------------- mojang / uuids

class MojangError(Exception):
    """mojang api couldn't be reached or rate limited us (not the same as "player doesn't exist")"""


_mojang_cache: dict[str, tuple[float, tuple[str, str] | None]] = {}
_MOJANG_CACHE_TTL = 10 * 60


def is_uuid(value: str) -> bool:
    return bool(UUID_RE.match(value or ""))


def normalize_uuid(value: str) -> str:
    # stored without dashes, lowercase (same format mojang returns)
    return value.replace("-", "").lower()


def resolve_uuid(name: str) -> tuple[str, str] | None:
    """name -> (uuid, correctly cased name), None if no account has that name (nicks), MojangError if mojang is down"""
    key = name.lower()
    cached = _mojang_cache.get(key)
    if cached and cached[0] > time.time():
        return cached[1]

    try:
        r = requests.get(f"https://api.mojang.com/users/profiles/minecraft/{name}", timeout=5)
    except requests.RequestException as e:
        raise MojangError(repr(e))

    if r.status_code == 200:
        data = r.json()
        result = (normalize_uuid(data["id"]), data["name"])
    elif r.status_code in (204, 404):
        result = None
    else:
        raise MojangError(f"mojang returned {r.status_code}")

    _mojang_cache[key] = (time.time() + _MOJANG_CACHE_TTL, result)
    return result


def resolve_uuids(names: list[str]) -> dict[str, tuple[str, str]]:
    """bulk version for the backfill, {lowercase name: (uuid, name)}; names that don't exist are left out"""
    found = {}
    for i in range(0, len(names), 10):  # mojang allows 10 names per request
        chunk = names[i:i + 10]
        try:
            r = requests.post(
                "https://api.minecraftservices.com/minecraft/profile/lookup/bulk/byname",
                json=chunk, timeout=10
            )
        except requests.RequestException as e:
            raise MojangError(repr(e))
        if r.status_code != 200:
            raise MojangError(f"mojang returned {r.status_code}")
        for profile in r.json():
            found[profile["name"].lower()] = (normalize_uuid(profile["id"]), profile["name"])
    return found


def resolve_name(uuid: str) -> str | None:
    """uuid -> current name"""
    try:
        r = requests.get(f"https://api.minecraftservices.com/minecraft/profile/lookup/{uuid}", timeout=5)
    except requests.RequestException as e:
        raise MojangError(repr(e))
    if r.status_code == 200:
        return r.json()["name"]
    if r.status_code in (204, 404):
        return None
    raise MojangError(f"mojang returned {r.status_code}")


def free_username(cur, name: str, uuid: str | None) -> None:
    """
    usernames are still the primary key, so if a different player (who has since renamed)
    is still stored under `name`, move them to their current name first
    """
    cur.execute("SELECT uuid FROM player WHERE username = ?", (name,))
    row = cur.fetchone()
    if row is None or row[0] is None or row[0] == uuid:
        return
    try:
        new_name = resolve_name(row[0]) or row[0]
    except MojangError:
        new_name = row[0]
    if new_name.lower() == name.lower():
        new_name = row[0]
    cur.execute("UPDATE player SET username = ? WHERE uuid = ?", (new_name, row[0]))


def backfill_uuids() -> int:
    """look up uuids for any players that were only stored by name, returns how many were filled in"""
    con, cur = connect()
    cur.execute("SELECT username FROM player WHERE uuid IS NULL")
    names = [row[0] for row in cur.fetchall()]
    if not names:
        con.close()
        return 0

    try:
        found = resolve_uuids(names)
    except MojangError as e:
        print(f"[uuid backfill] mojang error, will retry later: {e}")
        con.close()
        return 0

    filled = 0
    for name in names:
        match = found.get(name.lower())
        if match is None:
            continue  # nicked / name doesn't exist anymore, retried next run
        uuid, real_name = match
        cur.execute("SELECT username FROM player WHERE uuid = ?", (uuid,))
        if cur.fetchone() is not None:
            print(f"[uuid backfill] {name} has uuid {uuid} which is already on another entry, skipping")
            continue
        cur.execute("UPDATE player SET uuid = ?, username = ? WHERE username = ?", (uuid, real_name, name))
        filled += 1

    con.commit()
    con.close()
    print(f"[uuid backfill] filled {filled}/{len(names)} missing uuids")
    return filled


def start_backfill_thread() -> None:
    def loop():
        while True:
            try:
                backfill_uuids()
            except Exception as e:
                print(f"[uuid backfill] failed: {e!r}")
            time.sleep(BACKFILL_INTERVAL)
    threading.Thread(target=loop, daemon=True).start()


# ---------------------------------------------------------------- auth

def hash_api_key(key: str) -> str:
    return sha256(key.encode()).hexdigest()


def current_user() -> str | None:
    """website session first, then the api-key header"""
    if "username" in session:
        return session["username"]
    key = request.headers.get(API_KEY_HEADER)
    if not key:
        return None
    con, cur = connect()
    cur.execute("SELECT username FROM user WHERE api_key = ?", (hash_api_key(key),))
    row = cur.fetchone()
    con.close()
    return row[0] if row else None


def login_required(f):
    # website pages, redirects to login
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'username' not in session:
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated_function


def api_auth_required(f):
    # api routes, accepts a session or an api-key header
    @wraps(f)
    def decorated_function(*args, **kwargs):
        user = current_user()
        if user is None:
            return jsonify({"success": False, "message": f"missing or invalid {API_KEY_HEADER} header"}), 401
        g.user = user
        return f(*args, **kwargs)
    return decorated_function


# ---------------------------------------------------------------- website

@app.route("/", methods=['GET'])
@login_required
def home():
    data, status = get_user(user=None, all=True)
    data.reverse()
    recent_players = 0
    tag_counts = {}
    for player in data:
        if datetime.datetime.strptime(player[4], "%Y-%m-%d %H:%M:%S") > (datetime.datetime.now() - datetime.timedelta(days=7)):
            recent_players += 1
        if player[2] in tag_counts:
            tag_counts[player[2]] += 1
        else:
            tag_counts[player[2]] = 1

    con, cur = connect()
    cur.execute("SELECT api_key FROM user WHERE username = ?", (session["username"],))
    row = cur.fetchone()
    con.close()
    has_api_key = row is not None and row[0] is not None

    return render_template("index.html", players=data, total_players=len(data), recent_players=recent_players,
                           tag_counts=tag_counts, has_api_key=has_api_key, active_page="blacklist")


@app.route("/login", methods=['GET', 'POST'])
def login():
    if 'username' in session:
        return redirect(url_for('home'))
    if request.method == 'GET':
        return render_template('login.html')
    if request.method == 'POST':
        username = request.form.get("username")
        password_hash = sha256(request.form.get("password").encode()).hexdigest()

        con, cur = connect()
        cur.execute("SELECT username, password FROM user WHERE username = ?", (username,))
        data = cur.fetchone()

        if data is not None and password_hash == data[1]:
            session["username"] = username
            return redirect(url_for("home"))
        flash("Incorrect username or password", "error")
        return render_template("login.html")


@app.route("/logout", methods=["GET", "POST"])
@login_required
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/settings/api-key", methods=['POST'])
@login_required
def generate_api_key():
    # replaces the old key, only the hash is stored so the key is shown once
    key = "as_" + secrets.token_urlsafe(32)
    con, cur = connect()
    cur.execute("UPDATE user SET api_key = ? WHERE username = ?", (hash_api_key(key), session["username"]))
    con.commit()
    con.close()
    return jsonify({"success": True, "api_key": key}), 200


@app.route("/whitelist_user", methods=['POST'])
@login_required
def whitelist_user():

    con, cur = connect()
    cur.execute("SELECT * FROM user WHERE username = ?", (session.get("username"),))
    data = cur.fetchone()

    # admin check
    if data[2] == 1:
        username = request.json["username"]
        password_hash = sha256(request.json["password"].encode()).hexdigest()
        cur.execute("""
            INSERT INTO user (username, password) VALUES (?, ?)
            ON CONFLICT(username) DO UPDATE SET password = excluded.password
        """, (username, password_hash))

        con.commit()
        con.close()

        return jsonify({"success": True, "message": f"Whitelisted user {username}"}), 200
    else:
        con.close()
        return jsonify({"success": False, "message": "You are not an admin"}), 400


# ---------------------------------------------------------------- /tags api

@app.route("/tags/query/<user>", methods=['GET'])
@api_auth_required
def query(user):
    data, status = get_user(user)
    if type(data) != str:
        data = {"username": data[0], "added_by": data[1], "tag": data[2], "notes": data[3], "uuid": data[6]}
    return jsonify(data), 200


@app.route("/tags/query-all", methods=['GET'])
@api_auth_required
def query_all():
    data, status = get_user(user=None, all=True)
    return data, status


@app.route("/tags/add", methods=['POST'])
@api_auth_required
def add_player():
    data = request.get_json(silent=True) or {}
    if data.get("username") is None and data.get("uuid") is None:
        return jsonify({"success": False, "message": "Query must include username or uuid"}), 400

    response, status = add_user(data.get("username"), added_by=data.get("added_by") or g.user,
                                tag=data.get("tag"), notes=data.get("notes"), uuid=data.get("uuid"))
    if status == 200:
        return jsonify({"success": True, "message": f"Added user {response}"}), 200
    return jsonify({"success": False, "message": f"Error adding user: {response}"}), 400


# ---------------------------------------------------------------- games

def parse_time(value) -> str | None:
    """unix seconds / unix ms / iso string -> "YYYY-MM-DD HH:MM:SS" utc (same format sqlite uses)"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        if value > 1e11:  # milliseconds
            value /= 1000
        dt = datetime.datetime.fromtimestamp(value, datetime.timezone.utc)
    else:
        dt = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(datetime.timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def game_to_dict(row: sqlite3.Row) -> dict:
    game = dict(row)
    game["map"] = game.pop("bw_map")
    game["data"] = json.loads(game["data"]) if game["data"] else None
    return game


@app.route("/games", methods=['GET'])
@login_required
def games():
    con, cur = connect()
    con.row_factory = sqlite3.Row
    cur = con.cursor()
    cur.execute("""
        SELECT g.*, COUNT(gp.username) AS player_count
        FROM game g LEFT JOIN game_player gp ON gp.game = g.id
        GROUP BY g.id
        ORDER BY g.timestamp DESC
    """)
    rows = [game_to_dict(r) for r in cur.fetchall()]
    cur.execute("SELECT api_key FROM user WHERE username = ?", (session["username"],))
    key_row = cur.fetchone()
    con.close()
    return render_template("games.html", games=rows, active_page="games",
                           has_api_key=key_row is not None and key_row["api_key"] is not None)


@app.route("/games/submit", methods=['POST'])
@api_auth_required
def submit_game():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"success": False, "message": "body must be a json object"}), 400
    players = data.get("players") or []
    if not isinstance(players, list) or not all(isinstance(p, dict) for p in players):
        return jsonify({"success": False, "message": "players must be a list of objects"}), 400

    try:
        started_at = parse_time(data.get("started_at"))
        ended_at = parse_time(data.get("ended_at"))
    except (ValueError, TypeError, OverflowError, OSError):
        return jsonify({"success": False, "message": "started_at / ended_at must be unix time or iso 8601"}), 400

    game_id = str(data.get("id") or uuid_lib.uuid4())
    con, cur = connect()
    try:
        cur.execute("""
            INSERT INTO game (id, timestamp, started_at, ended_at, server, mode, bw_map, winner, submitted_by, data)
            VALUES (?, COALESCE(?, CURRENT_TIMESTAMP), ?, ?, ?, ?, ?, ?, ?, ?)
        """, (game_id, ended_at or started_at, started_at, ended_at, data.get("server"), data.get("mode"),
              data.get("map"), data.get("winner"), g.user, json.dumps(data)))

        for p in players:
            uuid = p.get("uuid")
            uuid = normalize_uuid(uuid) if uuid and is_uuid(uuid) else None
            username = p.get("username") or uuid
            if username is None:
                continue
            cur.execute("""
                INSERT OR REPLACE INTO game_player (game, uuid, username, team, finals, kills, beds, deaths, fd, won, data)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (game_id, uuid, username, p.get("team"), p.get("finals"), p.get("kills"), p.get("beds"),
                  p.get("deaths"), p.get("fd"), p.get("won"), json.dumps(p)))
        con.commit()
    except sqlite3.IntegrityError:
        con.close()
        return jsonify({"success": False, "message": f"game {game_id} was already submitted"}), 409
    con.close()
    return jsonify({"success": True, "id": game_id}), 200


@app.route("/games/query/<game_id>", methods=['GET'])
@api_auth_required
def query_game(game_id):
    con, cur = connect()
    con.row_factory = sqlite3.Row
    cur = con.cursor()
    cur.execute("SELECT * FROM game WHERE id = ?", (game_id,))
    row = cur.fetchone()
    if row is None:
        con.close()
        return jsonify({"success": False, "message": "game not found"}), 404
    game = game_to_dict(row)

    # include blacklist tags for anyone in the game
    cur.execute("""
        SELECT gp.*, p.tag, p.notes FROM game_player gp
        LEFT JOIN player p ON p.uuid = gp.uuid OR (gp.uuid IS NULL AND p.username = gp.username)
        WHERE gp.game = ?
        ORDER BY gp.team, gp.username
    """, (game_id,))
    game["players"] = []
    for p in cur.fetchall():
        p = dict(p)
        p.pop("game")
        p["data"] = json.loads(p["data"]) if p["data"] else None
        game["players"].append(p)
    con.close()
    return jsonify(game), 200


@app.route("/games/query-all", methods=['GET'])
@api_auth_required
def query_all_games():
    limit = min(request.args.get("limit", 100, type=int), 1000)
    offset = request.args.get("offset", 0, type=int)
    con, cur = connect()
    con.row_factory = sqlite3.Row
    cur = con.cursor()
    cur.execute("SELECT * FROM game ORDER BY timestamp DESC LIMIT ? OFFSET ?", (limit, offset))
    rows = [game_to_dict(r) for r in cur.fetchall()]
    con.close()
    return jsonify(rows), 200


# ---------------------------------------------------------------- db

# should maybe make default 0 for stats
def init_db(path="database.db") -> None:
    con, cur = connect()
    cur.execute("""
            CREATE TABLE IF NOT EXISTS user (
                username TEXT PRIMARY KEY,
                password TEXT NOT NULL,
                admin BOOLEAN NOT NULL DEFAULT 0,
                api_key TEXT UNIQUE
            )
        """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS player (
            username TEXT PRIMARY KEY COLLATE NOCASE,
            added_by TEXT,
            tag TEXT NOT NULL CHECK (tag IN ('blatant', 'closet', 'booster', 'sniper', 'toggler', 'alt')),
            notes TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            stats TEXT,
            uuid TEXT,
            FOREIGN KEY (stats) REFERENCES stats(username) ON DELETE SET NULL
        )
    """)

    # older databases were created before the uuid column existed
    cur.execute("PRAGMA table_info(player)")
    if "uuid" not in [col[1] for col in cur.fetchall()]:
        cur.execute("ALTER TABLE player ADD COLUMN uuid TEXT")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS player_uuid ON player(uuid)")

    cur.execute("""
            CREATE TABLE IF NOT EXISTS stats (
                username TEXT PRIMARY KEY COLLATE NOCASE,
                star INT,
                fkdr REAL,
                wins INT,
                finals INT,
                beds INT,
                wlr REAL,
                bblr REAL,
                fps REAL,
                fpw REAL
            )
        """)


    # games were reworked, move the old single-player game tables out of the way
    cur.execute("PRAGMA table_info(game)")
    if "player" in [col[1] for col in cur.fetchall()]:
        cur.execute("SELECT (SELECT COUNT(*) FROM game) + (SELECT COUNT(*) FROM game_player)")
        if cur.fetchone()[0] == 0:
            cur.execute("DROP TABLE game_player")
            cur.execute("DROP TABLE game")
        else:
            cur.execute("ALTER TABLE game_player RENAME TO game_player_legacy")
            cur.execute("ALTER TABLE game RENAME TO game_legacy")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS game (
            id TEXT PRIMARY KEY,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,  -- when the game ended (or was submitted)
            started_at DATETIME,
            ended_at DATETIME,
            server TEXT,
            mode TEXT,
            bw_map TEXT,
            winner TEXT,
            submitted_by TEXT,
            data TEXT  -- full submitted json, for fields that don't have their own column yet
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS game_timestamp ON game(timestamp)")

    # one row per player per game
    cur.execute("""
        CREATE TABLE IF NOT EXISTS game_player (
            game TEXT NOT NULL REFERENCES game(id) ON DELETE CASCADE,
            uuid TEXT,
            username TEXT NOT NULL COLLATE NOCASE,
            team TEXT,
            finals INTEGER,
            kills INTEGER,
            beds INTEGER,
            deaths INTEGER,
            fd BOOLEAN,
            won BOOLEAN,
            data TEXT,
            PRIMARY KEY (game, username)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS game_player_uuid ON game_player(uuid)")

    # create main admin user
    cur.execute("""
        INSERT INTO user (username, password, admin) VALUES (?, ?, ?)
        ON CONFLICT DO NOTHING
    """, (os.getenv("ADMIN_USERNAME"), sha256(os.getenv("ADMIN_PASSWORD").encode()).hexdigest(), True))

    con.commit()
    con.close()


# overwrite if already exists
def add_user(username, added_by, tag, notes, stats=None, uuid=None) -> tuple[str, int]:
    """returns (stored username, 200) or (error, 400)"""
    try:
        # fill in whichever of username / uuid is missing
        if uuid is not None:
            if not is_uuid(uuid):
                return "invalid uuid", 400
            uuid = normalize_uuid(uuid)
            if username is None:
                username = resolve_name(uuid)
                if username is None:
                    return "no player with that uuid", 400
        else:
            try:
                resolved = resolve_uuid(username)
            except MojangError:
                resolved = None  # mojang down, stored by name and the backfill picks it up later
            if resolved is not None:
                uuid, username = resolved

        con, cur = connect()

        # find the existing entry: by uuid first, otherwise an entry that only has this name
        existing = None
        if uuid is not None:
            cur.execute("SELECT rowid FROM player WHERE uuid = ?", (uuid,))
            existing = cur.fetchone()
        if existing is None:
            cur.execute("SELECT rowid FROM player WHERE username = ? AND (uuid IS NULL OR ? IS NULL)", (username, uuid))
            existing = cur.fetchone()

        free_username(cur, username, uuid)
        if existing is not None:
            cur.execute(
                "UPDATE player SET username = ?, uuid = COALESCE(?, uuid), added_by = ?, tag = ?, notes = ? WHERE rowid = ?",
                (username, uuid, added_by, tag, notes, existing[0])
            )
        else:
            cur.execute(
                "INSERT INTO player (username, added_by, tag, notes, uuid) VALUES (?, ?, ?, ?, ?)",
                (username, added_by, tag, notes, uuid)
            )
        con.commit()
        con.close()
        return username, 200
    except Exception as e:
        return repr(e), 400


def find_player(cur, user: str):
    """look up a player by uuid or name, names are turned into uuids so renamed players still match"""
    if is_uuid(user):
        cur.execute("SELECT * FROM player WHERE uuid = ?", (normalize_uuid(user),))
        return cur.fetchone()

    try:
        resolved = resolve_uuid(user)
    except MojangError:
        # can't reach mojang, best effort by name
        cur.execute("SELECT * FROM player WHERE username = ?", (user,))
        return cur.fetchone()

    if resolved is None:
        # no account with this name (nick), only entries that were added by name can match
        cur.execute("SELECT * FROM player WHERE username = ? AND uuid IS NULL", (user,))
        return cur.fetchone()

    uuid, name = resolved
    cur.execute("SELECT * FROM player WHERE uuid = ?", (uuid,))
    row = cur.fetchone()
    if row is not None:
        if row[0] != name:
            # player renamed since they were added
            free_username(cur, name, uuid)
            cur.execute("UPDATE player SET username = ? WHERE uuid = ?", (name, uuid))
            cur.connection.commit()
            cur.execute("SELECT * FROM player WHERE uuid = ?", (uuid,))
            row = cur.fetchone()
        return row

    # entry stored by name only, attach the uuid now that we know it
    cur.execute("SELECT * FROM player WHERE username = ? AND uuid IS NULL", (user,))
    row = cur.fetchone()
    if row is not None:
        cur.execute("UPDATE player SET uuid = ?, username = ? WHERE username = ?", (uuid, name, row[0]))
        cur.connection.commit()
        cur.execute("SELECT * FROM player WHERE uuid = ?", (uuid,))
        row = cur.fetchone()
    return row


def get_user(user, all=False) -> tuple[str, int]:
    con = None
    try:
        con, cur = connect()
        if all:
            cur.execute(
                "SELECT * FROM player"
            )
            data = cur.fetchall()
            con.close()
            if data is None:
                return "", 400
            return data, 200
        else:
            data = find_player(cur, user)
            con.close()
            if data is None:
                return "", 400
            return data, 200
    except Exception as e:
        if con is not None:
            con.close()
        return repr(e), 400



if __name__ == "__main__":
    init_db()
    # the debug reloader imports this file twice, only run the backfill in the real process
    if not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        start_backfill_thread()
    app.run(port=os.getenv("PORT"))
