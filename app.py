import datetime
import hmac
import json
import math

import matching
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from functools import wraps
from hashlib import sha256

import dotenv
import requests
from flask import Flask, request, render_template, url_for, session, redirect, flash, jsonify, g, send_file
from werkzeug.exceptions import HTTPException
from werkzeug.security import generate_password_hash, check_password_hash

dotenv.load_dotenv()

DB_PATH = os.getenv("DATABASE_PATH", "database.db")
MOD_FILES_DIR = os.getenv("MOD_FILES_DIR", "mod_files")  # uploaded mod jars
API_KEY_HEADER = "api-key"
# the account from .env: always an admin, and the only one who can take admin rights away from other admins or
# disable / delete an admin's account. nobody can disable, delete or demote it
SUPER_ADMIN = (os.getenv("ADMIN_USERNAME") or "").strip() or None
# optional: lets the website refresh a player's stats itself (overall from hypixel, daily / weekly from urchin)

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY")
if not app.secret_key:
    raise RuntimeError("SECRET_KEY is not set (see .env_example)")
app.config.update(
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,  # a game record is a few kB, this is plenty
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_HTTPONLY=True,
    # on unless turned off: set SECURE_COOKIES=0 only to log in over plain http (local testing)
    SESSION_COOKIE_SECURE=os.getenv("SECURE_COOKIES", "1").strip().lower() not in ("0", "false", "no", "off"),
)

"""
Every route that reads or writes data needs either a logged in website session or an "api-key" header.
The full list of api routes is in README.md.
"""

TAG_TYPES = ("blatant", "closet", "booster", "sniper", "toggler", "alt")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}$")
NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,16}$")
SKIN_HASH_RE = re.compile(r"^[0-9a-fA-F]{16,128}$")
BACKFILL_INTERVAL = 60 * 60  # seconds between retries for players with no uuid yet


def own_copy(alias: str = "g") -> str:
    """
    sql: the game row is the submitter's own copy of that game. a game two people sent (teammates or opponents both
    running the mod) is stored twice and the later copy gets duplicate_of; for everyone's games only the first copy
    counts, but each person's own games / record need their own copy (their result, their side). this keeps exactly
    one copy per submitter per real game (their first, if they somehow sent it twice)
    """
    return (f"NOT EXISTS (SELECT 1 FROM game o WHERE o.submitted_by = {alias}.submitted_by AND o.rowid < {alias}.rowid "
            f"AND (o.id = COALESCE({alias}.duplicate_of, {alias}.id) OR o.duplicate_of = COALESCE({alias}.duplicate_of, {alias}.id)))")
FINALS_TOLERANCE = 25  # same defaults as the mod's Denicker
BEDS_TOLERANCE = 15


# ---------------------------------------------------------------- db connection

def connect(path: str = DB_PATH, timeout: float = 10) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=timeout)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def write_lock(con: sqlite3.Connection) -> None:
    """
    takes the database's write lock now, until commit / rollback: two copies of one game sent at the same second (two
    people leaving together) would otherwise each look for the other before either is stored, and both stay unlinked
    """
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")


def db() -> sqlite3.Connection:
    """one connection per request, closed in teardown"""
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(exc):
    con = g.pop("db", None)
    if con is not None:
        con.close()


# ---------------------------------------------------------------- small helpers

def is_uuid(value) -> bool:
    return isinstance(value, str) and bool(UUID_RE.match(value))


def normalize_uuid(value: str) -> str:
    # stored without dashes, lowercase (same format mojang returns)
    return value.replace("-", "").lower()


def clean_uuid(value) -> str | None:
    return normalize_uuid(value) if is_uuid(value) else None


def is_name(value) -> bool:
    return isinstance(value, str) and bool(NAME_RE.match(value))


def as_int(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.replace(",", "").strip()  # "44,230" as copied from chat
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def as_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def as_bool(value) -> bool | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value.lower() in ("1", "true", "yes")
    return bool(value)


def first(d: dict, *keys):
    """first non-null value among several spellings of a key (camelCase from the mod, snake_case from scripts)"""
    for k in keys:
        if d.get(k) is not None:
            return d[k]
    return None


def parse_time(value) -> str | None:
    """unix seconds / unix ms / iso string -> "YYYY-MM-DD HH:MM:SS" utc (same format sqlite uses)"""
    if value is None or value == "" or value == 0:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value > 1e11:  # milliseconds
            value /= 1000
        dt = datetime.datetime.fromtimestamp(value, datetime.timezone.utc)
    else:
        dt = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(datetime.timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def to_ms(sql_time: str | None) -> int | None:
    if not sql_time:
        return None
    dt = datetime.datetime.strptime(sql_time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    return int(dt.timestamp() * 1000)


CLOCK_STEP = 15 * 60  # pc clocks that are off are nearly always off by whole hours or quarter hours (time zone / summer time)


def clock_shift(seconds: float) -> int:
    """how far to move a pc clock's times: whole quarter hours when it's within 3 minutes of one, else as measured"""
    q = round(seconds / CLOCK_STEP) * CLOCK_STEP
    return int(q) if abs(seconds - q) <= 180 else int(round(seconds))


def shift_sql(sql_time: str | None, seconds: int) -> str | None:
    if not sql_time:
        return sql_time
    return (datetime.datetime.strptime(sql_time, "%Y-%m-%d %H:%M:%S")
            + datetime.timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")


def clock_error(started_at, ended_at, now: str, sent_at=None) -> int:
    """
    seconds to add to a game's times because the sender's pc clock was off: from "sentAt" (the mod's clock when it
    sent it) for a game sent within 6 hours of its end by that clock (sent live: the clock was the same then; an old
    game the mod backfills may have been recorded before the clock went wrong, or after it was fixed), else only when
    the game would have ended in the future (the clock ran ahead). 0 when fine
    """
    now_dt = datetime.datetime.strptime(now, "%Y-%m-%d %H:%M:%S")
    latest = max(t for t in (started_at, ended_at) if t)
    if sent_at:
        sent = datetime.datetime.strptime(sent_at, "%Y-%m-%d %H:%M:%S")
        if (sent - datetime.datetime.strptime(latest, "%Y-%m-%d %H:%M:%S")).total_seconds() <= 6 * 3600:
            off = (now_dt - sent).total_seconds()
            return clock_shift(off) if abs(off) > 90 else 0
    ahead = (datetime.datetime.strptime(latest, "%Y-%m-%d %H:%M:%S") - now_dt).total_seconds()
    if ahead <= 120:
        return 0
    shift = -clock_shift(ahead)
    return shift if ahead + shift <= 120 else -int(round(ahead))


def now_sql() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def fail(message: str, status: int = 400):
    return jsonify({"success": False, "message": message}), status


def json_body() -> dict | None:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


def body_args() -> dict:
    """the json body as filter arguments: missing / null values dropped, everything but booleans as strings"""
    return {k: v if isinstance(v, bool) else str(v) for k, v in (json_body() or {}).items()
            if v is not None and not isinstance(v, (list, dict))}


# ---------------------------------------------------------------- mojang / uuids

class MojangError(Exception):
    """mojang api couldn't be reached or rate limited us (not the same as "player doesn't exist")"""


_mojang_cache: dict[str, tuple[float, tuple[str, str] | None]] = {}
_mojang_lock = threading.Lock()
_MOJANG_CACHE_TTL = 10 * 60
_MOJANG_CACHE_MAX = 20_000


def _cache_put(key: str, value) -> None:
    with _mojang_lock:
        if len(_mojang_cache) >= _MOJANG_CACHE_MAX:
            now = time.time()
            for k in [k for k, v in _mojang_cache.items() if v[0] <= now]:
                del _mojang_cache[k]
            if len(_mojang_cache) >= _MOJANG_CACHE_MAX:
                _mojang_cache.clear()
        _mojang_cache[key] = (time.time() + _MOJANG_CACHE_TTL, value)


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

    _cache_put(key, result)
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
    row = cur.execute("SELECT uuid FROM player WHERE username = ?", (name,)).fetchone()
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
    """look up uuids for real players that were only stored by name, returns how many were filled in"""
    con = connect()
    try:
        names = [r[0] for r in con.execute("SELECT username FROM player WHERE uuid IS NULL AND nick = 0")]
        if not names:
            return 0
        try:
            found = resolve_uuids(names)
        except MojangError as e:
            print(f"[uuid backfill] mojang error, will retry later: {e}")
            return 0

        filled = 0
        for name in names:
            match = found.get(name.lower())
            if match is None:
                continue  # name doesn't exist (anymore), retried next run
            uuid, real_name = match
            if con.execute("SELECT 1 FROM player WHERE uuid = ?", (uuid,)).fetchone() is not None:
                print(f"[uuid backfill] {name} has uuid {uuid} which is already on another entry, skipping")
                continue
            con.execute("UPDATE player SET uuid = ?, username = ? WHERE username = ?", (uuid, real_name, name))
            filled += 1
        con.commit()
        print(f"[uuid backfill] filled {filled}/{len(names)} missing uuids")
        return filled
    finally:
        con.close()


_backfill_started = False
_backfill_lock = threading.Lock()


def start_backfill_thread() -> None:
    global _backfill_started
    with _backfill_lock:
        if _backfill_started:
            return
        _backfill_started = True

    def loop():
        while True:
            try:
                backfill_uuids()
            except Exception as e:
                print(f"[uuid backfill] failed: {e!r}")
            time.sleep(BACKFILL_INTERVAL)
    threading.Thread(target=loop, daemon=True).start()


@app.before_request
def _start_background_jobs():
    # started on the first request so it also runs under gunicorn / waitress, not only `python app.py`
    if not _backfill_started:
        start_backfill_thread()


# ---------------------------------------------------------------- auth

def hash_api_key(key: str) -> str:
    return sha256(key.encode()).hexdigest()


def hash_password(password: str) -> str:
    return generate_password_hash(password)


def password_matches(stored: str, password: str) -> tuple[bool, bool]:
    """(matches, needs rehash). old accounts were stored as plain unsalted sha256 hex"""
    if re.fullmatch(r"[0-9a-f]{64}", stored or ""):
        return hmac.compare_digest(stored, sha256(password.encode()).hexdigest()), True
    try:
        return check_password_hash(stored, password), False
    except (ValueError, TypeError):
        return False, False


def current_user() -> str | None:
    """website session first, then the api-key header"""
    if "username" in session:
        return session_user()
    key = request.headers.get(API_KEY_HEADER)
    if not key:
        return None
    row = db().execute("SELECT username, api_key_plain FROM user WHERE api_key = ? AND disabled = 0",
                       (hash_api_key(key),)).fetchone()
    if row is None:
        return None
    if row[1] is None:
        # keys made before they could be shown again were only stored hashed: keep the one the mod just sent,
        # so Settings can show it from now on
        db().execute("UPDATE user SET api_key_plain = ? WHERE username = ? AND api_key_plain IS NULL", (key, row[0]))
        db().commit()
    return row[0]


def session_user() -> str | None:
    """the logged in account, or None (and the session is ended) once it was disabled or deleted by an admin"""
    username = session.get("username")
    if username is None:
        return None
    if "account_ok" not in g:
        g.account_ok = db().execute("SELECT 1 FROM user WHERE username = ? AND disabled = 0", (username,)).fetchone() is not None
    if not g.account_ok:
        session.clear()
        return None
    return username


def is_admin(username: str) -> bool:
    row = db().execute("SELECT admin FROM user WHERE username = ? AND disabled = 0", (username,)).fetchone()
    return bool(row and row[0])


def is_super_admin(username: str | None) -> bool:
    return bool(username) and username == SUPER_ADMIN


def can_release_mod(username: str | None) -> bool:
    """uploading, switching and deleting mod versions: the super admin only, since every user's mod is told to get
    (and may install) whatever is current"""
    return is_super_admin(username) and is_admin(username)


def login_required(f):
    # website pages, redirects to login
    @wraps(f)
    def decorated_function(*args, **kwargs):
        user = session_user()
        if user is None:
            return redirect(url_for("login"))
        g.user = user
        return f(*args, **kwargs)
    return decorated_function


# ---------------------------------------------------------------- rate limits (in memory, per server process)

API_RATE_LIMIT = 300  # requests per minute per api key
_rate_lock = threading.Lock()
_rate_hits: dict[str, deque] = {}


def rate_limited(bucket: str, limit: int, window: float) -> int:
    """
    counts one request for bucket; returns 0 if it's allowed, else the seconds until it would be
    (sliding window: at most `limit` requests in any `window` seconds)
    """
    now = time.monotonic()
    with _rate_lock:
        hits = _rate_hits.setdefault(bucket, deque())
        while hits and now - hits[0] >= window:
            hits.popleft()
        if len(hits) >= limit:
            return max(1, int(window - (now - hits[0])) + 1)
        hits.append(now)
        return 0


def too_many(message: str, retry_after: int):
    response, status = fail(message, 429)
    response.headers["Retry-After"] = str(retry_after)
    return response, status


def api_auth_required(f):
    # api routes, accepts a session or an api-key header; api keys get API_RATE_LIMIT requests a minute
    @wraps(f)
    def decorated_function(*args, **kwargs):
        user = current_user()
        if user is None:
            return fail(f"missing or invalid {API_KEY_HEADER} header", 401)
        g.user = user
        if "username" not in session:  # came in with the api key (the mod, scripts)
            wait = rate_limited("key:" + hash_api_key(request.headers.get(API_KEY_HEADER, "")), API_RATE_LIMIT, 60)
            if wait:
                return too_many(f"rate limit: at most {API_RATE_LIMIT} requests a minute per api key, "
                                f"try again in {wait}s", wait)
        return f(*args, **kwargs)
    return decorated_function


def has_api_key(username: str) -> bool:
    row = db().execute("SELECT api_key FROM user WHERE username = ?", (username,)).fetchone()
    return row is not None and row[0] is not None


@app.errorhandler(HTTPException)
def http_error(e: HTTPException):
    # api clients (the mod) get json errors instead of html pages
    if request.accept_mimetypes.accept_html and not request.headers.get(API_KEY_HEADER):
        return e
    return fail(e.description or e.name, e.code or 500)


# ---------------------------------------------------------------- website pages

@app.route("/", methods=["GET"])
@login_required
def home():
    players = [tag_to_dict(r) for r in db().execute("""
        SELECT p.*, s.star, s.fkdr, s.wlr, s.finals, s.beds, s.wins, s.updated_at AS stats_updated,
               (SELECT COUNT(*) FROM game_player gp WHERE gp.uuid = p.uuid AND p.uuid IS NOT NULL) AS games_seen
        FROM player p LEFT JOIN player_stats s ON s.uuid = p.uuid
        ORDER BY p.timestamp DESC
    """)]
    attach_mains(players)
    week_ago = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    recent_players = sum(1 for p in players if (p["timestamp"] or "") > week_ago)
    tag_counts = {}
    for p in players:
        tag_counts[p["tag"]] = tag_counts.get(p["tag"], 0) + 1

    return render_template("index.html", players=players, total_players=len(players), recent_players=recent_players,
                           tag_counts=tag_counts, tag_types=TAG_TYPES, is_admin=is_admin(g.user),
                           account_names=account_mc_names(db()),  # searching any of someone's names finds their tags
                           has_api_key=has_api_key(g.user), active_page="blacklist")


@app.route("/games", methods=["GET"])
@login_required
def games():
    # the table, filters and charts are loaded from /games/search, /games/trends and /games/filters
    return render_template("games.html", active_page="games", has_api_key=has_api_key(g.user))


@app.route("/denick", methods=["GET"])
@login_required
def denick_page():
    return render_template("denick.html", active_page="denick", has_api_key=has_api_key(g.user))


@app.route("/login", methods=["GET", "POST"])
def login():
    if "username" in session:
        return redirect(url_for("home"))
    if request.method == "GET":
        return render_template("login.html")

    username = request.form.get("username") or ""
    password = request.form.get("password") or ""
    row = db().execute("SELECT username, password, disabled FROM user WHERE username = ?", (username,)).fetchone()
    if row is not None:
        ok, rehash = password_matches(row["password"], password)
        if ok and row["disabled"]:
            flash("This account has been disabled by an admin", "error")
            return render_template("login.html")
        if ok:
            if rehash:
                db().execute("UPDATE user SET password = ? WHERE username = ?", (hash_password(password), username))
                db().commit()
            session.clear()
            session["username"] = row["username"]
            return redirect(url_for("home"))
    flash("Incorrect username or password", "error")
    return render_template("login.html")


@app.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/settings/api-key", methods=["POST"])
@login_required
def generate_api_key():
    # replaces the old key. the hash is what requests are checked against, the key itself is kept so Settings can
    # show it again
    key = "as_" + secrets.token_urlsafe(32)
    db().execute("UPDATE user SET api_key = ?, api_key_plain = ? WHERE username = ?", (hash_api_key(key), key, g.user))
    db().commit()
    return jsonify({"success": True, "api_key": key}), 200


@app.route("/settings/api-key/show", methods=["POST"])
@login_required
def show_api_key():
    """the user's current api key; null for a key made before keys were kept (it is kept once the mod uses it)"""
    row = db().execute("SELECT api_key, api_key_plain FROM user WHERE username = ?", (g.user,)).fetchone()
    if row is None or row[0] is None:
        return jsonify({"success": True, "api_key": None, "has_key": False}), 200
    return jsonify({"success": True, "api_key": row[1], "has_key": True}), 200



# ---------------------------------------------------------------- each user's own hypixel / urchin keys

HYPIXEL_KEY_RE = re.compile(r"^[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}$")
URCHIN_KEY_RE = re.compile(r"^[A-Za-z0-9_.\-]{8,128}$")
KEY_CHECK_UUID = "069a79f444e94726a5befca90e38aaf5"  # any real account; only the key's answer matters


def user_stat_keys(username: str | None) -> dict:
    """the user's own hypixel / urchin api keys (from Settings), None where they haven't added one"""
    row = db().execute("SELECT hypixel_key, urchin_key FROM user WHERE username = ?", (username,)).fetchone() \
        if username else None
    return {"hypixel": row["hypixel_key"] if row else None, "urchin": row["urchin_key"] if row else None}


def can_refresh(username: str | None) -> dict:
    keys = user_stat_keys(username)
    return {"overall": bool(keys["hypixel"]), "periods": bool(keys["urchin"]), "tags": bool(keys["urchin"])}


def key_hint(key: str | None) -> str | None:
    """what settings shows of a saved key: only its end"""
    return f"…{key[-4:]}" if key else None


def check_stat_key(kind: str, key: str) -> str | None:
    """one test request with the key: an error message if the api rejects it, None if it works (or can't be reached)"""
    try:
        if kind == "hypixel":
            r = requests.get("https://api.hypixel.net/v2/player", params={"uuid": KEY_CHECK_UUID},
                             headers={"API-Key": key}, timeout=8)
        else:
            r = requests.get("https://api.urchin.gg/v3/player/sessions/daily", params={"player": KEY_CHECK_UUID},
                             headers={"X-API-Key": key}, timeout=8)
    except requests.RequestException:
        return None  # can't tell right now: keep it, a refresh will say if it's wrong
    if r.status_code in (401, 403):
        return f"{'Hypixel' if kind == 'hypixel' else 'Urchin'} rejected that key"
    return None


@app.url_defaults
def static_version(endpoint, values):
    """
    static links carry the file's modified time (?v=...), so browsers and cloudflare fetch the new js / css right after
    an update instead of running a cached old copy against the new pages
    """
    if endpoint == "static" and "filename" in values and "v" not in values:
        try:
            values["v"] = int(os.path.getmtime(os.path.join(app.static_folder, values["filename"])))
        except OSError:
            pass


@app.context_processor
def settings_keys():
    """the settings window shows whether the user has saved hypixel / urchin keys (only their last characters)"""
    username = session.get("username")
    if not username:
        return {}
    keys = user_stat_keys(username)
    return {"hypixel_key_hint": key_hint(keys["hypixel"]), "urchin_key_hint": key_hint(keys["urchin"])}


@app.route("/settings/stat-keys", methods=["POST"])
@login_required
def save_stat_keys():
    """
    body {"hypixel_key"?: ..., "urchin_key"?: ...}: a key saves it (after one test request), "" removes it,
    a missing field leaves it as it is. used to refresh players' stats from the website
    """
    data = json_body() or {}
    changes = {}
    for kind, column, pattern in (("hypixel", "hypixel_key", HYPIXEL_KEY_RE), ("urchin", "urchin_key", URCHIN_KEY_RE)):
        if f"{kind}_key" not in data:
            continue
        key = str(data[f"{kind}_key"] or "").strip()
        if key and not pattern.match(key):
            return fail(f"that doesn't look like {'a Hypixel' if kind == 'hypixel' else 'an Urchin'} API key")
        if key:
            error = check_stat_key(kind, key)
            if error:
                return fail(error)
        changes[column] = key or None
    for column, key in changes.items():
        db().execute(f"UPDATE user SET {column} = ? WHERE username = ?", (key, g.user))
    db().commit()
    keys = user_stat_keys(g.user)
    return jsonify({"success": True, "hypixel": key_hint(keys["hypixel"]), "urchin": key_hint(keys["urchin"])}), 200

# ---------------------------------------------------------------- admin page

@app.context_processor
def nav_admin():
    """the sidebar shows the Admin link to admins only"""
    username = session.get("username")
    admin = bool(username) and is_admin(username)
    return {"nav_is_admin": admin, "nav_is_super_admin": admin and is_super_admin(username)}


def admin_users() -> list[dict]:
    """every website account with its minecraft names, games, tags and keys, for the admin page"""
    con = db()
    users = {r["username"]: {
        "username": r["username"], "admin": bool(r["admin"]), "api_key": r["api_key"] is not None,
        "disabled": bool(r["disabled"]), "super": is_super_admin(r["username"]),
        "hypixel_key": r["hypixel_key"] is not None, "urchin_key": r["urchin_key"] is not None,
        "names": {}, "games": 0, "wins": 0, "losses": 0, "last_game": None, "tags": 0, "last_tag": None,
    } for r in con.execute("SELECT username, admin, disabled, api_key, hypixel_key, urchin_key FROM user")}

    def name_seen(user, name, at, kind):
        u = users.get(user)
        if u is None or not name:
            return
        n = u["names"].setdefault(name.lower(), {"name": name, "games": 0, "tags": 0, "last": None})
        n[kind] += 1
        if at and (n["last"] is None or at > n["last"]):
            n["last"], n["name"] = at, name  # latest capitalisation

    for r in con.execute(f"SELECT submitted_by, submitter_name, timestamp, result FROM game g WHERE {own_copy()}"):
        u = users.get(r["submitted_by"])
        if u is None:
            continue
        u["games"] += 1
        u["wins"] += r["result"] == "WIN"
        u["losses"] += r["result"] == "LOSS"
        u["last_game"] = max(filter(None, (u["last_game"], r["timestamp"])), default=None)
        name_seen(r["submitted_by"], r["submitter_name"], r["timestamp"], "games")
    for r in con.execute("SELECT added_by, added_by_name, timestamp FROM player"):
        u = users.get(r["added_by"])
        if u is None:
            continue
        u["tags"] += 1
        u["last_tag"] = max(filter(None, (u["last_tag"], r["timestamp"])), default=None)
        name_seen(r["added_by"], r["added_by_name"], r["timestamp"], "tags")

    out = []
    for u in users.values():
        u["names"] = sorted(u["names"].values(), key=lambda n: n["last"] or "", reverse=True)
        u["last_active"] = max(filter(None, (u["last_game"], u["last_tag"])), default=None)
        out.append(u)
    out.sort(key=lambda u: (not u["super"], not u["admin"], u["disabled"], -(u["games"] + u["tags"]), u["username"].lower()))
    return out


def former_accounts() -> list[dict]:
    """names games or tags are still filed under whose account was deleted (their data kept), for moving them on"""
    con = db()
    out = {}
    for name, count in con.execute("SELECT submitted_by, COUNT(*) FROM game WHERE submitted_by IS NOT NULL "
                                   "AND submitted_by NOT IN (SELECT username FROM user) GROUP BY submitted_by"):
        out.setdefault(name, {"username": name, "games": 0, "tags": 0})["games"] = count
    for name, count in con.execute("SELECT added_by, COUNT(*) FROM player WHERE added_by IS NOT NULL "
                                   "AND added_by NOT IN (SELECT username FROM user) GROUP BY added_by"):
        out.setdefault(name, {"username": name, "games": 0, "tags": 0})["tags"] = count
    return sorted(out.values(), key=lambda f: f["username"].lower())


@app.route("/admin", methods=["GET"])
@login_required
def admin_page():
    if not is_admin(g.user):
        return redirect(url_for("home"))
    return render_template("admin.html", active_page="admin", has_api_key=has_api_key(g.user), users=admin_users(),
                           me=g.user, me_super=is_super_admin(g.user), super_admin=SUPER_ADMIN,
                           former=former_accounts(),
                           conflict_games=db().execute(
                               "SELECT COUNT(*) FROM game WHERE duplicate_of IS NULL AND conflicts > 0").fetchone()[0])


def admin_target(data):
    """(the account row the admin action in the body is about, None) or (None, error response)"""
    if not is_admin(g.user):
        return None, fail("You are not an admin", 403)
    username = str(data.get("username") or "").strip()
    row = db().execute("SELECT username, admin, disabled FROM user WHERE username = ?", (username,)).fetchone()
    if row is None:
        return None, fail("no account with that name", 404)
    return row, None


def manage_refusal(target) -> str | None:
    """
    why g.user may not disable / delete that account, or None if they may. admins manage normal accounts; only the
    super admin (.env's ADMIN_USERNAME) manages other admins; nobody manages the super admin or themselves
    """
    if target["username"] == g.user:
        return "you can't do that to your own account"
    if is_super_admin(target["username"]):
        return "that's the super admin (the account in the server's .env), nobody can change it"
    if target["admin"] and not is_super_admin(g.user):
        return "only the super admin can do that to another admin"
    return None


def admin_log(message: str) -> None:
    print(f"[admin] {g.user} {message}", flush=True)


@app.route("/admin/set-admin", methods=["POST"])
@login_required
def set_admin():
    """
    body {"username", "admin": bool}: the super admin only, both to make someone an admin and to take it away (from
    anyone but themselves)
    """
    data = json_body() or {}
    row, error = admin_target(data)
    if error:
        return error
    make = as_bool(data.get("admin"))
    if make is None:
        return fail("admin must be true or false")
    if make and row["disabled"]:
        return fail("that account is disabled, enable it first")
    if not is_super_admin(g.user):
        return fail(f"only the super admin can {'make someone an admin' if make else 'remove an admin'}", 403)
    if not make and is_super_admin(row["username"]):
        return fail("the super admin is always an admin")
    db().execute("UPDATE user SET admin = ? WHERE username = ?", (int(make), row["username"]))
    db().commit()
    admin_log(f"{'made' if make else 'removed'} {row['username']} {'an admin' if make else 'as admin'}")
    return jsonify({"success": True, "username": row["username"], "admin": make}), 200


@app.route("/admin/set-disabled", methods=["POST"])
@login_required
def set_disabled():
    """
    body {"username", "disabled": bool}: a disabled account can't log in, its sessions end and its api key stops
    working (the mod gets 401). its games and tags stay. enabling it gives the same access back
    """
    data = json_body() or {}
    row, error = admin_target(data)
    if error:
        return error
    disabled = as_bool(data.get("disabled"))
    if disabled is None:
        return fail("disabled must be true or false")
    refusal = manage_refusal(row)
    if refusal:
        return fail(refusal, 403)
    db().execute("UPDATE user SET disabled = ? WHERE username = ?", (int(disabled), row["username"]))
    db().commit()
    admin_log(f"{'disabled' if disabled else 'enabled'} {row['username']}")
    return jsonify({"success": True, "username": row["username"], "disabled": disabled}), 200


def transfer_data(con, source: str, target: str, games: bool = True, tags: bool = True) -> tuple[int, int]:
    """
    gives everything source sent to target: their games (submitted_by) and the blacklist tags they added (added_by).
    the minecraft names stay as they were sent, so they show up as more of target's names. doesn't commit
    """
    moved_games = con.execute("UPDATE game SET submitted_by = ? WHERE submitted_by = ?", (target, source)).rowcount if games else 0
    moved_tags = con.execute("UPDATE player SET added_by = ? WHERE added_by = ?", (target, source)).rowcount if tags else 0
    return moved_games, moved_tags


def transfer_target(name) -> tuple[str | None, object]:
    """(the existing account games / tags can be moved to, None) or (None, error response)"""
    row = db().execute("SELECT username FROM user WHERE username = ?", (str(name or "").strip(),)).fetchone()
    if row is None:
        return None, fail("pick an existing account to move them to", 400)
    return row["username"], None


@app.route("/admin/transfer", methods=["POST"])
@login_required
def transfer_account_data():
    """
    body {"from", "to", "games": bool, "tags": bool} (both default true): moves an account's games and the tags it added
    to another account. "from" may also be the name of an account that was deleted with its data kept. same rules as
    disabling: admins move normal accounts' data, the super admin anyone's
    """
    if not is_admin(g.user):
        return fail("You are not an admin", 403)
    data = json_body() or {}
    source = str(data.get("from") or "").strip()
    target, error = transfer_target(data.get("to"))
    if error:
        return error
    if not source:
        return fail("from is required")
    if source == target:
        return fail("pick a different account to move them to")
    row = db().execute("SELECT username, admin, disabled FROM user WHERE username = ?", (source,)).fetchone()
    if row is not None:  # an existing account; a deleted one's leftover games and tags can always be moved
        refusal = manage_refusal(row) if row["username"] != g.user else None
        if refusal:
            return fail(refusal, 403)
    games, tags = as_bool(data.get("games")), as_bool(data.get("tags"))
    games, tags = games is not False, tags is not False
    if not games and not tags:
        return fail("pick games, tags or both")
    con = db()
    try:
        moved = transfer_data(con, source, target, games, tags)
        con.commit()
    except sqlite3.Error as e:
        con.rollback()
        return fail(f"could not move them: {e}", 500)
    admin_log(f"moved {moved[0]} games and {moved[1]} tags from {source} to {target}")
    return jsonify({"success": True, "from": source, "to": target, "games_moved": moved[0], "tags_moved": moved[1]}), 200


@app.route("/admin/delete-user", methods=["POST"])
@login_required
def delete_account():
    """
    body {"username", "delete_data": bool, "move_to": account}: removes the account (login, api key, its own hypixel /
    urchin keys). with move_to its games and the blacklist tags it added go to that account; with delete_data they're
    deleted; with neither they stay under its old name
    """
    data = json_body() or {}
    row, error = admin_target(data)
    if error:
        return error
    refusal = manage_refusal(row)
    if refusal:
        return fail(refusal, 403)
    username = row["username"]
    move_to = None
    if data.get("move_to"):
        move_to, error = transfer_target(data.get("move_to"))
        if error:
            return error
        if move_to == username:
            return fail("pick a different account to move their games and tags to")
    con = db()
    games = tags = 0
    try:
        if move_to:
            games, tags = transfer_data(con, username, move_to)
        elif as_bool(data.get("delete_data")):
            ids = [r[0] for r in con.execute("SELECT id FROM game WHERE submitted_by = ? ORDER BY rowid", (username,))]
            games = delete_games(con, ids)
            tags = con.execute("DELETE FROM player WHERE added_by = ?", (username,)).rowcount
        con.execute("DELETE FROM user WHERE username = ?", (username,))
        con.commit()
    except sqlite3.Error as e:
        con.rollback()
        return fail(f"could not delete the account: {e}", 500)
    if move_to:
        admin_log(f"deleted the account {username}, moving {games} games and {tags} tags to {move_to}")
        return jsonify({"success": True, "username": username, "moved_to": move_to, "games_moved": games, "tags_moved": tags}), 200
    admin_log(f"deleted the account {username}" + (f" with {games} games and {tags} tags" if games or tags else ""))
    return jsonify({"success": True, "username": username, "games_deleted": games, "tags_deleted": tags}), 200


@app.route("/whitelist_user", methods=["POST"])
@api_auth_required
def whitelist_user():
    if not is_admin(g.user):
        return fail("You are not an admin", 403)
    data = json_body() or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    if not username or len(password) < 6:
        return fail("username and a password of at least 6 characters are required")
    db().execute("""
        INSERT INTO user (username, password) VALUES (?, ?)
        ON CONFLICT(username) DO UPDATE SET password = excluded.password
    """, (username, hash_password(password)))
    db().commit()
    return jsonify({"success": True, "message": f"Whitelisted user {username}"}), 200


# ---------------------------------------------------------------- /tags api

def tag_to_dict(row) -> dict:
    p = dict(row)
    p["nick"] = bool(p.get("nick"))
    p["added_on"] = to_ms(p.get("timestamp"))  # the mod reads this as unix ms
    p.pop("stats", None)  # old unused column
    return p


def public_tag(row) -> dict:
    """the shape the mod parses for one tag"""
    return {
        "username": row["username"], "uuid": row["uuid"], "tag": row["tag"], "notes": row["notes"],
        "added_by": row["added_by"], "added_by_name": row["added_by_name"], "added_on": to_ms(row["timestamp"]),
        "nick": bool(row["nick"]), "alt_for": row["alt_for"],
    }


@app.route("/tags/query", methods=["POST"])
@api_auth_required
def query():
    """body {"user": name or uuid, "nick": bool}; one player's tag, or "" when they have none"""
    data = json_body() or {}
    user = data.get("user") or data.get("uuid") or data.get("username")
    if not is_uuid(user) and not is_name(user):
        return fail("user must be a valid username or uuid")
    try:
        row = find_player(db(), user, nick=as_bool(data.get("nick")) or False)
    except sqlite3.Error as e:
        return fail(repr(e), 500)
    return jsonify(public_tag(row) if row else ""), 200


@app.route("/tags/query-batch", methods=["POST"])
@api_auth_required
def query_batch():
    """
    many players at once without any mojang lookups, the client already knows the uuids
    body: {"players": [{"uuid": "...", "name": "..."}, ...]}  (uuid or name, up to 200)
    returns {"results": {"<uuid or lowercase name>": tag or null}}
    """
    data = json_body() or {}
    players = data.get("players")
    if not isinstance(players, list) or len(players) > 200:
        return fail("players must be a list of at most 200 {uuid, name} objects")

    uuids, names = {}, {}
    for p in players:
        if not isinstance(p, dict):
            continue
        uuid, name = clean_uuid(p.get("uuid")), p.get("name") or p.get("username")
        key = uuid or (name.lower() if is_name(name) else None)
        if key is None:
            continue
        if uuid:
            uuids[uuid] = key
        if is_name(name):
            names.setdefault(name.lower(), key)

    results = {key: None for key in list(uuids.values()) + list(names.values())}
    con = db()
    if uuids:
        marks = ",".join("?" * len(uuids))
        for row in con.execute(f"SELECT * FROM player WHERE uuid IN ({marks})", list(uuids)):
            results[uuids[row["uuid"]]] = public_tag(row)
    if names:
        # entries stored by name only: nicks, or real players whose uuid hasn't been backfilled yet
        marks = ",".join("?" * len(names))
        for row in con.execute(f"SELECT * FROM player WHERE uuid IS NULL AND lower(username) IN ({marks})", list(names)):
            key = names[row["username"].lower()]
            if results.get(key) is None:
                results[key] = public_tag(row)
    return jsonify({"success": True, "results": results}), 200


@app.route("/tags/query-all", methods=["POST"])
@api_auth_required
def query_all():
    rows = db().execute("SELECT * FROM player ORDER BY timestamp DESC").fetchall()
    return jsonify([public_tag(r) for r in rows]), 200


@app.route("/tags/add", methods=["POST"])
@api_auth_required
def add_player():
    data = json_body() or {}
    if data.get("username") is None and data.get("uuid") is None:
        return fail("Query must include username or uuid")

    # added_by is always the account that sent the request, so it can't be spoofed; the mod's "added_by"
    # (the sender's minecraft name) is kept next to it as added_by_name, for showing "account (minecraft name)"
    mc_name = data.get("added_by")
    response, status = add_user(data.get("username"), added_by=g.user, tag=data.get("tag"), notes=data.get("notes"),
                                uuid=data.get("uuid"), nick=as_bool(data.get("nick")) or False,
                                alt_for=data.get("alt_for"), added_by_name=mc_name if is_name(mc_name) else None)
    if status == 200:
        return jsonify({"success": True, "message": f"Added user {response}", "username": response}), 200
    return fail(f"Error adding user: {response}", status)


@app.route("/tags/remove", methods=["POST"])
@api_auth_required
def remove_player():
    """body {"username": ...} or {"uuid": ...}; admins can remove any tag, everyone else only their own"""
    data = json_body() or {}
    con = db()
    if clean_uuid(data.get("uuid")):
        row = con.execute("SELECT rowid, * FROM player WHERE uuid = ?", (clean_uuid(data["uuid"]),)).fetchone()
    elif is_name(data.get("username")):
        row = con.execute("SELECT rowid, * FROM player WHERE username = ?", (data["username"],)).fetchone()
    else:
        return fail("Query must include a valid username or uuid")
    if row is None:
        return fail("player is not tagged", 404)
    if row["added_by"] != g.user and not is_admin(g.user):
        return fail("only admins can remove tags added by someone else", 403)
    con.execute("DELETE FROM player WHERE rowid = ?", (row["rowid"],))
    con.commit()
    return jsonify({"success": True, "message": f"Removed {row['username']}"}), 200


def add_user(username, added_by, tag, notes, uuid=None, nick=False, alt_for=None, added_by_name=None) -> tuple[str, int]:
    """overwrites an existing entry, returns (stored username, 200) or (error, 4xx)"""
    tag = (tag or "").strip().lower()
    if tag not in TAG_TYPES:
        return f"tag must be one of {', '.join(TAG_TYPES)}", 400
    if username is not None and not is_name(username):
        return "invalid username", 400
    alt_for = (alt_for or "").strip() or None
    if alt_for is not None and not is_name(alt_for):
        return "invalid alt_for username", 400
    notes = (notes or "").strip()[:1000]

    try:
        if nick:
            # nicks are stored exactly as seen, a nick's name can belong to an unrelated real account
            if username is None:
                return "nicks need a username", 400
            uuid = None
        elif uuid is not None:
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
    except MojangError as e:
        return f"mojang unavailable: {e}", 503

    con = db()
    try:
        # find the existing entry: by uuid first, otherwise an entry that only has this name
        existing = None
        if uuid is not None:
            existing = con.execute("SELECT rowid FROM player WHERE uuid = ?", (uuid,)).fetchone()
        if existing is None:
            existing = con.execute("SELECT rowid FROM player WHERE username = ? AND uuid IS NULL", (username,)).fetchone()

        cur = con.cursor()
        free_username(cur, username, uuid)
        if existing is not None:
            cur.execute("""
                UPDATE player SET username = ?, uuid = COALESCE(?, uuid), added_by = ?, added_by_name = ?, tag = ?,
                       notes = ?, nick = ?, alt_for = ?, timestamp = CURRENT_TIMESTAMP
                WHERE rowid = ?
            """, (username, uuid, added_by, added_by_name, tag, notes, int(nick), alt_for, existing[0]))
        else:
            cur.execute("""
                INSERT INTO player (username, added_by, added_by_name, tag, notes, uuid, nick, alt_for)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (username, added_by, added_by_name, tag, notes, uuid, int(nick), alt_for))
        con.commit()
        return username, 200
    except sqlite3.IntegrityError as e:
        con.rollback()
        return f"conflicts with an existing entry ({e})", 409


def find_player(con, user: str, nick: bool = False):
    """look up a player by uuid or name, names are turned into uuids so renamed players still match"""
    if is_uuid(user):
        return con.execute("SELECT * FROM player WHERE uuid = ?", (normalize_uuid(user),)).fetchone()
    if nick:
        return con.execute("SELECT * FROM player WHERE username = ? AND uuid IS NULL", (user,)).fetchone()

    try:
        resolved = resolve_uuid(user)
    except MojangError:
        # can't reach mojang, best effort by name
        return con.execute("SELECT * FROM player WHERE username = ?", (user,)).fetchone()

    if resolved is None:
        # no account with this name (nick), only entries that were added by name can match
        return con.execute("SELECT * FROM player WHERE username = ? AND uuid IS NULL", (user,)).fetchone()

    uuid, name = resolved
    row = con.execute("SELECT * FROM player WHERE uuid = ?", (uuid,)).fetchone()
    if row is not None:
        if row["username"] != name:
            # player renamed since they were added
            cur = con.cursor()
            free_username(cur, name, uuid)
            cur.execute("UPDATE player SET username = ? WHERE uuid = ?", (name, uuid))
            con.commit()
            row = con.execute("SELECT * FROM player WHERE uuid = ?", (uuid,)).fetchone()
        return row

    row = con.execute("SELECT * FROM player WHERE username = ? AND uuid IS NULL", (user,)).fetchone()
    if row is not None and not row["nick"]:
        # real player stored by name only, attach the uuid now that we know it
        con.execute("UPDATE player SET uuid = ?, username = ? WHERE username = ? AND uuid IS NULL", (uuid, name, row["username"]))
        con.commit()
        row = con.execute("SELECT * FROM player WHERE uuid = ?", (uuid,)).fetchone()
    return row


# ---------------------------------------------------------------- player stats

# lifetime counters, as the mod's BedwarsStats calls them -> our column names
COUNTERS = {
    "experience": "experience", "wins": "wins", "losses": "losses", "finalKills": "finals",
    "finalDeaths": "final_deaths", "kills": "kills", "deaths": "deaths", "bedsBroken": "beds",
    "bedsLost": "beds_lost", "gamesPlayed": "games",
}
STAT_COLUMNS = ("rank", "star", "experience", "wins", "losses", "finals", "final_deaths", "kills", "deaths", "beds",
                "beds_lost", "games", "winstreak", "winstreak_estimated", "fkdr", "wlr", "bblr", "kdr", "first_login")
SNAPSHOT_COLUMNS = ("star", "experience", "wins", "losses", "finals", "final_deaths", "kills", "deaths", "beds",
                    "beds_lost", "games", "fkdr")


def bedwars_level(exp: float) -> float:
    """hypixel bedwars experience -> exact star (same as the mod's BedwarsLevel)"""
    if not exp or exp <= 0:
        return 0.0
    prestiges, rem = divmod(int(exp), 487000)
    level = prestiges * 100.0
    for cost in (500, 1000, 2000, 3500):
        if rem < cost:
            return level + rem / cost
        level += 1
        rem -= cost
    return level + rem / 5000


def ratio(a, b) -> float | None:
    """hypixel convention: dividing by zero gives the numerator"""
    if a is None or b is None:
        return None
    return round(a / b, 2) if b else float(a)


def with_ratios(s: dict) -> dict:
    """fills in fkdr / wlr / bblr / kdr from the counters when they're known"""
    for key, a, b in (("fkdr", "finals", "final_deaths"), ("wlr", "wins", "losses"), ("bblr", "beds", "beds_lost"),
                      ("kdr", "kills", "deaths")):
        if s.get(a) is not None and s.get(b) is not None:
            s[key] = ratio(s[a], s[b])
    return s


def counters_from(d: dict) -> dict:
    """a BedwarsStats object (camelCase from the mod, or our snake_case) -> our column names"""
    out = {}
    for camel, col in COUNTERS.items():
        out[col] = as_int(first(d, camel, col))
    return out


def stats_from(p: dict, flat: bool) -> dict:
    """
    lifetime stats from a game player entry (flat=False) or a /stats/add entry (flat=True)
    the mod's full stats go in "overall"; the short fields (finalsTotal, star, fkdr...) also work.
    in a game entry the plain names (finalKills...) are what happened in that game, so only *Total is read there
    """
    overall = p.get("overall") if isinstance(p.get("overall"), dict) else ({} if not flat else p)
    s = counters_from(overall)
    for col, aliases in (("finals", ("finalsTotal", "finals_total")), ("beds", ("bedsTotal", "beds_total")),
                         ("wins", ("winsTotal", "wins_total"))):
        if s[col] is None:
            s[col] = as_int(first(p, *aliases))
    s["winstreak"] = as_int(first(overall, "winstreak") if overall else None)
    if s["winstreak"] is None:
        s["winstreak"] = as_int(first(p, "winstreak", "ws"))
    # the mod falls back to urchin's winstreak estimate when hypixel hides it: "winstreakSource": "urchin"
    # (or "winstreakEstimated": true) marks it, so it's shown as unsure
    source = str(first(p, "winstreakSource", "winstreak_source") or first(overall, "winstreakSource", "winstreak_source")
                 or "").strip().lower()
    estimated = as_bool(first(p, "winstreakEstimated", "winstreak_estimated")) or         as_bool(first(overall, "winstreakEstimated", "winstreak_estimated")) or source == "urchin"
    s["winstreak_estimated"] = None if s["winstreak"] is None else int(bool(estimated))
    s["fkdr"], s["wlr"] = as_float(first(p, "fkdr")), as_float(first(p, "wlr"))
    s["bblr"], s["kdr"] = as_float(first(p, "bblr")), as_float(first(p, "kdr"))
    with_ratios(s)
    s["star"] = as_int(first(p, "star"))
    if s["star"] is None and s["experience"]:
        s["star"] = int(bedwars_level(s["experience"]))
    s["first_login"] = as_int(first(p, "firstLogin", "first_login"))
    rank = first(p, "rank", "rankPrefix")
    s["rank"] = clamp_str(rank, 64) if rank else None
    return s


def period_from(d, overall: dict) -> dict | None:
    """a daily / weekly / monthly BedwarsStats delta from the mod (urchin) -> stored json"""
    if not isinstance(d, dict):
        return None
    s = with_ratios(counters_from(d))
    if not any(v is not None for v in s.values()):
        return None
    if s.get("experience") is not None and overall.get("experience"):
        s["stars"] = round(bedwars_level(overall["experience"]) - bedwars_level(overall["experience"] - s["experience"]), 2)
    return s


def record_stats(cur, uuid: str, name: str, stats: dict, at: str, source: str,
                 daily: dict | None = None, weekly: dict | None = None, periods_at: str | None = None,
                 monthly: dict | None = None) -> None:
    """latest stats per player (only newer data overwrites, missing fields keep their old value) plus history"""
    if not any(v is not None for v in stats.values()) and daily is None and weekly is None and monthly is None:
        return
    cols = ", ".join(STAT_COLUMNS)
    updates = ", ".join(f"{c} = COALESCE(excluded.{c}, {c})" for c in STAT_COLUMNS if c != "winstreak_estimated")
    # the flag belongs to whichever winstreak is kept
    updates += (", winstreak_estimated = CASE WHEN excluded.winstreak IS NOT NULL "
                "THEN excluded.winstreak_estimated ELSE winstreak_estimated END")
    periods_at = (periods_at or at) if daily is not None or weekly is not None or monthly is not None else None
    cur.execute(f"""
        INSERT INTO player_stats (uuid, username, {cols}, daily, weekly, monthly, periods_at, updated_at, source)
        VALUES (?, ?, {", ".join("?" * len(STAT_COLUMNS))}, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(uuid) DO UPDATE SET username = excluded.username, {updates},
            daily = COALESCE(excluded.daily, daily), weekly = COALESCE(excluded.weekly, weekly),
            monthly = COALESCE(excluded.monthly, monthly),
            periods_at = COALESCE(excluded.periods_at, periods_at),
            updated_at = excluded.updated_at, source = excluded.source
        WHERE excluded.updated_at >= player_stats.updated_at
    """, (uuid, name, *[stats.get(c) for c in STAT_COLUMNS], json.dumps(daily) if daily else None,
          json.dumps(weekly) if weekly else None, json.dumps(monthly) if monthly else None, periods_at, at, source))

    # history: the denicker matches old final / bed counts, and daily / weekly are worked out from it
    if stats.get("finals") is None and stats.get("beds") is None:
        return
    last = cur.execute(f"SELECT {', '.join(SNAPSHOT_COLUMNS)} FROM stat_snapshot WHERE uuid = ? ORDER BY at DESC LIMIT 1",
                       (uuid,)).fetchone()
    if last is not None and all(last[c] == stats.get(c) for c in ("finals", "beds", "wins", "losses", "games")
                                if stats.get(c) is not None):
        return
    cur.execute(f"""
        INSERT INTO stat_snapshot (uuid, username, at, {', '.join(SNAPSHOT_COLUMNS)})
        VALUES (?, ?, ?, {', '.join('?' * len(SNAPSHOT_COLUMNS))})
    """, (uuid, name, at, *[stats.get(c) for c in SNAPSHOT_COLUMNS]))


def record_skin(cur, skin_hash, uuid: str | None, name: str, nick: bool, at: str, owner=None) -> None:
    if not isinstance(skin_hash, str) or not SKIN_HASH_RE.match(skin_hash):
        return
    cur.execute("""
        INSERT INTO skin_seen (hash, uuid, username, nick, owner_uuid, first_seen, last_seen, times)
        VALUES (?, ?, ?, ?, ?, ?, ?, 1)
        ON CONFLICT(hash, username) DO UPDATE SET last_seen = MAX(last_seen, excluded.last_seen),
            first_seen = MIN(first_seen, excluded.first_seen), times = times + 1,
            uuid = COALESCE(excluded.uuid, uuid), owner_uuid = COALESCE(excluded.owner_uuid, owner_uuid)
    """, (skin_hash.lower(), uuid, name, int(nick), clean_uuid(owner), at, at))


COSMETIC_SLOT_RE = re.compile(r"^active[A-Za-z_]{1,40}$")
COSMETIC_VALUE_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")


def clean_cosmetics(d) -> dict | None:
    """{"activeKillEffect": "killeffect_cow_rocket", ...} from the mod, with anything malformed left out"""
    if not isinstance(d, dict) or len(d) > 30:
        return None
    return {k: v for k, v in d.items() if isinstance(k, str) and isinstance(v, str)
            and COSMETIC_SLOT_RE.match(k) and COSMETIC_VALUE_RE.match(v)}


def record_cosmetics(cur, uuid: str, cosmetics: dict, at: str) -> None:
    """a player's selected cosmetics, replacing older ones (only newer data overwrites)"""
    row = cur.execute("SELECT updated_at FROM cosmetics_known WHERE uuid = ?", (uuid,)).fetchone()
    if row is not None and row[0] > at:
        return
    cur.execute("INSERT INTO cosmetics_known (uuid, updated_at) VALUES (?, ?) "
                "ON CONFLICT(uuid) DO UPDATE SET updated_at = excluded.updated_at", (uuid, at))
    cur.execute("DELETE FROM player_cosmetic WHERE uuid = ?", (uuid,))
    cur.executemany("INSERT INTO player_cosmetic (uuid, slot, value) VALUES (?, ?, ?)",
                    [(uuid, k, v) for k, v in cosmetics.items()])


def store_player_stats(cur, p: dict, at: str, source: str, flat: bool) -> bool:
    """stats + skin for one player entry, from /stats/add or a game; returns whether stats were stored"""
    uuid, name = clean_uuid(p.get("uuid")), p.get("name") or p.get("username")
    if not is_name(name):
        return False
    nick = as_bool(p.get("nick")) or False
    record_skin(cur, first(p, "skinHash", "skin_hash"), uuid, name, nick, at, first(p, "skinOwner", "skin_owner"))
    if nick and flat:  # in a game, the game stores it
        denick = denick_from(p)
        if denick:
            record_denick(cur, name, denick, at, f"stats:{g.user}")
    if not uuid or nick:
        return False
    cosmetics = clean_cosmetics(p.get("cosmetics"))
    if cosmetics is not None:
        try:
            cosmetics_at = parse_time(first(p, "cosmeticsAt", "cosmetics_at")) or at
        except (ValueError, TypeError, OverflowError, OSError):
            cosmetics_at = at
        record_cosmetics(cur, uuid, cosmetics, cosmetics_at)
    stats = stats_from(p, flat)
    try:
        periods_at = parse_time(first(p, "periodsAt", "periods_at"))  # when urchin's daily / weekly were fetched
    except (ValueError, TypeError, OverflowError, OSError):
        periods_at = None
    record_stats(cur, uuid, name, stats, at, source, period_from(p.get("daily"), stats),
                 period_from(p.get("weekly"), stats), periods_at, period_from(p.get("monthly"), stats))
    return True


@app.route("/stats/add", methods=["POST"])
@api_auth_required
def add_stats():
    """
    stats the mod fetched for anyone, not only people in a finished game (more data for the denicker and profiles)
    body: {"players": [{
        "uuid", "name", "nick", "rank", "firstLogin", "skinHash", "skinOwner", "at" (when fetched),
        "overall": {"experience", "wins", "losses", "finalKills", "finalDeaths", "kills", "deaths",
                    "bedsBroken", "bedsLost", "gamesPlayed", "winstreak"},
        "daily": {same fields, the change today}, "weekly": {same, the change this week},
        "monthly": {same, the change this month},
        "periodsAt" (when daily / weekly / monthly were fetched, if not the same as "at"),
        "cosmetics": {"activeKillEffect": "killeffect_cow_rocket", ...} (selected bedwars cosmetics; a missing
                     slot is the default), "cosmeticsAt" (when they were read, if not "at")
    }]}   (up to 500; everything but uuid / name is optional)
    """
    data = json_body() or {}
    players = data.get("players")
    if not isinstance(players, list) or len(players) > 500:
        return fail("players must be a list of at most 500 objects")
    con = db()
    cur = con.cursor()
    stored = 0
    for p in players:
        if not isinstance(p, dict):
            continue
        try:
            at = parse_time(p.get("at")) or now_sql()
        except (ValueError, TypeError, OverflowError, OSError):
            at = now_sql()
        stored += store_player_stats(cur, p, at, f"stats:{g.user}", flat=True)
    con.commit()
    return jsonify({"success": True, "stored": stored}), 200


@app.route("/stats/fresh", methods=["POST"])
@api_auth_required
def fresh_stats():
    """
    which of these players already have stats from the last max_age_hours (sent by anyone, or a website refresh),
    so the mod doesn't spend a hypixel request on them. body {"uuids": [...] (max 500, dashed or not),
    "max_age_hours": 72} -> {"fresh": [the uuids as sent], "cosmetics": [those whose cosmetics are known, any age]}.
    updated_at is when the stats were fetched (the entry's "at"), so a batch uploaded late doesn't make old data
    look fresh. cosmetics change rarely, so old ones still count
    """
    data = json_body() or {}
    sent = data.get("uuids")
    if not isinstance(sent, list) or len(sent) > 500:
        return fail("uuids must be a list of at most 500 uuids")
    wanted = {}
    for u in sent:
        clean = clean_uuid(u) if isinstance(u, str) else None
        if clean:
            wanted.setdefault(clean, []).append(u)
    hours = min(max(as_int(data.get("max_age_hours")) or 72, 1), 24 * 30)
    if not wanted:
        return jsonify({"success": True, "fresh": [], "cosmetics": []}), 200
    since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    marks = ",".join("?" * len(wanted))
    rows = db().execute(f"SELECT uuid FROM player_stats WHERE uuid IN ({marks}) AND updated_at >= ?", (*wanted, since))
    fresh = [orig for r in rows for orig in wanted[r["uuid"]]]
    known = db().execute(f"SELECT uuid FROM cosmetics_known WHERE uuid IN ({marks})", tuple(wanted))
    cosmetics = [orig for r in known for orig in wanted[r["uuid"]]]
    return jsonify({"success": True, "fresh": fresh, "cosmetics": cosmetics}), 200


def player_periods(stats) -> dict:
    """
    daily / weekly stats as they were when last submitted (by the mod, or a website refresh): never worked out
    from history. "as_of" says when, so the page can show how old they are
    """
    out = {"daily": None, "weekly": None}
    if stats is None:
        return out
    for period in out:
        if stats[period]:
            out[period] = dict(json.loads(stats[period]), as_of=stats["periods_at"])
    return out


# ---------------------------------------------------------------- refreshing from hypixel / urchin

class FetchError(Exception):
    pass


HYPIXEL_BEDWARS = {  # hypixel's Bedwars field -> the mod's BedwarsStats name
    "Experience": "experience", "wins_bedwars": "wins", "losses_bedwars": "losses",
    "final_kills_bedwars": "finalKills", "final_deaths_bedwars": "finalDeaths", "kills_bedwars": "kills",
    "deaths_bedwars": "deaths", "beds_broken_bedwars": "bedsBroken", "beds_lost_bedwars": "bedsLost",
    "games_played_bedwars": "gamesPlayed",
}
RANK_COLORS = {"BLACK": "0", "DARK_BLUE": "1", "DARK_GREEN": "2", "DARK_AQUA": "3", "DARK_RED": "4",
               "DARK_PURPLE": "5", "GOLD": "6", "GRAY": "7", "DARK_GRAY": "8", "BLUE": "9", "GREEN": "a",
               "AQUA": "b", "RED": "c", "LIGHT_PURPLE": "d", "YELLOW": "e", "WHITE": "f"}


def hypixel_rank(p: dict) -> str:
    """the rank prefix, like the mod's HypixelApi.rankPrefix"""
    if p.get("prefix"):
        return p["prefix"]
    staff = {"OWNER": "§c[OWNER]", "ADMIN": "§c[ADMIN]", "GAME_MASTER": "§2[GM]", "MODERATOR": "§2[MOD]",
             "HELPER": "§9[HELPER]", "YOUTUBER": "§c[§fYOUTUBE§c]"}
    if p.get("rank") in staff:
        return staff[p["rank"]]
    color = lambda name, fallback: "§" + RANK_COLORS[name] if name in RANK_COLORS else fallback
    plus = color(p.get("rankPlusColor"), "§c")
    if p.get("monthlyPackageRank") == "SUPERSTAR":
        base = color(p.get("monthlyRankColor"), "§6")
        return f"{base}[MVP{plus}++{base}]"
    return {"MVP_PLUS": f"§b[MVP{plus}+§b]", "MVP": "§b[MVP]", "VIP_PLUS": "§a[VIP§6+§a]",
            "VIP": "§a[VIP]"}.get(p.get("newPackageRank") or p.get("packageRank"), "")


def fetch_hypixel(uuid: str, key: str) -> dict | None:
    """a /stats/add style player entry from the hypixel api, None when hypixel has never seen the uuid"""
    try:
        r = requests.get("https://api.hypixel.net/v2/player", params={"uuid": uuid.replace("-", "")},
                         headers={"API-Key": key}, timeout=8)
    except requests.RequestException as e:
        raise FetchError(f"Hypixel unreachable ({type(e).__name__})")
    if r.status_code == 403:
        raise FetchError("Hypixel rejected your API key (invalid or expired), update it in Settings")
    if r.status_code == 429:
        raise FetchError("Hypixel rate limit hit, try again in a minute")
    if r.status_code != 200:
        raise FetchError(f"Hypixel error {r.status_code}")
    player = (r.json() or {}).get("player")
    if not player:
        return None
    bw = (player.get("stats") or {}).get("Bedwars") or {}
    overall = {ours: bw.get(theirs, 0) for theirs, ours in HYPIXEL_BEDWARS.items()}
    overall["winstreak"] = bw.get("winstreak")
    return {"name": player.get("displayname"), "rank": hypixel_rank(player) or None,
            "firstLogin": player.get("firstLogin"), "overall": overall}


def urchin_delta(delta) -> dict:
    """urchin's session delta (a diff of the hypixel player object) -> BedwarsStats changes, like the mod"""
    def unwrap(e):
        if isinstance(e, dict) and e and set(e) <= {"old", "new"}:
            return e.get("new") if isinstance(e.get("new"), dict) else None
        return e
    bw = None
    for path in (("stats", "Bedwars"), ("player", "stats", "Bedwars"), ("hypixel", "stats", "Bedwars")):
        cur = delta
        for key in path:
            cur = unwrap(cur)
            cur = cur.get(key) if isinstance(cur, dict) else None
        cur = unwrap(cur)
        if isinstance(cur, dict):
            bw = cur
            break
    out = {}
    for theirs, ours in HYPIXEL_BEDWARS.items():
        v = (bw or {}).get(theirs)
        if isinstance(v, dict):  # appeared / changed wholesale: {"old", "new"}
            v = (v.get("new") or 0) - (v.get("old") or 0)
        out[ours] = v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0
    return out


def fetch_urchin(uuid: str, period: str, key: str) -> dict | None:
    """daily / weekly change from urchin, None when urchin has no data for the player"""
    try:
        r = requests.get(f"https://api.urchin.gg/v3/player/sessions/{period}", params={"player": uuid.replace("-", "")},
                         headers={"X-API-Key": key}, timeout=8)
    except requests.RequestException as e:
        raise FetchError(f"Urchin unreachable ({type(e).__name__})")
    if r.status_code == 404:
        return None
    if r.status_code in (401, 403):
        raise FetchError("Urchin rejected your API key, update it in Settings")
    if r.status_code == 429:
        raise FetchError("Urchin rate limit hit, try again in a few minutes")
    if r.status_code != 200:
        raise FetchError(f"Urchin error {r.status_code}")
    return urchin_delta((r.json() or {}).get("delta") or {})


def fetch_urchin_tags(uuid: str, key: str) -> list[dict]:
    """the player's current (not expired) urchin tags, like the mod's UrchinApi.lookup: [] when untagged"""
    plain = uuid.replace("-", "").lower()
    try:
        r = requests.post("https://api.urchin.gg/v3/players", json={"uuids": [plain]},
                          headers={"X-API-Key": key}, timeout=8)
    except requests.RequestException as e:
        raise FetchError(f"Urchin unreachable ({type(e).__name__})")
    if r.status_code in (401, 403):
        raise FetchError("Urchin rejected your API key, update it in Settings")
    if r.status_code == 429:
        raise FetchError("Urchin rate limit hit, try again in a few minutes")
    if r.status_code != 200:
        raise FetchError(f"Urchin error {r.status_code}")
    players = (r.json() or {}).get("players") or {}
    found = next((v for k, v in players.items() if str(k).replace("-", "").lower() == plain), None) or []

    def ms(v):
        """urchin times as unix ms (numbers in seconds or ms, or iso strings), None when missing"""
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return int(v if v > 1e11 else v * 1000)
        if isinstance(v, str) and v:
            try:
                return int(datetime.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp() * 1000)
            except ValueError:
                return None
        return None

    now = time.time() * 1000
    tags = []
    for t in found if isinstance(found, list) else []:
        if not isinstance(t, dict):
            continue
        expires = ms(t.get("expires_at"))
        if expires and expires <= now:
            continue
        tags.append({"type": str(t.get("tag_type") or t.get("type") or "tagged")[:40],
                     "reason": str(t.get("reason") or "")[:500] or None,
                     "added_on": ms(t.get("added_on")), "expires_at": expires,
                     "added_by": str(t.get("added_by_username") or "")[:40] or None})
    return tags


def stored_urchin_tags(con, uuid: str | None) -> dict | None:
    """the urchin tags last fetched for the player: {"tags", "fetched_at"}, None if never fetched"""
    row = con.execute("SELECT tags, fetched_at FROM urchin_tag WHERE uuid = ?", (uuid,)).fetchone() if uuid else None
    return {"tags": json.loads(row[0]), "fetched_at": row[1]} if row else None


_last_refresh: dict[str, float] = {}
REFRESH_COOLDOWN = 60  # seconds per player, keeps a busy page from burning the api keys
USER_REFRESH_LIMIT, USER_REFRESH_WINDOW = 20, 600  # refreshes per website user per 10 minutes


@app.route("/stats/refresh", methods=["POST"])
@api_auth_required
def refresh_stats():
    """
    body {"user": name or uuid}: fetch the player's stats now with the caller's own keys from Settings (overall from
    hypixel, daily / weekly from urchin, whichever they added) and store them; answers like /stats/query plus "refreshed"
    """
    keys = user_stat_keys(g.user)
    if not keys["hypixel"] and not keys["urchin"]:
        return fail("add your Hypixel or Urchin API key in Settings to refresh stats", 400)
    data = json_body() or {}
    user = data.get("user") or data.get("uuid") or data.get("username")
    if not is_uuid(user) and not is_name(user):
        return fail("not a valid username or uuid")
    uuid, _ = find_player_uuid(user)
    if uuid is None:
        return fail("no account with that name (nicks can't be refreshed)", 404)
    if time.monotonic() - _last_refresh.get(uuid, -1e9) < REFRESH_COOLDOWN:
        return fail("refreshed less than a minute ago, try again shortly", 429)
    # each refresh spends up to 3 requests of the user's hypixel / urchin keys: capped so a page can't burn them
    wait = rate_limited("refresh:" + g.user, USER_REFRESH_LIMIT, USER_REFRESH_WINDOW)
    if wait:
        return too_many(f"you can refresh {USER_REFRESH_LIMIT} players every {USER_REFRESH_WINDOW // 60} minutes, "
                        f"try again in {wait}s", wait)
    _last_refresh[uuid] = time.monotonic()

    con = db()
    row = con.execute("SELECT username, experience, updated_at FROM player_stats WHERE uuid = ?", (uuid,)).fetchone()
    entry = {"uuid": uuid, "name": row[0] if row else (user if is_name(user) else None)}
    if row and row[1]:
        entry["overall"] = {"experience": row[1]}  # for stars gained when only urchin is connected
    refreshed, errors = {}, {}
    if keys["hypixel"]:
        try:
            found = fetch_hypixel(uuid, keys["hypixel"])
            if found is None:
                errors["hypixel"] = "Hypixel has no player with this uuid"
            else:
                entry.update({k: v for k, v in found.items() if v is not None})
                refreshed["overall"] = True
        except FetchError as e:
            errors["hypixel"] = str(e)
    if keys["urchin"]:
        try:
            tags = fetch_urchin_tags(uuid, keys["urchin"])
            con.execute("""
                INSERT INTO urchin_tag (uuid, tags, fetched_at, fetched_by) VALUES (?, ?, ?, ?)
                ON CONFLICT(uuid) DO UPDATE SET tags = excluded.tags, fetched_at = excluded.fetched_at,
                                                fetched_by = excluded.fetched_by
            """, (uuid, json.dumps(tags), now_sql(), g.user))
            con.commit()
            refreshed["tags"] = True
        except FetchError as e:
            errors["tags"] = str(e)
        for period in ("daily", "weekly"):
            try:
                found = fetch_urchin(uuid, period, keys["urchin"])
                if found is None:
                    errors[period] = "Urchin has no data for this player"
                else:
                    entry[period] = found
                    refreshed[period] = True
            except FetchError as e:
                errors[period] = str(e)
                break  # same key / connection for both
    if refreshed.keys() - {"tags"} and entry.get("name"):  # tags alone don't make the stats fresh
        store_player_stats(con.cursor(), entry, now_sql(), f"refresh:{g.user}", flat=False)
        if "overall" not in refreshed:
            # only urchin answered: the overall stats are as old as before (updated_at is what /stats/fresh and
            # "overall as of" go by), never fetched at all for a player we had no row for
            con.execute("UPDATE player_stats SET updated_at = ? WHERE uuid = ?",
                        (row[2] if row else "1970-01-01 00:00:00", uuid))
        con.commit()
    if not refreshed:
        return fail("; ".join(dict.fromkeys(errors.values())) or "nothing refreshed", 502)
    out = player_info(user, uuid)
    out.update(refreshed=refreshed, errors=errors)
    return jsonify(out), 200


def find_player_uuid(user: str) -> tuple[str | None, bool]:
    """name or uuid -> (uuid, whether it came from mojang), from our own data first"""
    if is_uuid(user):
        return normalize_uuid(user), False
    con = db()
    row = con.execute("SELECT uuid FROM player_stats WHERE username = ? ORDER BY updated_at DESC LIMIT 1", (user,)).fetchone() \
        or con.execute("SELECT uuid FROM game_player WHERE username = ? AND uuid IS NOT NULL AND nick = 0 "
                       "ORDER BY rowid DESC LIMIT 1", (user,)).fetchone()
    if row:
        return row[0], False
    try:
        resolved = resolve_uuid(user)
    except MojangError:
        resolved = None
    return (resolved[0] if resolved else None), True


@app.route("/stats/query", methods=["POST"])
@api_auth_required
def query_stats():
    """
    body {"user": name or uuid}: latest stats, daily / weekly, tag, stat history, skins, the games they were seen in
    and their record against / with each website user
    """
    data = json_body() or {}
    user = data.get("user") or data.get("uuid") or data.get("username")
    if not is_uuid(user) and not is_name(user):
        return fail("not a valid username or uuid")
    return jsonify(player_info(user, find_player_uuid(user)[0])), 200


def relation(r: dict) -> str:
    """the player's side relative to the game's submitter, like the mod's GameSummary.relation"""
    mine, theirs = r.get("my_team"), r.get("team")
    if mine and theirs and theirs != "Unknown":
        return "teammate" if theirs.lower() == mine.lower() else "opponent"
    if (r.get("mode") or "").upper() == "BEDWARS_EIGHT_ONE":
        return "opponent"  # solo: no teammates
    return "unknown"


def player_versus(con, who: str, key: str) -> list[dict]:
    """
    each website user's history with this player, from the user's side (the mod's "History with you"):
    record as teammates and against them, their numbers in those games, and finals / kills / beds between the two
    from the game's events. "usual_win_rate" is the user's win rate in all their games, for the verdicts
    """
    rows = con.execute(f"""
        SELECT g.id, g.submitted_by, g.submitter_name, g.result, g.my_team, g.mode, g.data, s.username AS me, s.bed_lost_by AS my_bed_by,
               gp.username AS them, gp.team, gp.won, gp.final_kills, gp.final_deaths, gp.beds_broken, gp.kills, gp.deaths
        FROM game_player gp
        JOIN game g ON g.id = gp.game
        JOIN game_player s ON s.game = g.id AND s.self = 1
        WHERE {who} AND gp.self = 0 AND {own_copy()} AND g.private = 0
        ORDER BY g.timestamp DESC
    """, (key,)).fetchall()
    keys = ("games", "teammate", "opponent", "unknown", "team_wins", "team_losses", "mate_finals", "mate_final_deaths",
            "mate_beds", "mate_kills", "mate_deaths", "you_won", "you_lost", "they_won", "neither", "winner_unknown",
            "opp_finals", "opp_final_deaths", "opp_beds", "your_finals_on_them", "their_finals_on_you",
            "your_kills_on_them", "their_kills_on_you", "you_broke_their_bed", "they_broke_your_bed")
    out: dict[str, dict] = {}
    eq = lambda a, b: a is not None and b is not None and a.lower() == b.lower()
    for r in rows:
        v = out.setdefault(r["submitted_by"], {"user": r["submitted_by"], **dict.fromkeys(keys, 0)})
        v["name"] = v.get("name") or r["submitter_name"]  # their minecraft name, from their latest game
        v["games"] += 1
        rel, won = relation(dict(r)), r["result"] == "WIN"
        if rel == "teammate":
            v["teammate"] += 1
            v["team_wins" if won else "team_losses"] += 1
            for col, k in (("final_kills", "mate_finals"), ("final_deaths", "mate_final_deaths"),
                           ("beds_broken", "mate_beds"), ("kills", "mate_kills"), ("deaths", "mate_deaths")):
                v[k] += r[col] or 0
        elif rel == "opponent":
            v["opponent"] += 1
            if won:
                v["you_won"] += 1
            else:
                v["you_lost"] += 1
                v["they_won" if r["won"] == 1 else "neither" if r["won"] == 0 else "winner_unknown"] += 1
            for col, k in (("final_kills", "opp_finals"), ("final_deaths", "opp_final_deaths"), ("beds_broken", "opp_beds")):
                v[k] += r[col] or 0
        else:
            v["unknown"] += 1
        for ev in json.loads(r["data"] or "{}").get("events", []):
            t = ev.get("type")
            if t in ("FINAL_KILL", "KILL"):
                pre = "finals" if t == "FINAL_KILL" else "kills"
                if eq(ev.get("player"), r["them"]) and eq(ev.get("by"), r["me"]):
                    v[f"your_{pre}_on_them"] += 1
                if eq(ev.get("player"), r["me"]) and eq(ev.get("by"), r["them"]):
                    v[f"their_{pre}_on_you"] += 1
            elif t == "BED_BROKEN":
                if eq(ev.get("by"), r["me"]) and r["team"] and eq(ev.get("team"), r["team"]):
                    v["you_broke_their_bed"] += 1
                if r["my_bed_by"] is None and eq(ev.get("by"), r["them"]) and eq(ev.get("team"), r["my_team"]):
                    v["they_broke_your_bed"] += 1
        if r["my_bed_by"] is not None and eq(r["my_bed_by"], r["them"]):
            v["they_broke_your_bed"] += 1

    usual = {u: (w * 100.0 / n if n else None) for u, w, n in con.execute(
        f"SELECT submitted_by, SUM(result = 'WIN'), COUNT(*) FROM game g WHERE {own_copy()} AND player_count > 1 AND private = 0 "
        "GROUP BY submitted_by")}
    result = []
    for v in sorted(out.values(), key=lambda x: -x["games"]):
        v["usual_win_rate"] = round(usual[v["user"]], 1) if usual.get(v["user"]) is not None else None
        # the names the blacklist page already reads
        v.update(wins_with=v["team_wins"], losses_with=v["team_losses"], wins_against=v["you_won"],
                 losses_against=v["you_lost"], their_finals_against=v["opp_finals"])
        result.append(v)
    return result


def player_info(user: str, uuid: str | None) -> dict:
    """everything /stats/query answers for a player"""
    con = db()
    tag = None
    if uuid:
        tag = con.execute("SELECT * FROM player WHERE uuid = ?", (uuid,)).fetchone()
    if tag is None and is_name(user):
        tag = con.execute("SELECT * FROM player WHERE username = ? AND uuid IS NULL", (user,)).fetchone()

    stats = con.execute("SELECT * FROM player_stats WHERE uuid = ?", (uuid,)).fetchone() if uuid else None
    history = [dict(r) for r in con.execute(
        "SELECT at, star, finals, beds, wins, fkdr FROM stat_snapshot WHERE uuid = ? ORDER BY at DESC LIMIT 100", (uuid,)
    )] if uuid else []

    who, key = ("gp.uuid = ?", uuid) if uuid else ("gp.username = ?", user)
    games_rows = [dict(r) for r in con.execute(f"""
        SELECT g.id, g.timestamp, g.started_at, g.ended_at, g.mode, g.mode_name, g.map, g.submitted_by, g.submitter_name, g.duration, g.result, g.my_team,
               g.player_count, gp.username, gp.team, gp.nick, gp.star, gp.fkdr, gp.final_kills, gp.final_deaths,
               gp.kills, gp.deaths, gp.beds_broken, gp.bed_lost, gp.won, gp.self, gp.tags, gp.times_met_before
        FROM game_player gp JOIN game g ON g.id = gp.game
        WHERE {who} AND g.duplicate_of IS NULL AND g.private = 0
        ORDER BY g.timestamp DESC LIMIT 100
    """, (key,))]
    senders = game_submitters(con, [r["id"] for r in games_rows])
    for r in games_rows:
        r["submitters"] = senders.get(r["id"], [])
        r["relation"] = "self" if r["self"] else relation(r)
        r["tags"] = json.loads(r["tags"]) if r["tags"] else []
    totals = con.execute(f"""
        SELECT COUNT(*) AS games, SUM(gp.won = 1) AS wins, SUM(gp.won = 0) AS losses,
               SUM(gp.final_kills) AS final_kills, SUM(gp.final_deaths) AS final_deaths,
               SUM(gp.kills) AS kills, SUM(gp.deaths) AS deaths, SUM(gp.beds_broken) AS beds_broken,
               MIN(g.timestamp) AS first_seen, MAX(g.timestamp) AS last_seen
        FROM game_player gp JOIN game g ON g.id = gp.game
        WHERE {who} AND g.duplicate_of IS NULL AND g.private = 0
    """, (key,)).fetchone()
    versus = player_versus(con, who, key)
    skins = [dict(r) for r in con.execute(
        "SELECT hash, first_seen, last_seen, times FROM skin_seen WHERE " + ("uuid = ?" if uuid else "username = ?")
        + " ORDER BY last_seen DESC LIMIT 20", (key,)
    )]

    stats_out = None
    if stats is not None and not str(stats["updated_at"]).startswith("1970"):  # 1970: only urchin's periods so far
        stats_out = {k: stats[k] for k in stats.keys() if k not in ("daily", "weekly", "monthly", "periods_at")}
    name = (stats["username"] if stats else None) or (tag["username"] if tag else None) \
        or (games_rows[0]["username"] if games_rows else None) or user
    me = {"uuid": uuid, "username": name, "nick": bool(tag["nick"]) if tag else False}
    attach_mains([me])
    return {
        "success": True, "uuid": uuid, "username": name, "main": me["main"],
        "tag": public_tag(tag) if tag else None,
        "urchin_tags": stored_urchin_tags(con, uuid),
        "stats": stats_out,
        **player_periods(stats),
        "can_refresh": can_refresh(getattr(g, "user", None)),
        "history": history,
        "games": games_rows,
        "game_totals": dict(totals),
        "versus": versus,
        "skins": skins,
    }


# ---------------------------------------------------------------- denicking

@app.route("/stats/denick/counts", methods=["POST"])
@api_auth_required
def denick_counts():
    """
    players whose lifetime final kills / beds broken were ever recorded near the counts seen in chat
    ("X was Nick's final #44,230", "bed #282 destroyed by Nick")
    body {"finals": 44230, "beds": 282, "tolerance": 25, "beds_tolerance": 15, "limit": 10}  (finals and/or beds)
    """
    args = json_body() or {}
    finals, beds = as_int(args.get("finals")), as_int(args.get("beds"))
    if finals is None and beds is None:
        return fail("give finals and/or beds")
    tol_f = min(max(as_int(args.get("tolerance")) or FINALS_TOLERANCE, 0), 2000)
    tol_b = min(max(as_int(args.get("beds_tolerance")) or as_int(args.get("tolerance")) or BEDS_TOLERANCE, 0), 2000)
    limit = min(max(as_int(args.get("limit")) or 10, 1), 100)

    # finals uses the finals index, beds alone uses the beds index
    if finals is not None:
        where, params = "s.finals BETWEEN ? AND ?", [finals - tol_f, finals + tol_f]
        if beds is not None:
            where += " AND (s.beds IS NULL OR s.beds BETWEEN ? AND ?)"
            params += [beds - tol_b, beds + tol_b]
    else:
        where, params = "s.beds BETWEEN ? AND ?", [beds - tol_b, beds + tol_b]

    best = {}
    for r in db().execute(f"SELECT s.uuid, s.username, s.at, s.finals, s.beds FROM stat_snapshot s WHERE {where}", params):
        dist = (abs(r["finals"] - finals) if finals is not None and r["finals"] is not None else 0) \
            + (abs(r["beds"] - beds) if beds is not None and r["beds"] is not None else 0)
        if r["uuid"] not in best or dist < best[r["uuid"]]["distance"]:
            best[r["uuid"]] = {"uuid": r["uuid"], "username": r["username"], "matched_at": r["at"],
                               "matched_finals": r["finals"], "matched_beds": r["beds"], "distance": dist}

    found = sorted(best.values(), key=lambda c: (c["distance"], -(to_ms(c["matched_at"]) or 0)))[:limit]
    attach_player_info(found)
    attach_mains(found)
    return jsonify({"success": True, "finals": finals, "beds": beds, "tolerance": tol_f, "beds_tolerance": tol_b,
                    "candidates": found}), 200


@app.route("/stats/denick/skin", methods=["POST"])
@api_auth_required
def denick_skin():
    """
    body {"hash": "..."}: everyone seen wearing a skin, real accounts first
    the hash is the end of the textures.minecraft.net url, the whole url is accepted too
    """
    skin_hash = str((json_body() or {}).get("hash") or "").strip().rstrip("/").split("/")[-1]
    if not SKIN_HASH_RE.match(skin_hash):
        return fail("not a valid skin hash")
    rows = [dict(r) for r in db().execute("""
        SELECT uuid, username, nick, owner_uuid, first_seen, last_seen, times FROM skin_seen
        WHERE hash = ? ORDER BY nick ASC, times DESC, last_seen DESC LIMIT 100
    """, (skin_hash.lower(),))]
    for r in rows:
        r["nick"] = bool(r["nick"])
    attach_player_info([r for r in rows if not r["nick"]])
    attach_mains(rows)
    owners = sorted({r["owner_uuid"] for r in rows if r["owner_uuid"]})
    return jsonify({"success": True, "hash": skin_hash.lower(), "owners": owners, "seen": rows}), 200


SIGNATURE_KEY_RE = re.compile(r"^[ -~]{1,160}$")  # printable ascii
# a key names a cosmetic once this many sightings agree, this share of them on one value, and that value is this
# many times more common among them than among all players (so a common sound everyone makes doesn't count)
SIGNATURE_MIN_SEEN = 3
SIGNATURE_MIN_SHARE = 0.6
SIGNATURE_MIN_LIFT = 3.0


@app.route("/cosmetics/learn", methods=["POST"])
@api_auth_required
def cosmetics_learn():
    """
    body {"seen": [{"slot": "activeKillMessages", "key": "{v} was ... by {k}.", "value": "killmessages_glorious"
    (or "default"), "times": 1}, ...]} (up to 500): what real players with known cosmetics showed in a game
    """
    data = json_body() or {}
    seen = data.get("seen")
    if not isinstance(seen, list) or len(seen) > 500:
        return fail("seen must be a list of at most 500 objects")
    con = db()
    now = now_sql()
    stored = 0
    for e in seen:
        if not isinstance(e, dict):
            continue
        slot, key, value = e.get("slot"), e.get("key"), e.get("value")
        times = min(max(as_int(e.get("times")) or 1, 1), 50)
        if not (isinstance(slot, str) and COSMETIC_SLOT_RE.match(slot) and isinstance(key, str)
                and SIGNATURE_KEY_RE.match(key) and isinstance(value, str) and COSMETIC_VALUE_RE.match(value)):
            continue
        con.execute("""
            INSERT INTO cosmetic_signature (slot, key, value, times, updated_at) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(slot, key, value) DO UPDATE SET times = times + excluded.times, updated_at = excluded.updated_at
        """, (slot, key, value, times, now))
        stored += 1
    con.commit()
    return jsonify({"success": True, "stored": stored}), 200


def base_rates(con, slot: str) -> dict:
    """how common each value of a slot is among players whose cosmetics are known; "default" = none selected"""
    total = con.execute("SELECT COUNT(*) FROM cosmetics_known").fetchone()[0]
    if not total:
        return {}
    rates = {r[0]: r[1] / total for r in con.execute(
        "SELECT value, COUNT(*) FROM player_cosmetic WHERE slot = ? GROUP BY value", (slot,))}
    rates["default"] = max(0.0, 1.0 - sum(rates.values()))
    return rates


def infer_cosmetic(con, slot: str, keys: list) -> dict | None:
    """the cosmetic a nick's keys in one slot point to, from everyone's sightings: {value, share, seen} or None"""
    tally = {}
    for k in keys:
        for value, times in con.execute("SELECT value, times FROM cosmetic_signature WHERE slot = ? AND key = ?", (slot, k)):
            tally[value] = tally.get(value, 0) + times
    seen = sum(tally.values())
    if seen < SIGNATURE_MIN_SEEN:
        return None
    value, n = max(tally.items(), key=lambda kv: kv[1])
    share = n / seen
    base = base_rates(con, slot).get(value, 0.0)
    lift = share / base if base > 0 else float("inf")
    if value == "default" or share < SIGNATURE_MIN_SHARE or lift < SIGNATURE_MIN_LIFT:
        return None
    return {"value": value, "share": round(share, 3), "seen": seen}


@app.route("/cosmetics/signatures", methods=["GET", "POST"])
@api_auth_required
def cosmetics_signatures():
    """everything learned so far, as {slot: {key: value}} for keys that name a cosmetic (to ship inside the mod)"""
    con = db()
    keys = {}
    for slot, key in con.execute("SELECT DISTINCT slot, key FROM cosmetic_signature"):
        keys.setdefault(slot, []).append(key)
    out = {}
    for slot, ks in keys.items():
        for k in ks:
            got = infer_cosmetic(con, slot, [k])
            if got:
                out.setdefault(slot, {})[k] = got["value"]
    return jsonify({"success": True, "signatures": out}), 200


@app.route("/stats/denick/cosmetics", methods=["POST"])
@api_auth_required
def denick_cosmetics():
    """
    body {"cosmetics": {"activeKillEffect": "killeffect_cow_rocket", ...} (cosmetics a nick is known to use) and/or
    "observed": {"activeKillMessages": ["{v} was ... by {k}.", ...], ...} (what the nick showed in a game: turned
    into cosmetics with what everyone's games taught the server), "limit": 20}
    -> {"inferred": {slot: {value, share, seen}}, "candidates": [...]}: players who have them selected, best first.
    each matching slot scores by how rare that choice is (log(players known / players with it)); a known player with
    another choice in an observed slot loses that much (cosmetics are changed now and then, so it's not ruled out).
    default choices aren't stored, so they don't match
    """
    data = json_body() or {}
    con = db()
    seen = clean_cosmetics(data.get("cosmetics")) or {}
    inferred = {}
    observed = data.get("observed")
    if isinstance(observed, dict):
        for slot, keys in list(observed.items())[:30]:
            if not (isinstance(slot, str) and COSMETIC_SLOT_RE.match(slot) and isinstance(keys, list)) or slot in seen:
                continue
            keys = [k for k in keys[:50] if isinstance(k, str) and SIGNATURE_KEY_RE.match(k)]
            got = infer_cosmetic(con, slot, keys) if keys else None
            if got:
                inferred[slot] = got
                seen[slot] = got["value"]
    if not seen:
        if isinstance(observed, dict):
            return jsonify({"success": True, "known": 0, "inferred": {}, "candidates": []}), 200
        return fail("cosmetics must be an object of at least one {slot: value}")
    limit = min(max(as_int(data.get("limit")) or 20, 1), 100)
    total = con.execute("SELECT COUNT(*) FROM cosmetics_known").fetchone()[0]
    if total == 0:
        return jsonify({"success": True, "known": 0, "inferred": inferred, "candidates": []}), 200
    weights = {}
    for slot, value in seen.items():
        n = con.execute("SELECT COUNT(*) FROM player_cosmetic WHERE slot = ? AND value = ?", (slot, value)).fetchone()[0]
        weights[slot] = math.log(total / n) if n else 0.0
    where = " OR ".join("(slot = ? AND value = ?)" for _ in seen)
    args = [x for kv in seen.items() for x in kv]
    uuids = [r[0] for r in con.execute(f"SELECT DISTINCT uuid FROM player_cosmetic WHERE {where} LIMIT 5000", args)]
    if not uuids:
        return jsonify({"success": True, "known": total, "inferred": inferred, "candidates": []}), 200
    marks = ",".join("?" * len(uuids))
    slots = ",".join("?" * len(seen))
    have = {}
    for r in con.execute(f"SELECT uuid, slot, value FROM player_cosmetic WHERE uuid IN ({marks}) AND slot IN ({slots})",
                         (*uuids, *seen)):
        have.setdefault(r[0], {})[r[1]] = r[2]
    out = []
    for u in uuids:
        mine = have.get(u, {})
        matched = [k for k, v in seen.items() if mine.get(k) == v]
        other = [k for k, v in seen.items() if k in mine and mine[k] != v]
        score = sum(weights[k] for k in matched) - sum(weights[k] for k in other)
        out.append({"uuid": u, "score": round(score, 3), "matched": matched, "different": other})
    out.sort(key=lambda c: (-c["score"], c["uuid"]))
    out = out[:limit]
    attach_player_info(out)
    for c in out:
        c["username"] = (c.get("stats") or {}).get("username")
    return jsonify({"success": True, "known": total, "weights": {k: round(v, 3) for k, v in weights.items()},
                    "inferred": inferred, "candidates": out}), 200


def attach_player_info(rows: list[dict]) -> None:
    """adds latest stats and blacklist tag to each {uuid: ...} dict"""
    uuids = [r["uuid"] for r in rows if r.get("uuid")]
    if not uuids:
        return
    marks = ",".join("?" * len(uuids))
    stats = {r["uuid"]: dict(r) for r in db().execute(f"SELECT * FROM player_stats WHERE uuid IN ({marks})", uuids)}
    tags = {r["uuid"]: public_tag(r) for r in db().execute(f"SELECT * FROM player WHERE uuid IN ({marks})", uuids)}
    for r in rows:
        r["stats"] = stats.get(r.get("uuid"))
        r["tag"] = tags.get(r.get("uuid"))


# ---------------------------------------------------------------- mains of alts and denicked nicks

def denick_from(p: dict) -> dict | None:
    """the mod's {"denick": {"uuid", "name", "source"}} on a nick entry: who the nick really is"""
    d = first(p, "denick", "main")
    if not isinstance(d, dict) or not is_name(d.get("name")):
        return None
    # confirmed: a final / bed count from kill messages matched the account too, not only the skin
    return {"uuid": clean_uuid(d.get("uuid")), "name": d["name"], "source": clamp_str(d.get("source"), 32),
            "confirmed": as_bool(d.get("confirmed"))}


def record_denick(cur, nick_name: str, d: dict, at: str, source: str) -> None:
    """
    latest denick for a nick name. a confirmed one replaces an unconfirmed one whatever their times, an unconfirmed
    one never replaces a confirmed one; otherwise the newer wins
    """
    confirmed = None if d.get("confirmed") is None else int(d["confirmed"])
    cur.execute("""
        INSERT INTO known_main (name_lc, name, main_uuid, main_name, source, method, confirmed, at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(name_lc) DO UPDATE SET name = excluded.name, main_uuid = excluded.main_uuid,
            main_name = excluded.main_name, source = excluded.source, method = excluded.method,
            confirmed = excluded.confirmed, at = excluded.at
        WHERE COALESCE(excluded.confirmed, 0) > COALESCE(known_main.confirmed, 0)
           OR (COALESCE(excluded.confirmed, 0) = COALESCE(known_main.confirmed, 0) AND excluded.at >= known_main.at)
    """, (nick_name.lower(), nick_name, d["uuid"], d["name"], source, d["source"], confirmed, at))


def attach_mains(rows: list[dict]) -> None:
    """
    adds "main": {"name", "uuid", "kind": "alt" | "nick", "source"} (or None) to player dicts with uuid / username /
    nick. from, in order: the row's own denick (main_name, a game's), a blacklist tag's "alt for", and the latest
    denick the mod reported for that nick name
    """
    if not rows:
        return
    con = db()
    uuids = sorted({r["uuid"] for r in rows if r.get("uuid")})
    names = sorted({r["username"].lower() for r in rows if r.get("username")})
    by_uuid, by_name, denicks = {}, {}, {}
    for chunk in (uuids[i:i + 500] for i in range(0, len(uuids), 500)):
        for t in con.execute(f"SELECT uuid, alt_for, nick FROM player WHERE alt_for IS NOT NULL AND uuid IN "
                             f"({','.join('?' * len(chunk))})", chunk):
            by_uuid[t["uuid"]] = t
    for chunk in (names[i:i + 500] for i in range(0, len(names), 500)):
        marks = ",".join("?" * len(chunk))
        for t in con.execute(f"SELECT username, alt_for, nick FROM player WHERE alt_for IS NOT NULL AND uuid IS NULL "
                             f"AND lower(username) IN ({marks})", chunk):
            by_name[t["username"].lower()] = t
        for k in con.execute(f"SELECT * FROM known_main WHERE name_lc IN ({marks})", chunk):
            denicks[k["name_lc"]] = k
    for r in rows:
        main = None
        name = (r.get("username") or "").lower()
        if r.get("main_name"):
            confirmed = r.get("main_confirmed")
            main = {"name": r["main_name"], "uuid": r.get("main_uuid"), "kind": "nick", "source": "game",
                    "method": r.get("main_method"), "confirmed": None if confirmed is None else bool(confirmed)}
        else:
            t = by_uuid.get(r.get("uuid")) or by_name.get(name)
            if t is not None:
                main = {"name": t["alt_for"], "uuid": None, "kind": "nick" if t["nick"] else "alt", "source": "tag"}
            elif (r.get("nick") or not r.get("uuid")) and name in denicks:
                k = denicks[name]
                main = {"name": k["main_name"], "uuid": k["main_uuid"], "kind": "nick", "source": k["source"],
                        "method": k["method"], "at": k["at"],
                        "confirmed": None if k["confirmed"] is None else bool(k["confirmed"])}
        if main and main["name"].lower() == name:
            main = None
        for col in ("main_name", "main_uuid", "main_method", "main_confirmed"):
            r.pop(col, None)
        r["main"] = main


# ---------------------------------------------------------------- games

GAME_RESULTS = ("WIN", "LOSS", "UNKNOWN")


def clamp_str(value, length=64) -> str | None:
    if value is None:
        return None
    return str(value)[:length]


# a chat line some client mods make the mod see twice (they re-send messages they rewrote) shows up as the same event
# twice within a second. none of these can really happen that fast: a final kill or a broken bed happens once, and a
# player takes 5 seconds to respawn before they can die again. per event type: (event field, game_player column it counted in)
REPEATABLE_EVENTS = {
    "FINAL_KILL": (("player", "final_deaths"), ("by", "final_kills")),
    "KILL": (("player", "deaths"), ("by", "kills")),
    "DEATH": (("player", "deaths"),),
    "BED_BROKEN": (("by", "beds_broken"),),
}


REPEAT_WINDOW = 4  # seconds: the same kill or death this close is a repeat (respawning takes 5)


def split_repeats(events: list) -> tuple[list, list]:
    """
    (events without repeated lines, the repeats taken out). a line seen again (a chat mod re-sending chat, or the mod's
    own bug that handled every line twice) is a repeat when it can't happen twice: the same player's final kill or the
    same team's broken bed at any time (each happens once a game), the same kill or death within REPEAT_WINDOW
    """
    kept, repeats, last = [], [], {}
    for e in events:
        if isinstance(e, dict) and e.get("type") in REPEATABLE_EVENTS:
            low = lambda f: str(e.get(f) or "").lower()
            if e["type"] == "FINAL_KILL" and e.get("player"):
                key, window = ("FINAL_KILL", low("player")), None
            elif e["type"] == "BED_BROKEN" and e.get("team"):
                key, window = ("BED_BROKEN", low("team")), None
            else:
                key, window = (e["type"], low("player"), low("by"), low("team")), REPEAT_WINDOW
            t = as_int(e.get("t"))
            if t is not None and key in last and (window is None or 0 <= t - last[key] <= window):
                repeats.append(e)
                continue
            if t is not None:
                last[key] = t
        kept.append(e)
    return kept, repeats


COUNT_COLUMNS = ("final_kills", "final_deaths", "kills", "deaths", "beds_broken")


def timeline_counts(events, added_only: bool = False) -> dict:
    """
    each player's counts (lowercased name -> column -> n) from a timeline, as the mod counts them. added_only: only
    what the server added (lines filled in from other copies, killers another copy recognised)
    """
    out = {}
    for e in events or []:
        if not isinstance(e, dict):
            continue
        for field, column in REPEATABLE_EVENTS.get(e.get("type"), ()):
            if not e.get(field):
                continue
            if added_only and not (e.get("filled_from") or (e.get("killer_from") and field == "by")):
                continue
            c = out.setdefault(str(e[field]).lower(), {})
            c[column] = c.get(column, 0) + 1
    return out


def impossible_counts(players: list[dict]) -> bool:
    """counts no game allows: final-killed twice, more beds than other teams, more final kills than opponents"""
    teams = {str(p.get("team") or "").lower() for p in players if p.get("team")}
    for p in players:
        if (p.get("final_deaths") or 0) > 1:
            return True
        if teams and (p.get("beds_broken") or 0) > max(len(teams) - 1, 1):
            return True
        if p.get("team"):
            opponents = sum(1 for o in players if o.get("team") and str(o["team"]).lower() != str(p["team"]).lower())
            if opponents and (p.get("final_kills") or 0) > opponents:
                return True
    return False


def recount_copy(con, game_id: str) -> str | None:
    """
    a copy whose counts don't fit its own timeline gets them from the timeline: every count exactly double (the mod's
    bug that handled every line twice), or counts no game allows when the timeline's are fine. not a copy an admin
    edited, nor one without a timeline. returns why it was recounted, or None. doesn't commit
    """
    row = con.execute("SELECT data, edited_by FROM game WHERE id = ?", (game_id,)).fetchone()
    if row is None or row["edited_by"]:
        return None
    try:
        data = json.loads(row["data"] or "{}")
    except ValueError:
        return None
    tl = timeline_counts(data.get("events"))
    if not tl:
        return None
    players = [dict(r) for r in con.execute(f"SELECT username, team, {', '.join(COUNT_COLUMNS)} FROM game_player WHERE game = ?",
                                            (game_id,))]
    added = timeline_counts(data.get("events"), added_only=True)
    want = lambda p, c: tl.get(p["username"].lower(), {}).get(c, 0)
    extra = lambda p, c: added.get(p["username"].lower(), {}).get(c, 0)
    # the mod's own counts (without what the server filled in) against the mod's own lines
    own = lambda p, c: (p[c] or 0) - extra(p, c)
    if sum(own(p, c) for p in players for c in COUNT_COLUMNS) > 0 and all(
            own(p, c) == 2 * (want(p, c) - extra(p, c)) for p in players for c in COUNT_COLUMNS):
        why = "doubled"
    elif impossible_counts(players) and not impossible_counts([{**p, **{c: want(p, c) for c in COUNT_COLUMNS}} for p in players]):
        why = "impossible"
    else:
        return None
    for p in players:
        con.execute(f"UPDATE game_player SET {', '.join(f'{c} = ?' for c in COUNT_COLUMNS)} WHERE game = ? AND username = ?",
                    [*(want(p, c) for c in COUNT_COLUMNS), game_id, p["username"]])
    data["recounted"] = why
    con.execute("UPDATE game SET data = ? WHERE id = ?", (json.dumps(data), game_id))
    return why


def undo_repeats(con, game_id: str, repeats: list) -> None:
    """takes what each repeated line added off the players' counts in that game. doesn't commit"""
    for e in repeats:
        for field, column in REPEATABLE_EVENTS[e["type"]]:
            name = e.get(field)
            if name:
                con.execute(f"UPDATE game_player SET {column} = MAX({column} - 1, 0) WHERE game = ? AND username = ?",
                            (game_id, str(name)))


def clean_stored_repeats(con, refresh: bool = True) -> None:
    """
    one time: takes repeated chat lines out of the games sent before the server did it on arrival. refresh: compare
    the copies again after (not when the caller does it later)
    """
    roots = set()
    for game_id, data, edited, root in con.execute("SELECT id, data, edited_by, COALESCE(duplicate_of, id) FROM game").fetchall():
        try:
            extra = json.loads(data or "{}")
        except ValueError:
            continue
        kept, repeats = split_repeats(extra.get("events") or [])
        if not repeats:
            continue
        extra["events"] = kept
        con.execute("UPDATE game SET data = ?, repeats_removed = COALESCE(repeats_removed, 0) + ? WHERE id = ?",
                    (json.dumps(extra), len(repeats), game_id))
        if not edited:  # an admin already fixed this one's numbers by hand
            undo_repeats(con, game_id, repeats)
        roots.add(root)
    for root in roots if refresh else ():
        refresh_conflicts(con, root)
    if roots:
        print(f"[startup] removed repeated chat lines from {len(roots)} games", flush=True)


def parse_game(data) -> tuple[dict | None, object]:
    """
    a GameRecord as the mod sends it (see README.md) to the values the game table stores: (game, None), or
    (None, an error response)
    """
    if data is None:
        return None, fail("body must be a json object")
    players = data.get("players") or []
    events = data.get("events") or []
    if not isinstance(players, list) or not all(isinstance(p, dict) for p in players) or len(players) > 200:
        return None, fail("players must be a list of objects")
    if not isinstance(events, list) or len(events) > 5000:
        return None, fail("events must be a list")
    events, repeats = split_repeats(events)
    # the sender missed part of the game (disconnected and came back, or joined late): fewer lines are expected
    missed = [{"from": as_int(m.get("from")), "to": as_int(m.get("to"))} for m in (data.get("missed") or [])
              if isinstance(m, dict)][:50] if isinstance(data.get("missed"), list) else []
    partial = bool(as_bool(data.get("partial")) or missed)
    try:
        started_at = parse_time(first(data, "startedAt", "started_at"))
        ended_at = parse_time(first(data, "endedAt", "ended_at"))
    except (ValueError, TypeError, OverflowError, OSError):
        return None, fail("startedAt / endedAt must be unix time (ms or s) or iso 8601")
    if started_at is None:
        return None, fail("startedAt is required")
    try:
        sent_at = parse_time(first(data, "sentAt", "sent_at"))
    except (ValueError, TypeError, OverflowError, OSError):
        sent_at = None
    shift = clock_error(started_at, ended_at, now_sql(), sent_at)
    if shift:  # the sender's pc clock was off (wrong time zone / summer time): their times moved onto the real clock
        started_at, ended_at = shift_sql(started_at, shift), shift_sql(ended_at, shift)

    result = str(data.get("result") or "UNKNOWN").upper()
    if result not in GAME_RESULTS:
        result = "UNKNOWN"
    duration = as_int(first(data, "durationSeconds", "duration"))
    if duration is None and ended_at:
        duration = max(0, int((to_ms(ended_at) - to_ms(started_at)) / 1000))
    mode = clamp_str(data.get("mode"))
    self_entry = next((p for p in players if as_bool(p.get("self"))), None)
    return {
        "id": clamp_str(data.get("id"), 64), "players": players, "repeats": repeats, "events": events,
        "columns": {
            "timestamp": ended_at or started_at, "started_at": started_at, "ended_at": ended_at, "duration": duration,
            "server": clamp_str(data.get("server")), "mode": mode,
            "mode_name": clamp_str(first(data, "modeName", "mode_name")) or mode, "map": clamp_str(data.get("map")),
            "result": result, "end_reason": clamp_str(first(data, "endReason", "end_reason")),
            "my_team": clamp_str(first(data, "myTeam", "my_team")),
            "winning_team": clamp_str(first(data, "winningTeam", "winning_team", "winner")),
            "player_count": as_int(first(data, "playerCount", "player_count")) or len(players),
            "replay_command": clamp_str(first(data, "replayCommand", "replay_command"), 128),
            "submitter_name": clamp_str(self_entry.get("name")) if self_entry else None,
            "submitter_uuid": clean_uuid(self_entry.get("uuid")) if self_entry else None,
            "data": json.dumps({"events": events, **({"missed": missed} if missed else {}),
                                **({"clock_shift": shift} if shift else {})}),
            "repeats_removed": len(repeats) or None, "partial": int(partial),
            # the mod says it was a private game: kept, but hidden and left out of stats
            "private": int(bool(as_bool(first(data, "privateGame", "private")))),
        },
    }, None


def store_game_players(cur, game_id: str, players: list, stats_at: str, duplicate_of, seen: set = frozenset()) -> None:
    """
    a game's player rows, plus the stats, skins and denicks they carry. seen: names (lowercased) the game's other
    copies (or this copy, sent before) already stored: their skins and denicks aren't counted again
    """
    for p in players:
        name = p.get("name") or p.get("username")
        if not is_name(name):
            continue
        uuid = clean_uuid(p.get("uuid"))
        nick = as_bool(p.get("nick")) or False
        denick = denick_from(p) if nick else None
        stats = stats_from(p, flat=False)
        tags = p.get("tags") if isinstance(p.get("tags"), list) else []
        cur.execute("""
            INSERT OR REPLACE INTO game_player (
                game, uuid, username, team, nick, self, star, fkdr, wlr, finals_total, beds_total, wins_total,
                first_login, skin_hash, tags, times_met_before, final_kills, final_deaths, kills, deaths,
                beds_broken, bed_lost, bed_lost_at, bed_lost_by, won, eliminated_at, main_uuid, main_name,
                main_method, main_confirmed)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (game_id, uuid, name, clamp_str(p.get("team"), 32), int(nick), int(as_bool(p.get("self")) or False),
              stats["star"], stats["fkdr"], stats["wlr"], stats["finals"], stats["beds"], stats["wins"],
              stats["first_login"], clamp_str(first(p, "skinHash", "skin_hash"), 128),
              json.dumps([str(t)[:64] for t in tags[:20]]), as_int(first(p, "timesMetBefore", "times_met_before")),
              as_int(first(p, "finalKills", "final_kills", "finals")) or 0,
              as_int(first(p, "finalDeaths", "final_deaths")) or 0,
              as_int(p.get("kills")) or 0, as_int(p.get("deaths")) or 0,
              as_int(first(p, "bedsBroken", "beds_broken")) or 0,
              as_bool(first(p, "bedLost", "bed_lost")),
              none_if_negative(as_int(first(p, "bedLostAt", "bed_lost_at"))),
              clamp_str(first(p, "bedLostBy", "bed_lost_by"), 16), as_bool(p.get("won")),
              none_if_negative(as_int(first(p, "eliminatedAt", "eliminated_at"))),
              denick["uuid"] if denick else None, denick["name"] if denick else None,
              denick["source"] if denick else None,
              None if not denick or denick["confirmed"] is None else int(denick["confirmed"])))
        if denick and name.lower() not in seen:
            record_denick(cur, name, denick, stats_at, f"game:{g.user}")

        if name.lower() not in seen:  # skins of a game sent twice are only counted once
            store_player_stats(cur, p, stats_at, f"game:{game_id}", flat=False)
        elif uuid and not nick:
            record_stats(cur, uuid, name, stats, stats_at, f"game:{game_id}")


def sync_private(con, game_id: str) -> None:
    """a game is private for everyone when any copy of it is (one sender's mod sent privateGame). doesn't commit"""
    row = con.execute("SELECT COALESCE(duplicate_of, id) FROM game WHERE id = ?", (game_id,)).fetchone()
    if row is None:
        return
    root = row[0]
    if con.execute("SELECT 1 FROM game WHERE (id = ? OR duplicate_of = ?) AND private = 1", (root, root)).fetchone():
        con.execute("UPDATE game SET private = 1 WHERE (id = ? OR duplicate_of = ?) AND private = 0", (root, root))


@app.route("/games/add", methods=["POST"])
@api_auth_required
def add_game():
    """
    a finished game, exactly as the mod writes it to games.jsonl (GameRecord), see README.md
    resubmitting the same id is a no-op, so the mod can retry safely
    """
    game, error = parse_game(json_body())
    if error:
        return error
    game_id = game["id"] or secrets.token_hex(16)
    con = db()
    write_lock(con)
    if con.execute("SELECT 1 FROM game WHERE id = ?", (game_id,)).fetchone():
        con.rollback()
        return jsonify({"success": True, "id": game_id, "duplicate": True, "message": "already submitted"}), 200

    cols = game["columns"]
    # the same game sent by a teammate who also runs the mod: kept, but linked and left out of trends
    duplicate_of = find_same_game(con, matching.copy_info(
        id=game_id, started_at=cols["started_at"], ended_at=cols["ended_at"], server=cols["server"], map=cols["map"],
        mode=cols["mode"], data=json.loads(cols["data"]), senders=[g.user],
        names=[p.get("name") or p.get("username") for p in game["players"]]))
    row = {"id": game_id, **cols, "submitted_by": g.user, "duplicate_of": duplicate_of}
    cur = con.cursor()
    try:
        cur.execute(f"INSERT INTO game ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
        seen = set() if duplicate_of is None else {x[0].lower() for x in con.execute(
            "SELECT username FROM game_player WHERE game IN (SELECT id FROM game WHERE id = ? OR duplicate_of = ?)",
            (duplicate_of, duplicate_of))}
        store_game_players(cur, game_id, game["players"], cols["ended_at"] or cols["started_at"], duplicate_of, seen)
        undo_repeats(con, game_id, game["repeats"])
        recount_copy(con, game_id)
        infer_teams(con, game_id)
        sync_private(con, game_id)
        if duplicate_of is not None:
            align_clocks(con, game_id, duplicate_of)
            refresh_conflicts(con, duplicate_of)
        con.commit()
    except sqlite3.Error as e:
        con.rollback()
        return fail(f"could not store game: {e}", 500)
    return jsonify({"success": True, "id": game_id, "duplicate_of": duplicate_of,
                    "repeats_removed": len(game["repeats"])}), 200


@app.route("/games/update", methods=["POST"])
@api_auth_required
def update_game():
    """
    the whole record of a game the sender left and rejoined, sent again when it closes (same id, "missed" now closed,
    plus everything after the rejoin). replaces the sender's own copy: the game row, its players and timeline, then
    links it to the other copies again and fills in the time it still missed. 404 when no game has that id (the mod
    then uses /games/add), 403 when it's someone else's copy
    """
    game, error = parse_game(json_body())
    if error:
        return error
    game_id = game["id"]
    if not game_id:
        return fail("id is required")
    con = db()
    write_lock(con)
    row = con.execute("SELECT submitted_by, duplicate_of FROM game WHERE id = ?", (game_id,)).fetchone()
    if row is None:
        con.rollback()
        return fail("game not found", 404)
    if row["submitted_by"] != g.user:
        con.rollback()
        return fail("that game was sent by another account", 403)

    cols = game["columns"]
    group = row["duplicate_of"] or game_id
    seen = {r[0].lower() for r in con.execute(  # this copy's players and its other copies': skins already counted
        "SELECT username FROM game_player WHERE game IN (SELECT id FROM game WHERE id = ? OR duplicate_of = ?)", (group, group))}
    duplicate_of = row["duplicate_of"]
    has_copies = con.execute("SELECT 1 FROM game WHERE duplicate_of = ?", (game_id,)).fetchone() is not None
    if duplicate_of is None and not has_copies:  # the longer player list may now match someone else's copy
        duplicate_of = find_same_game(con, matching.copy_info(
            id=game_id, started_at=cols["started_at"], ended_at=cols["ended_at"], server=cols["server"], map=cols["map"],
            mode=cols["mode"], data=json.loads(cols["data"]), senders=[g.user],
            names=[p.get("name") or p.get("username") for p in game["players"]]), exclude=game_id)
    # the mod's numbers replace whatever was filled in or edited on the old record (a game marked private stays so)
    fields = {**cols, "private": cols["private"] or con.execute("SELECT private FROM game WHERE id = ?", (game_id,)).fetchone()[0], "duplicate_of": duplicate_of, "filled_lines": None, "filled_from": None, "conflicts": None,
              "edited_by": None, "edited_at": None}
    cur = con.cursor()
    try:
        cur.execute(f"UPDATE game SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?", [*fields.values(), game_id])
        cur.execute("DELETE FROM game_player WHERE game = ?", (game_id,))
        store_game_players(cur, game_id, game["players"], cols["ended_at"] or cols["started_at"], duplicate_of, seen)
        undo_repeats(con, game_id, game["repeats"])
        recount_copy(con, game_id)
        infer_teams(con, game_id)
        sync_private(con, game_id)
        if duplicate_of is not None:
            align_clocks(con, game_id, duplicate_of)
        refresh_conflicts(con, game_id)
        con.commit()
    except sqlite3.Error as e:
        con.rollback()
        return fail(f"could not update the game: {e}", 500)
    return jsonify({"success": True, "id": game_id, "duplicate_of": duplicate_of,
                    "repeats_removed": len(game["repeats"])}), 200


CONFLICT_COUNTS = (("final_kills", "final kills"), ("final_deaths", "final deaths"), ("beds_broken", "beds"),
                   ("kills", "kills"), ("deaths", "deaths"))


# where each count comes from in a timeline: (event type, the player's role in it, the other player's role)
COUNT_SOURCES = {
    "final_kills": (("FINAL_KILL", "by", "player"),),
    "final_deaths": (("FINAL_KILL", "player", "by"),),
    "kills": (("KILL", "by", "player"),),
    "deaths": (("KILL", "player", "by"), ("DEATH", "player", None)),
    "beds_broken": (("BED_BROKEN", "by", None),),
}


def counted_events(copy: dict, name_lc: str, column: str) -> list[tuple]:
    """the timeline lines that made up a player's count in one copy: [(t, type, other player lowercased or "")]"""
    out = []
    for e in copy["events"]:
        for etype, role, other in COUNT_SOURCES[column]:
            if e.get("type") == etype and str(e.get(role) or "").lower() == name_lc:
                out.append((as_int(e.get("t")) or 0, etype, str(e.get(other) or "").lower() if other else ""))
    return out


def explain_lower(high: dict, low: dict, name_lc: str, column: str, difference: int) -> set[str] | None:
    """
    why a copy counted less for a player than another copy, from the two timelines: the reasons, or None when the
    timelines don't explain it (then it's a real conflict). the lines only the higher copy has are explained when
    the lower copy's sender left or missed part of the game, didn't recognise the killer (it has a death without one
    at that moment), or didn't have the other player in its player list
    """
    missing = counted_events(high, name_lc, column)
    for t, etype, other in counted_events(low, name_lc, column):
        match = next((m for m in missing if abs(m[0] - t) <= 2 and m[2] == other), None)
        if match:
            missing.remove(match)
    if len(missing) < difference:  # the counts differ more than the timelines do (edited, or not from the timeline)
        return None
    reasons = set()
    for t, etype, other in missing[:difference]:
        if column in ("kills", "final_kills") and any(
                abs((as_int(e.get("t")) or 0) - t) <= 2 and str(e.get("player") or "").lower() == other and not e.get("by")
                and e.get("type") in ("DEATH", "FINAL_KILL") for e in low["events"]):
            reasons.add("didn't recognise the killer")
        elif other and other not in low["players"]:
            reasons.add("didn't have the other player in its player list")
        elif not low["complete"]:
            reasons.add("left or missed part of the game")
        else:
            return None
    return reasons


def game_conflicts(con, game_id) -> dict | None:
    """
    compares every copy of a game several people sent: {"root", "copies", "conflicts", "notes"}, or None if it was
    sent once. a conflict is a player whose team, won, finals, final deaths, beds, kills or deaths differ between
    copies in a way the timelines don't explain, or a different winning team. lower counts explained by the timelines
    (the sender left early or missed part of the game, their mod didn't recognise a killer or didn't have a player in
    its list, see explain_lower) are notes, as is a player only some copies have
    """
    row = con.execute("SELECT COALESCE(duplicate_of, id) FROM game WHERE id = ?", (game_id,)).fetchone()
    if row is None:
        return None
    root = row[0]
    copies = []
    for r in con.execute("SELECT id, submitted_by, submitter_name, winning_team, partial, data FROM game "
                         "WHERE id = ? OR duplicate_of = ? ORDER BY rowid", (root, root)):
        try:
            events = [e for e in json.loads(r["data"] or "{}").get("events") or [] if isinstance(e, dict)]
        except (ValueError, AttributeError):
            events = []
        players = {p["username"].lower(): dict(p) for p in con.execute(
            "SELECT username, team, won, final_kills, final_deaths, beds_broken, kills, deaths FROM game_player WHERE game = ?",
            (r["id"],))}
        ended = any(e.get("type") == "GAME_END" for e in events)
        copies.append({"game": r["id"], "user": r["submitted_by"], "name": r["submitter_name"],
                       "winning_team": r["winning_team"], "players": players, "events": events,
                       "partial": bool(r["partial"]), "complete": ended and not r["partial"]})
    if len(copies) < 2:
        return None

    conflicts, notes = [], []

    def entry(player, field, pairs):
        conflicts.append({"player": player, "field": field,
                          "values": [{"game": c["game"], "user": c["user"], "name": c["name"], "value": v} for c, v in pairs]})

    winners = [(c, c["winning_team"]) for c in copies]
    if len({w.strip().lower() for _, w in winners if w}) > 1:
        entry(None, "winning team", winners)

    names = {}
    for c in copies:
        for key, p in c["players"].items():
            names.setdefault(key, p["username"])
    only_in = {}
    for key, name in sorted(names.items()):
        present = [(c, c["players"][key]) for c in copies if key in c["players"]]
        if len(present) < len(copies):
            only_in.setdefault(", ".join(c["user"] for c, _ in present), []).append(name)
        if len(present) < 2:
            continue
        if len({p["team"].strip().lower() for _, p in present if p["team"]}) > 1:
            entry(name, "team", [(c, p["team"]) for c, p in present])
        if len({bool(p["won"]) for _, p in present if p["won"] is not None}) > 1:
            entry(name, "won", [(c, None if p["won"] is None else bool(p["won"])) for c, p in present])
        for col, label in CONFLICT_COUNTS:
            values = [(c, p[col] or 0) for c, p in present]
            top_copy, top = max(values, key=lambda cv: cv[1])
            if all(v == top for _, v in values):
                continue
            reasons, explained = set(), True
            for c, v in values:
                if v == top:
                    continue
                why = explain_lower(top_copy, c, key, col, top - v)
                if why is None:
                    explained = False
                    break
                reasons |= {f"{c['user']}'s {r}" for r in why}
            if explained:
                notes.append(f"{name}'s {label} are lower in some copies ({'; '.join(sorted(reasons))})")
            else:
                entry(name, label, values)
    for senders, players in only_in.items():
        notes.append(f"Only in {senders}'s copy: {', '.join(players)}")
    return {"root": root, "conflicts": conflicts, "notes": notes,
            "copies": [{"game": c["game"], "user": c["user"], "name": c["name"], "complete": c["complete"],
                        "partial": c["partial"]} for c in copies]}


def same_line(a: dict, b: dict) -> bool:
    """two timeline lines about the same thing happening, even when the two mods recorded it a bit differently: a
    final kill of the same player (they only have one), a kill or death of the same player within 2 seconds (with or
    without a recognised killer), or the same team's bed"""
    ta, tb = a.get("type"), b.get("type")
    victim = lambda e: str(e.get("player") or "").lower()
    if ta == "FINAL_KILL" or tb == "FINAL_KILL":
        return ta == tb and victim(a) == victim(b)
    if ta == "BED_BROKEN" or tb == "BED_BROKEN":
        return ta == tb and str(a.get("team") or "").lower() == str(b.get("team") or "").lower()
    return {ta, tb} <= {"KILL", "DEATH"} and victim(a) == victim(b) and abs((as_int(a.get("t")) or 0) - (as_int(b.get("t")) or 0)) <= 2


joined_late = matching.joined_late  # a record that started after the game did ("missed": [{"to": 0}]), not lined up yet


def align_late_copy(con, copy: dict, source: dict) -> None:
    """
    a late record's times count from when its sender joined, not from the game's start. moves them onto the game's
    clock: by how much the same final kills and broken beds are later in a complete copy (the middle value), or else
    by the gap between the two start times. its missed time becomes the game's start up to when it joined. doesn't
    commit
    """
    diffs = sorted((as_int(x.get("t")) or 0) - (as_int(e.get("t")) or 0) for e in copy["events"]
                   if e.get("type") in ("FINAL_KILL", "BED_BROKEN")
                   for x in source["events"] if x.get("type") == e["type"] and same_line(e, x))
    if diffs:
        offset = diffs[len(diffs) // 2]
    else:
        try:
            offset = int((datetime.datetime.strptime(copy["started_at"], "%Y-%m-%d %H:%M:%S")
                          - datetime.datetime.strptime(source["started_at"], "%Y-%m-%d %H:%M:%S")).total_seconds())
        except (TypeError, ValueError):
            offset = 0
    offset = max(offset, 0)
    for e in copy["events"]:
        if as_int(e.get("t")) is not None:
            e["t"] = as_int(e["t"]) + offset
    copy["data"]["events"] = copy["events"]
    copy["data"]["missed"] = [m for m in copy["data"].get("missed") or []
                              if not (isinstance(m, dict) and m.get("from") is None and m.get("to") == 0)] + [{"from": None, "to": offset}]
    copy["data"]["aligned_by"] = offset
    con.execute("UPDATE game SET data = ? WHERE id = ?", (json.dumps(copy["data"]), copy["id"]))
    if offset:
        con.execute("UPDATE game_player SET eliminated_at = eliminated_at + ?, bed_lost_at = bed_lost_at + ? WHERE game = ?",
                    (offset, offset, copy["id"]))


def copy_offset(copy: dict, source: dict) -> int:
    """how many seconds later the source copy's clock has the same moments than this copy's: the middle difference
    of the final kills / broken beds both saw themselves (0 when they share none)"""
    mine = {k: t for k, (t, _) in matching.anchors(copy["events"]).items()}
    diffs = sorted(t - mine[k] for k, (t, _) in matching.anchors(source["events"]).items() if k in mine)
    return diffs[len(diffs) // 2] if diffs else 0


def fits(line: dict, events: list) -> bool:
    """whether a line from another copy belongs in this timeline: something it doesn't have yet, and possible there"""
    low = lambda v: str(v or "").strip().lower()
    kind, who, t = line.get("type"), low(line.get("player")), as_int(line.get("t")) or 0
    for x in events:
        xt, xkind = as_int(x.get("t")) or 0, x.get("type")
        if kind == "TEAM_ELIMINATED":
            if xkind == kind and low(x.get("team")) == low(line.get("team")):
                return False
            continue
        if same_line(line, x):
            return False
        if kind in ("KILL", "DEATH"):
            if xkind in ("KILL", "DEATH") and low(x.get("player")) == who and abs(xt - t) <= REPEAT_WINDOW:
                return False  # the same death, a few seconds off
            if xkind == "FINAL_KILL" and low(x.get("player")) == who and xt < t - 1:
                return False  # they were already out
        if kind == "FINAL_KILL" and xkind in ("KILL", "DEATH") and low(x.get("player")) == who and xt > t + 1:
            return False  # this timeline has them dying again later
    return True


def fill_missed_time(con, root: str) -> None:
    """
    the copies of a game fill each other in. kills a copy recorded without a killer get the killer another copy
    recognised ("killer_from"). a late record is moved onto the game's clock. then every copy (but an admin-edited
    one) gets the kills, finals, deaths, broken beds and eliminations another copy saw and it didn't, wherever they
    fit its timeline (see fits): what it missed by leaving, disconnecting or joining late, and lines its chat
    dropped, with the counts, broken beds and eliminations they add. added lines carry "filled_from". who won is
    settled after, in settle_outcome. doesn't commit
    """
    copies = []
    for r in con.execute("SELECT id, partial, started_at, submitter_name, edited_by, data FROM game "
                         "WHERE id = ? OR duplicate_of = ? ORDER BY rowid", (root, root)):
        try:
            data = json.loads(r["data"] or "{}")
        except ValueError:
            continue
        events = [e for e in data.get("events") or [] if isinstance(e, dict)]
        me = r["submitter_name"] or (con.execute("SELECT username FROM game_player WHERE game = ? AND self = 1",
                                                 (r["id"],)).fetchone() or [None])[0]
        copies.append({"id": r["id"], "partial": bool(r["partial"]), "data": data, "events": events,
                       "started_at": r["started_at"], "me": str(me or "").lower(), "edited": bool(r["edited_by"]),
                       "complete": not r["partial"] and any(e.get("type") == "GAME_END" for e in events)})
    complete = next((c for c in copies if c["complete"]), None)
    if complete is not None:
        for c in copies:
            if joined_late(c["data"]):
                align_late_copy(con, c, complete)
    last_line = lambda c: max((as_int(e.get("t")) or 0 for e in c["events"] if not e.get("filled_from")), default=-1)

    # a kill one copy recorded without a killer (its mod didn't recognise the name) gets the killer another copy saw
    for c in copies:
        named = 0
        for e in c["events"]:
            if e.get("by") or e.get("type") not in ("DEATH", "FINAL_KILL") or not e.get("player"):
                continue
            seen = next((x for o in copies if o is not c for x in o["events"]
                         if x.get("by") and x.get("type") in ("KILL", "FINAL_KILL") and same_line(e, x)), None)
            if seen is None:
                continue
            if e["type"] == "DEATH":
                e["type"] = "KILL"
            e["by"], e["killer_from"] = seen["by"], True
            con.execute(f"UPDATE game_player SET {'final_kills' if e['type'] == 'FINAL_KILL' else 'kills'} = "
                        f"{'final_kills' if e['type'] == 'FINAL_KILL' else 'kills'} + 1 WHERE game = ? AND username = ?",
                        (c["id"], str(seen["by"])))
            named += 1
        if named:
            c["data"]["events"] = c["events"]
            con.execute("UPDATE game SET data = ?, filled_lines = COALESCE(filled_lines, 0) + ? WHERE id = ?",
                        (json.dumps(c["data"]), named, c["id"]))

    # every copy gets the lines another copy saw and it didn't, wherever they fit its own timeline: the time it
    # missed by leaving, disconnecting or joining late, and any line its chat dropped. lines are lined up first (the
    # same final kills / beds tell how far apart two copies' clocks start), and only added when they make sense:
    # not after this copy saw the game end, no death of someone it already saw final killed, no final kill of someone
    # it saw dying later, and nothing it already has (a final by victim, a bed by team, a kill or death of the same
    # player within 4 seconds: nobody respawns that fast)
    order = sorted(copies, key=lambda o: (not o["complete"], -last_line(o)))
    for c in copies:
        if c["edited"]:
            continue
        own = lambda: c["events"] + added
        added, sources = [], []
        end = next((as_int(e.get("t")) for e in c["events"] if e.get("type") == "GAME_END"), None)
        for source in order:
            if source is c:
                continue
            offset = copy_offset(c, source)
            for e in source["events"]:
                kind = e.get("type")
                if (kind not in REPEATABLE_EVENTS and kind != "TEAM_ELIMINATED") or e.get("filled_from"):
                    continue
                t = (as_int(e.get("t")) or 0) - offset
                if end is not None and t > end + 1:
                    continue
                line = {**e, "t": t, "filled_from": source["id"]}
                if not fits(line, own()):
                    continue
                added.append(line)
                sources.append(source["id"])
        if not added:
            continue
        for e in added:
            t = as_int(e.get("t")) or 0
            for field, column in REPEATABLE_EVENTS.get(e["type"], ()):
                if e.get(field):
                    con.execute(f"UPDATE game_player SET {column} = {column} + 1 WHERE game = ? AND username = ?",
                                (c["id"], str(e[field])))
            if e["type"] == "FINAL_KILL" and e.get("player"):
                con.execute("UPDATE game_player SET eliminated_at = COALESCE(eliminated_at, ?) WHERE game = ? AND username = ?",
                            (t, c["id"], str(e["player"])))
            if e["type"] == "BED_BROKEN" and e.get("team"):
                con.execute("UPDATE game_player SET bed_lost = 1, bed_lost_at = ?, bed_lost_by = ? "
                            "WHERE game = ? AND team = ? COLLATE NOCASE AND COALESCE(bed_lost, 0) = 0",
                            (t, e.get("by"), c["id"], str(e["team"])))
        c["data"]["events"] = c["events"] = sorted(c["events"] + added, key=lambda e: as_int(e.get("t")) or 0)
        con.execute("UPDATE game SET data = ?, filled_lines = COALESCE(filled_lines, 0) + ?, filled_from = ? WHERE id = ?",
                    (json.dumps(c["data"]), len(added), max(set(sources), key=sources.count), c["id"]))


TEAM_LINES = ("FINAL_KILL", "KILL", "DEATH", "DISCONNECT", "RECONNECT")  # lines that carry the player's team


def infer_teams(con, game_id: str) -> int:
    """
    players a copy has no team for (the mod read the tab list before teams were set) get one from its timeline: a
    kill / final / death / disconnect line that names their team, or their team being eliminated the moment they
    were final killed (the only player without a team final killed in the 2 seconds before, and no other team
    eliminated then). then their bed, and whether they won when the winner is known. an admin-edited copy is left
    alone. returns how many players got a team. doesn't commit
    """
    row = con.execute("SELECT data, winning_team, edited_by FROM game WHERE id = ?", (game_id,)).fetchone()
    if row is None or row["edited_by"]:
        return 0
    missing = {r[0].lower(): r[0] for r in con.execute(
        "SELECT username FROM game_player WHERE game = ? AND (team IS NULL OR team = '')", (game_id,))}
    if not missing:
        return 0
    try:
        events = [e for e in json.loads(row["data"] or "{}").get("events") or [] if isinstance(e, dict)]
    except ValueError:
        return 0
    low = lambda v: str(v or "").strip().lower()
    found: dict[str, str] = {}
    for e in events:
        if e.get("type") in TEAM_LINES and low(e.get("player")) in missing and e.get("team"):
            found.setdefault(low(e["player"]), str(e["team"]))
    finals = [(as_int(e.get("t")) or 0, low(e.get("player"))) for e in events if e.get("type") == "FINAL_KILL"]
    gone = [(as_int(e.get("t")) or 0, str(e["team"])) for e in events if e.get("type") == "TEAM_ELIMINATED" and e.get("team")]
    for t, team in gone:
        if any(other != team and abs(t2 - t) <= 2 for t2, other in gone):
            continue  # two teams out at once: can't tell whose final was whose
        victims = [v for tf, v in finals if t - 2 <= tf <= t and v in missing and v not in found]
        if len(victims) == 1:
            found[victims[0]] = team
    for name, team in found.items():
        con.execute("UPDATE game_player SET team = ? WHERE game = ? AND username = ? AND (team IS NULL OR team = '')",
                    (team, game_id, missing[name]))
        bed = next((e for e in events if e.get("type") == "BED_BROKEN" and low(e.get("team")) == low(team)), None)
        if bed is not None:
            con.execute("UPDATE game_player SET bed_lost = 1, bed_lost_at = ?, bed_lost_by = ? "
                        "WHERE game = ? AND username = ? AND COALESCE(bed_lost, 0) = 0",
                        (as_int(bed.get("t")), bed.get("by"), game_id, missing[name]))
        if row["winning_team"]:
            con.execute("UPDATE game_player SET won = ? WHERE game = ? AND username = ? AND won IS NULL",
                        (int(low(team) == low(row["winning_team"])), game_id, missing[name]))
    return len(found)


COPY_INFO_COLUMNS = ("map", "mode", "mode_name", "server")
PLAYER_INFO_COLUMNS = ("uuid", "star", "fkdr", "team")


def fill_copy_info(con, root: str) -> None:
    """
    what one copy of a game didn't get, another did: the map, mode and server (a mod that didn't read them), and each
    player's uuid, star, FKDR and team (a mod that didn't look up stats or read teams). only empty values are filled;
    an admin-edited copy is left alone. doesn't commit
    """
    copies = con.execute("SELECT id, edited_by, map, mode, mode_name, server FROM game WHERE id = ? OR duplicate_of = ? "
                         "ORDER BY id = ? DESC, rowid", (root, root, root)).fetchall()
    if len(copies) < 2:
        return
    ids = [c["id"] for c in copies]
    marks = ",".join("?" * len(ids))
    for column in COPY_INFO_COLUMNS:
        value = next((c[column] for c in copies if c[column]), None)
        if value:
            con.execute(f"UPDATE game SET {column} = ? WHERE id IN ({marks}) AND ({column} IS NULL OR {column} = '') "
                        "AND edited_by IS NULL", [value] + ids)
    sets = ", ".join(f"""{c} = COALESCE(NULLIF({c}, ''), (SELECT o.{c} FROM game_player o WHERE o.game IN ({marks})
                         AND o.game != game_player.game AND o.username = game_player.username
                         AND o.{c} IS NOT NULL AND o.{c} != '' LIMIT 1))""" for c in PLAYER_INFO_COLUMNS)
    con.execute(f"UPDATE game_player SET {sets} WHERE game IN ({marks}) "
                f"AND game NOT IN (SELECT id FROM game WHERE edited_by IS NOT NULL)", ids * len(PLAYER_INFO_COLUMNS) + ids)


def settle_outcome(con, root: str) -> None:
    """
    makes the copies of a game agree on who won. the winning team is, in order: the team of a copy that saw VICTORY,
    else what the complete copies (the game's end, not partial) say, else what any copy says; left alone when copies
    at the same level name different teams, or when that team was eliminated in some copy. then in every copy (but
    ones an admin edited by hand): a player's team is filled in when another copy knew it, each player with a team
    won if it's the winning team, the winning team is set, and the sender's result follows their team: a sender who
    left early or missed the end wins when their team did. "result_was" in the data keeps what the mod had said.
    doesn't commit
    """
    low = lambda v: str(v or "").strip().lower()
    copies = []
    for r in con.execute("SELECT id, result, my_team, winning_team, edited_by, partial, data FROM game "
                         "WHERE id = ? OR duplicate_of = ? ORDER BY rowid", (root, root)):
        try:
            data = json.loads(r["data"] or "{}")
        except ValueError:
            continue
        events = [e for e in data.get("events") or [] if isinstance(e, dict)]
        players = [dict(x) for x in con.execute("SELECT username, team, won, self FROM game_player WHERE game = ?", (r["id"],))]
        copies.append({**dict(r), "data": data, "events": events, "players": players,
                       "complete": not r["partial"] and any(e.get("type") == "GAME_END" for e in events)})
    if len(copies) < 2:
        return

    spelled = {}  # lowercased team -> as a copy wrote it
    for c in copies:
        for t in [c["my_team"], c["winning_team"], *(x["team"] for x in c["players"])]:
            if t:
                spelled.setdefault(low(t), t)
    team_of = lambda c: c["my_team"] or next((x["team"] for x in c["players"] if x["self"] and x["team"]), None)
    eliminated = {low(e.get("team")) for c in copies for e in c["events"]
                  if e.get("type") == "TEAM_ELIMINATED" and e.get("team")}
    winner = None
    for options in ({low(team_of(c)) for c in copies if c["result"] == "WIN" and team_of(c) and "result_was" not in c["data"]},
                    {low(c["winning_team"]) for c in copies if c["complete"] and c["winning_team"]},
                    {low(c["winning_team"]) for c in copies if c["winning_team"]}):
        if len(options) > 1:
            return  # copies say different teams won: a real conflict, left for an admin
        if options:
            winner = next(iter(options))
            break
    if winner is None or winner in eliminated:
        return

    known_team = {}  # player -> their team, when every copy that knows it agrees
    for c in copies:
        for x in c["players"]:
            if x["team"]:
                known_team.setdefault(x["username"].lower(), set()).add(low(x["team"]))
    for c in copies:
        if c["edited_by"]:
            continue
        for x in c["players"]:
            team = x["team"]
            if not team and len(known_team.get(x["username"].lower(), ())) == 1:
                team = spelled[next(iter(known_team[x["username"].lower()]))]
                con.execute("UPDATE game_player SET team = ? WHERE game = ? AND username = ?", (team, c["id"], x["username"]))
                x["team"] = team
            if team and x["won"] != int(low(team) == winner):
                con.execute("UPDATE game_player SET won = ? WHERE game = ? AND username = ?",
                            (int(low(team) == winner), c["id"], x["username"]))
        if low(c["winning_team"]) != winner:
            con.execute("UPDATE game SET winning_team = ? WHERE id = ?", (spelled[winner], c["id"]))
        mine = team_of(c)
        if mine:
            result = "WIN" if low(mine) == winner else "LOSS"
            if result != c["result"]:
                c["data"].setdefault("result_was", c["result"])
                con.execute("UPDATE game SET result = ?, data = ? WHERE id = ?", (result, json.dumps(c["data"]), c["id"]))
            if not c["my_team"]:
                con.execute("UPDATE game SET my_team = ? WHERE id = ?", (mine, c["id"]))


def refresh_conflicts(con, game_id) -> None:
    """
    fills in the time copies of that game missed from a complete copy, then stores how many conflicts its copies
    have on its first copy (NULL when it was sent once)
    """
    row = con.execute("SELECT COALESCE(duplicate_of, id) FROM game WHERE id = ?", (game_id,)).fetchone()
    if row is not None:
        root = lead_copy(con, row[0])
        fill_missed_time(con, root)
        for (copy,) in con.execute("SELECT id FROM game WHERE id = ? OR duplicate_of = ?", (root, root)).fetchall():
            infer_teams(con, copy)
        fill_copy_info(con, root)
        settle_outcome(con, root)
    info = game_conflicts(con, game_id)
    if info is None:
        con.execute("UPDATE game SET conflicts = NULL WHERE id = ?", (game_id,))
        return
    con.execute("UPDATE game SET conflicts = NULL WHERE duplicate_of = ?", (info["root"],))
    con.execute("UPDATE game SET conflicts = ? WHERE id = ?", (len(info["conflicts"]), info["root"]))


def delete_games(con, ids) -> int:
    """
    deletes games (and their players). a game other people also sent keeps existing: its next copy becomes the one
    everyone's games use, and the remaining copies point at that one. doesn't commit
    """
    deleted = 0
    for game_id in ids:
        row = con.execute("SELECT duplicate_of FROM game WHERE id = ?", (game_id,)).fetchone()
        if row is None:
            continue
        copies = [r[0] for r in con.execute("SELECT id FROM game WHERE duplicate_of = ? ORDER BY rowid", (game_id,))]
        if copies:
            con.execute("UPDATE game SET duplicate_of = NULL WHERE id = ?", (copies[0],))
            con.execute("UPDATE game SET duplicate_of = ? WHERE duplicate_of = ?", (copies[0], game_id))
        con.execute("DELETE FROM game_player WHERE game = ?", (game_id,))
        deleted += con.execute("DELETE FROM game WHERE id = ?", (game_id,)).rowcount
        remaining = copies[0] if copies else row[0]  # the game's first copy now, if any copy is left
        if remaining:
            refresh_conflicts(con, remaining)
    return deleted


@app.route("/games/delete", methods=["POST"])
@api_auth_required
def delete_game():
    """body {"id"}: admins only. deletes that copy of the game; other people's copies of it stay"""
    if not is_admin(g.user):
        return fail("only admins can delete games", 403)
    game_id = str((json_body() or {}).get("id") or "")
    con = db()
    row = con.execute("SELECT id, submitted_by, map, mode_name, started_at FROM game WHERE id = ?", (game_id,)).fetchone()
    if row is None:
        return fail("game not found", 404)
    try:
        delete_games(con, [game_id])
        con.commit()
    except sqlite3.Error as e:
        con.rollback()
        return fail(f"could not delete the game: {e}", 500)
    admin_log(f"deleted game {game_id} ({row['mode_name']} {row['map']} {row['started_at']}, sent by {row['submitted_by']})")
    return jsonify({"success": True, "id": game_id}), 200


def unfill_copy(con, game_id: str) -> None:
    """takes out what other copies filled into this one (lines and killers), with the counts they added. doesn't commit"""
    row = con.execute("SELECT data FROM game WHERE id = ?", (game_id,)).fetchone()
    try:
        data = json.loads(row["data"] or "{}") if row else {}
    except ValueError:
        return
    kept = []
    for e in data.get("events") or []:
        if not isinstance(e, dict):
            continue
        if e.get("filled_from"):
            for field, column in REPEATABLE_EVENTS.get(e.get("type"), ()):
                if e.get(field):
                    con.execute(f"UPDATE game_player SET {column} = MAX({column} - 1, 0) WHERE game = ? AND username = ?",
                                (game_id, str(e[field])))
            continue
        if e.get("killer_from"):
            column = "final_kills" if e.get("type") == "FINAL_KILL" else "kills"
            con.execute(f"UPDATE game_player SET {column} = MAX({column} - 1, 0) WHERE game = ? AND username = ?",
                        (game_id, str(e.get("by"))))
            e = {k: v for k, v in e.items() if k not in ("by", "killer_from")}
            if e.get("type") == "KILL":
                e["type"] = "DEATH"
        kept.append(e)
    data["events"] = kept
    con.execute("UPDATE game SET data = ?, filled_lines = NULL, filled_from = NULL, conflicts = NULL WHERE id = ?",
                (json.dumps(data), game_id))


@app.route("/games/similar", methods=["POST"])
@api_auth_required
def similar_games():
    """
    admins only. body {"id"}: other games started within 30 minutes of it that share players with it, most shared
    first: the ones that may be the same game sent by someone else but weren't combined
    """
    if not is_admin(g.user):
        return fail("only admins can combine games", 403)
    con = db()
    row = con.execute("SELECT id, started_at, COALESCE(duplicate_of, id) AS root FROM game WHERE id = ?",
                      (str((json_body() or {}).get("id") or ""),)).fetchone()
    if row is None:
        return fail("game not found", 404)
    mine = {r[0].lower() for r in con.execute("SELECT username FROM game_player WHERE game = ?", (row["id"],))}
    t = datetime.datetime.strptime(row["started_at"], "%Y-%m-%d %H:%M:%S")
    window = datetime.timedelta(minutes=30)
    out = []
    for r in con.execute("""
        SELECT id, started_at, server, map, mode_name, mode, player_count, private, submitted_by, submitter_name,
               ABS(strftime('%s', started_at) - strftime('%s', ?)) AS gap
        FROM game WHERE duplicate_of IS NULL AND id != ? AND started_at BETWEEN ? AND ?
    """, (row["started_at"], row["root"], (t - window).strftime("%Y-%m-%d %H:%M:%S"),
          (t + window).strftime("%Y-%m-%d %H:%M:%S"))):
        theirs = {x[0].lower() for x in con.execute("SELECT username FROM game_player WHERE game = ?", (r["id"],))}
        shared = len(mine & theirs)
        if shared:
            out.append({**dict(r), "shared": shared})
    out.sort(key=lambda x: (-x["shared"], x["gap"]))
    out = out[:15]
    senders = game_submitters(con, [x["id"] for x in out])
    for x in out:
        x["submitters"] = senders.get(x["id"], [])
    return jsonify({"success": True, "games": out}), 200


@app.route("/games/combine", methods=["POST"])
@api_auth_required
def combine_games():
    """
    admins only. body {"id", "with"}: these are the same game, sent by different people. every copy of both becomes
    one game (the copy stored first leads), then copies fill in each other's missed time and are compared again
    """
    if not is_admin(g.user):
        return fail("only admins can combine games", 403)
    data = json_body() or {}
    con = db()
    roots = []
    for key in ("id", "with"):
        r = con.execute("SELECT g.rowid, COALESCE(g.duplicate_of, g.id) AS root FROM game g WHERE g.id = ?",
                        (str(data.get(key) or ""),)).fetchone()
        if r is None:
            return fail("game not found", 404)
        roots.append(con.execute("SELECT rowid, id FROM game WHERE id = ?", (r["root"],)).fetchone())
    if roots[0]["id"] == roots[1]["id"]:
        return fail("those are already the same game")
    lead, other = sorted(roots, key=lambda r: r["rowid"])
    both = [x[0] for x in con.execute("SELECT submitted_by FROM game WHERE id IN (?, ?) OR duplicate_of IN (?, ?)",
                                      (lead["id"], other["id"], lead["id"], other["id"]))]
    twice = sorted({u for u in both if both.count(u) > 1})
    if twice:
        return fail(f"{', '.join(twice)} sent both of these, so they're two different games", 400)
    try:
        con.execute("UPDATE game SET duplicate_of = ?, conflicts = NULL WHERE id = ? OR duplicate_of = ?",
                    (lead["id"], other["id"], other["id"]))
        sync_private(con, lead["id"])
        refresh_conflicts(con, lead["id"])
        con.commit()
    except sqlite3.Error as e:
        con.rollback()
        return fail(f"could not combine the games: {e}", 500)
    admin_log(f"combined game {other['id']} into {lead['id']}")
    return query_game()


@app.route("/games/separate", methods=["POST"])
@api_auth_required
def separate_game():
    """
    admins only. body {"id"}: this copy isn't the same game as the others it was combined with. it becomes a game of
    its own (what other copies filled into it is taken out), and the others stay together
    """
    if not is_admin(g.user):
        return fail("only admins can separate games", 403)
    game_id = str((json_body() or {}).get("id") or "")
    con = db()
    row = con.execute("SELECT duplicate_of FROM game WHERE id = ?", (game_id,)).fetchone()
    if row is None:
        return fail("game not found", 404)
    copies = [r[0] for r in con.execute("SELECT id FROM game WHERE duplicate_of = ? ORDER BY rowid", (game_id,))]
    if row["duplicate_of"] is None and not copies:
        return fail("that game wasn't combined with any other")
    try:
        if copies:  # it led the group: the next copy leads the rest
            con.execute("UPDATE game SET duplicate_of = NULL WHERE id = ?", (copies[0],))
            con.execute("UPDATE game SET duplicate_of = ? WHERE duplicate_of = ?", (copies[0], game_id))
            rest = copies[0]
        else:
            con.execute("UPDATE game SET duplicate_of = NULL WHERE id = ?", (game_id,))
            rest = row["duplicate_of"]
        unfill_copy(con, game_id)
        for gid in [g2 for g2 in (rest, *copies) if g2]:
            if con.execute("SELECT filled_from FROM game WHERE id = ?", (gid,)).fetchone()[0] == game_id:
                unfill_copy(con, gid)  # what this copy had filled into the others
        refresh_conflicts(con, rest)
        refresh_conflicts(con, game_id)
        con.commit()
    except sqlite3.Error as e:
        con.rollback()
        return fail(f"could not separate the game: {e}", 500)
    admin_log(f"separated game {game_id} from {rest}")
    return query_game()


GAME_EDIT_TEXT = ("map", "mode_name", "my_team", "winning_team")
PLAYER_EDIT_COUNTS = ("final_kills", "final_deaths", "kills", "deaths", "beds_broken")
PLAYER_EDIT_FLAGS = ("won", "bed_lost")


@app.route("/games/edit", methods=["POST"])
@api_auth_required
def edit_game():
    """
    admins only, to fix what the mod got wrong. body {"id", "game": {"submitted_by" (an account), "result", "map",
    "mode_name", "my_team", "winning_team"}, "players": [{"username", "team", "final_kills", "final_deaths", "kills", "deaths", "beds_broken",
    "won", "bed_lost", "remove": bool}]}. only the fields sent change; it edits this copy of the game only
    """
    if not is_admin(g.user):
        return fail("only admins can edit games", 403)
    data = json_body() or {}
    game_id = str(data.get("id") or "")
    con = db()
    if con.execute("SELECT 1 FROM game WHERE id = ?", (game_id,)).fetchone() is None:
        return fail("game not found", 404)
    fields = data.get("game") or {}
    lines = data.get("players") or []
    if not isinstance(fields, dict) or not isinstance(lines, list) or not all(isinstance(p, dict) for p in lines):
        return fail("game must be an object and players a list of objects")

    game_set = {}
    if fields.get("submitted_by"):  # whose game this copy is
        owner, error = transfer_target(fields["submitted_by"])
        if error:
            return error
        game_set["submitted_by"] = owner
    private = None
    if "private" in fields:  # the whole game, every copy
        private = int(bool(as_bool(fields["private"])))
    if "result" in fields:
        result = str(fields["result"] or "UNKNOWN").upper()
        if result not in GAME_RESULTS:
            return fail(f"result must be one of {', '.join(GAME_RESULTS)}")
        game_set["result"] = result
    for key in GAME_EDIT_TEXT:
        if key in fields:
            game_set[key] = clamp_str(str(fields[key]).strip(), 64) if fields[key] not in (None, "") else None

    player_sets, removed = [], []
    for p in lines:
        name = str(p.get("username") or "")
        if con.execute("SELECT 1 FROM game_player WHERE game = ? AND username = ?", (game_id, name)).fetchone() is None:
            return fail(f"{name or 'that player'} isn't in this game")
        if as_bool(p.get("remove")):
            removed.append(name)
            continue
        changes = {}
        if "team" in p:
            changes["team"] = clamp_str(str(p["team"]).strip(), 32) if p["team"] not in (None, "") else None
        for key in PLAYER_EDIT_COUNTS:
            if key in p:
                value = as_int(p[key])
                if value is None or not 0 <= value <= 9999:
                    return fail(f"{name}: {key.replace('_', ' ')} must be a whole number from 0 to 9999")
                changes[key] = value
        for key in PLAYER_EDIT_FLAGS:
            if key in p:
                changes[key] = None if p[key] is None else int(bool(as_bool(p[key])))
        if changes:
            player_sets.append((name, changes))

    try:
        for name, changes in player_sets:
            con.execute(f"UPDATE game_player SET {', '.join(f'{k} = ?' for k in changes)} WHERE game = ? AND username = ?",
                        [*changes.values(), game_id, name])
        for name in removed:
            con.execute("DELETE FROM game_player WHERE game = ? AND username = ?", (game_id, name))
        if removed:
            game_set["player_count"] = con.execute("SELECT COUNT(*) FROM game_player WHERE game = ?", (game_id,)).fetchone()[0]
        game_set["edited_by"], game_set["edited_at"] = g.user, now_sql()
        con.execute(f"UPDATE game SET {', '.join(f'{k} = ?' for k in game_set)} WHERE id = ?", [*game_set.values(), game_id])
        if private is not None:
            root = con.execute("SELECT COALESCE(duplicate_of, id) FROM game WHERE id = ?", (game_id,)).fetchone()[0]
            con.execute("UPDATE game SET private = ? WHERE id = ? OR duplicate_of = ?", (private, root, root))
        refresh_conflicts(con, game_id)
        con.commit()
    except sqlite3.Error as e:
        con.rollback()
        return fail(f"could not save the game: {e}", 500)
    admin_log(f"edited game {game_id}: {len(player_sets)} players changed, {len(removed)} removed"
              + ("" if private is None else f", {'private' if private else 'not private'}")
              + (f", game fields {', '.join(k for k in game_set if k not in ('edited_by', 'edited_at', 'player_count'))}" if len(game_set) > 2 else ""))
    return query_game()


def group_info(con, row) -> dict:
    """matching.copy_info for a game and its copies: the lead copy's details and timeline, everyone's players and senders"""
    try:
        data = json.loads(row["data"] or "{}")
    except ValueError:
        data = {}
    group = (row["id"], row["id"])
    return matching.copy_info(
        id=row["id"], started_at=row["started_at"], ended_at=row["ended_at"], server=row["server"], map=row["map"],
        mode=row["mode"], data=data,
        names=[x[0] for x in con.execute("SELECT DISTINCT username FROM game_player WHERE game IN "
                                         "(SELECT id FROM game WHERE id = ? OR duplicate_of = ?)", group)],
        senders=[x[0] for x in con.execute("SELECT DISTINCT submitted_by FROM game WHERE id = ? OR duplicate_of = ?", group)])


def find_same_game(con, me: dict, exclude=None) -> str | None:
    """
    the lead copy of the game this copy (a matching.copy_info) is from, if someone else already sent it: the one
    matching.same_game finds proof for, the strongest when several do. exclude: a game that isn't a match (the copy
    itself, when it's already stored)
    """
    if me["start"] is None:
        return None
    wide = datetime.timedelta(seconds=matching.FAR_WINDOW)
    best = None
    for r in con.execute("""
        SELECT id, started_at, ended_at, server, map, mode, data FROM game
        WHERE duplicate_of IS NULL AND id != ? AND started_at BETWEEN ? AND ?
    """, (exclude or "", (me["start"] - wide).strftime("%Y-%m-%d %H:%M:%S"), (me["start"] + wide).strftime("%Y-%m-%d %H:%M:%S"))):
        same, _, strength = matching.same_game(me, group_info(con, r))
        if same and (best is None or strength > best[0]):
            best = (strength, r["id"])
    return best[1] if best else None


def lead_copy(con, root: str) -> str:
    """
    makes the most complete copy of a game the one everyone's games and lobby stats use: one that saw the end (not
    partial), then the one with the most lines of its own (not filled in from others), then the longest, then the first
    sent. returns its id. doesn't commit
    """
    best = None
    for r in con.execute("SELECT id, partial, duration, data FROM game WHERE id = ? OR duplicate_of = ? ORDER BY rowid",
                         (root, root)):
        try:
            events = [e for e in json.loads(r["data"] or "{}").get("events") or []
                      if isinstance(e, dict) and not e.get("filled_from")]
        except ValueError:
            events = []
        score = (not r["partial"] and any(e.get("type") == "GAME_END" for e in events),
                 sum(1 for e in events if e.get("type") in REPEATABLE_EVENTS), r["duration"] or 0)
        if best is None or score > best[0]:
            best = (score, r["id"])
    if best is None or best[1] == root:
        return root
    lead = best[1]
    con.execute("UPDATE game SET duplicate_of = ?, conflicts = NULL WHERE (id = ? OR duplicate_of = ?) AND id != ?",
                (lead, root, root, lead))
    con.execute("UPDATE game SET duplicate_of = NULL WHERE id = ?", (lead,))
    return lead


def align_clocks(con, game_id: str, root: str) -> None:
    """
    two copies of one game that started far apart (someone's pc clock was off): the copy whose time is more likely
    wrong is moved onto the other's clock, with all the copies that share its time. the right one is the copy that
    arrived within 30 minutes of its end and not before it (sent live), else the one not in the future, else the first.
    doesn't commit
    """
    rows = {r["id"]: r for r in con.execute(
        "SELECT id, started_at, ended_at, received_at, data FROM game WHERE id IN (?, ?)", (game_id, root))}
    a, b = rows.get(root), rows.get(game_id)
    if a is None or b is None or not a["started_at"] or not b["started_at"]:
        return
    for r in (a, b):  # a copy that started late is lined up by its timeline instead (align_late_copy)
        try:
            d = json.loads(r["data"] or "{}")
        except ValueError:
            d = {}
        if matching.joined_late(d) or "aligned_by" in d:
            return
    gap = (datetime.datetime.strptime(a["started_at"], "%Y-%m-%d %H:%M:%S")
           - datetime.datetime.strptime(b["started_at"], "%Y-%m-%d %H:%M:%S")).total_seconds()
    if abs(gap) <= matching.NEAR_WINDOW:  # clocks close enough: nothing to line up
        return

    def trust(r):
        end = r["ended_at"] or r["started_at"]
        if not r["received_at"]:
            return 0
        late = (datetime.datetime.strptime(r["received_at"], "%Y-%m-%d %H:%M:%S")
                - datetime.datetime.strptime(end, "%Y-%m-%d %H:%M:%S")).total_seconds()
        return 2 if -120 <= late <= 30 * 60 else 1 if late >= -120 else 0
    wrong, shift = (b, clock_shift(gap)) if trust(a) >= trust(b) else (a, clock_shift(-gap))
    try:
        data = json.loads(wrong["data"] or "{}")
    except ValueError:
        data = {}
    data["clock_shift"] = data.get("clock_shift", 0) + shift
    con.execute("UPDATE game SET started_at = ?, ended_at = ?, timestamp = ?, data = ? WHERE id = ?",
                (shift_sql(wrong["started_at"], shift), shift_sql(wrong["ended_at"], shift),
                 shift_sql(wrong["ended_at"] or wrong["started_at"], shift), json.dumps(data), wrong["id"]))


def relink_same_games(con) -> None:
    """games stored apart that are the same game sent by several people (matching.same_game finds proof): combined"""
    linked = 0
    for (game_id,) in con.execute("SELECT id FROM game WHERE duplicate_of IS NULL ORDER BY rowid").fetchall():
        row = con.execute("SELECT id, started_at, ended_at, server, map, mode, data, duplicate_of FROM game WHERE id = ?",
                          (game_id,)).fetchone()
        if row is None or row["duplicate_of"] is not None or not row["started_at"]:
            continue  # combined into another game earlier in this pass
        match = find_same_game(con, group_info(con, row), exclude=game_id)
        if match:
            con.execute("UPDATE game SET duplicate_of = ?, conflicts = NULL WHERE id = ? OR duplicate_of = ?",
                        (match, game_id, game_id))
            align_clocks(con, game_id, match)
            refresh_conflicts(con, match)
            linked += 1
    if linked:
        print(f"[startup] linked {linked} games that were the same game sent by several people", flush=True)


def mod_users_who_didnt_send(con, game_id: str) -> list[dict]:
    """players in this game who send games to the site (by the minecraft names their games and tags came from), but
    didn't send this one: their mod probably isn't sharing data"""
    root = con.execute("SELECT COALESCE(duplicate_of, id) FROM game WHERE id = ?", (game_id,)).fetchone()[0]
    senders = {r[0] for r in con.execute("SELECT submitted_by FROM game WHERE id = ? OR duplicate_of = ?", (root, root))}
    # every account that has sent games or tags as a name, the one that did most first
    owners: dict[str, list[str]] = {}
    for name_lc, account, _ in con.execute("""
        SELECT lower(name), who, COUNT(*) AS n FROM (
            SELECT submitted_by AS who, submitter_name AS name FROM game WHERE submitter_name IS NOT NULL
            UNION ALL
            SELECT added_by, added_by_name FROM player WHERE added_by_name IS NOT NULL
        ) JOIN user u ON u.username = who GROUP BY lower(name), who ORDER BY n DESC
    """):
        owners.setdefault(name_lc, []).append(account)
    out = []
    for (name,) in con.execute("SELECT username FROM game_player WHERE game = ? ORDER BY username", (game_id,)):
        accounts = owners.get(name.lower())
        if accounts and not senders & set(accounts):  # whoever plays as that name, they didn't send it
            out.append({"name": name, "user": accounts[0]})
    return out


def none_if_negative(value):
    return None if value is None or value < 0 else value


def opponent(alias: str) -> str:
    """
    sql: a game_player row is someone the copy's sender played against, not the sender or a teammate (anyone else
    when their team or the sender's isn't known). the lobby numbers (FKDR, star, tagged, nicks) count these
    """
    return (f"({alias}.self = 0 AND NOT EXISTS (SELECT 1 FROM game_player m WHERE m.game = {alias}.game AND m.self = 1 "
            f"AND m.team IS NOT NULL AND m.team != '' AND m.team = {alias}.team COLLATE NOCASE))")


def tag_of(alias: str, column: str = "tag") -> str:
    """
    sql for a game_player row's blacklist entry: by uuid, or by name for nicks / entries without a uuid yet.
    two indexed lookups instead of an OR join, which sqlite can only do by scanning the whole player table
    """
    return (f"COALESCE((SELECT p.{column} FROM player p WHERE p.uuid = {alias}.uuid), "
            f"(SELECT p.{column} FROM player p WHERE p.uuid IS NULL AND p.username = {alias}.username))")


def game_submitters(con, game_ids) -> dict[str, list[dict]]:
    """
    everyone who sent each game (all its copies, first sender first), keyed by the ids asked for: a game two people
    ran the mod in is one game with several submitters, each with their own result and team
    """
    ids = list(dict.fromkeys(i for i in game_ids if i))
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    roots = {r[0]: r[1] for r in con.execute(f"SELECT id, COALESCE(duplicate_of, id) FROM game WHERE id IN ({marks})", ids)}
    root_ids = list(set(roots.values()))
    rmarks = ",".join("?" * len(root_ids))
    by_root: dict[str, list[dict]] = {}
    seen: set[tuple[str, str]] = set()
    for r in con.execute(f"""
        SELECT g.id, COALESCE(g.duplicate_of, g.id) AS root, g.submitted_by, g.submitter_name, g.result, g.my_team,
               me.final_kills, me.beds_broken, me.kills, me.deaths, me.final_deaths
        FROM game g LEFT JOIN game_player me ON me.game = g.id AND me.self = 1
        WHERE g.id IN ({rmarks}) OR g.duplicate_of IN ({rmarks}) ORDER BY g.rowid
    """, root_ids + root_ids):
        if (r["root"], r["submitted_by"]) in seen:
            continue  # the same person sent it twice: once is enough
        seen.add((r["root"], r["submitted_by"]))
        by_root.setdefault(r["root"], []).append({"game": r["id"], "user": r["submitted_by"], "name": r["submitter_name"],
                                                  "result": r["result"], "team": r["my_team"],
                                                  "final_kills": r["final_kills"], "beds_broken": r["beds_broken"]})
    return {i: by_root.get(roots[i], []) for i in ids if i in roots}


def account_mc_names(con, account: str | None = None) -> dict[str, list[str]]:
    """website account -> the minecraft names it has sent games or tags as (through its api key), newest first"""
    rows = con.execute(f"""
        SELECT who, name, MAX(at) AS last FROM (
            SELECT submitted_by AS who, submitter_name AS name, timestamp AS at FROM game WHERE submitter_name IS NOT NULL
            UNION ALL
            SELECT added_by, added_by_name, timestamp FROM player WHERE added_by_name IS NOT NULL
        ) {"WHERE who = ?" if account else ""} GROUP BY who, lower(name) ORDER BY last DESC
    """, (account,) if account else ()).fetchall()
    out: dict[str, list[str]] = {}
    for r in rows:
        if r["who"]:
            out.setdefault(r["who"], []).append(r["name"])
    return out


def person_for(con, name) -> str | None:
    """
    the website account a name belongs to: the account itself, or any minecraft name it has submitted games or tags
    as. None when nobody on the site goes by it
    """
    name = str(name or "").strip()
    if not 1 <= len(name) <= 32:
        return None
    row = con.execute("SELECT username FROM user WHERE username = ? COLLATE NOCASE", (name,)).fetchone()
    if row:
        return row[0]
    row = con.execute("""
        SELECT who FROM (
            SELECT submitted_by AS who FROM game WHERE submitter_name = ? COLLATE NOCASE
            UNION ALL
            SELECT added_by FROM player WHERE added_by_name = ? COLLATE NOCASE
        ) JOIN user u ON u.username = who GROUP BY who ORDER BY COUNT(*) DESC LIMIT 1
    """, (name, name)).fetchone()
    return row[0] if row else None


def with_person(args) -> dict:
    """
    searching for someone on the site (their account or any of their minecraft names) means their games, from all
    their minecraft accounts: q becomes the submitter filter. the submitter filter takes a minecraft name the same way
    """
    args = dict(args or {})
    con = db()
    if args.get("submitter"):
        args["submitter"] = person_for(con, args["submitter"]) or args["submitter"]
    elif args.get("q") and not args.get("player"):
        account = person_for(con, args["q"])
        if account:
            args["person_query"] = args.pop("q")
            args["submitter"] = account
    return args


def game_filters(args) -> tuple[str, list]:
    """WHERE clause (on game g) for the filters shared by /games/search, /summary, /breakdown, /trend and /players"""
    args = with_person(args)
    where, params = [], []
    if not as_bool(args.get("include_duplicates")):
        # one person's games: their own copy of each (a game a teammate sent first still counts for them);
        # everyone's: each real game once
        where.append(own_copy() if args.get("submitter") else "g.duplicate_of IS NULL")
    if as_bool(args.get("complete_only")):
        where.append("g.player_count > 1")
    if not as_bool(args.get("private")):  # private games only show when asked for
        where.append("g.private = 0")
    if as_bool(args.get("conflicts")):  # several people sent it and their copies disagree
        where.append("(SELECT r.conflicts FROM game r WHERE r.id = COALESCE(g.duplicate_of, g.id)) > 0")
    for field, column in (("mode", "g.mode_name"), ("map", "g.map"), ("submitter", "g.submitted_by"),
                          ("server", "g.server")):
        value = args.get(field)
        if value:
            # mode accepts the friendly name ("Doubles") or hypixel's code ("BEDWARS_EIGHT_TWO")
            if field == "mode":
                where.append("(g.mode_name = ? COLLATE NOCASE OR g.mode = ? COLLATE NOCASE)")
                params += [value, value]
            else:
                where.append(f"{column} = ? COLLATE NOCASE")
                params.append(value)
    # day of the week / time of day, in the viewer's time zone ("tz") like the Maps & modes groups
    weekday, block = str(args.get("weekday") or "").strip().title(), str(args.get("time_of_day") or "").strip().lower()
    if weekday in WEEKDAYS or block in TIME_BLOCKS:
        local = f"datetime(COALESCE(g.started_at, g.timestamp), '{int(tz_offset(args).total_seconds() // 60):+d} minutes')"
        if weekday in WEEKDAYS:
            where.append(f"CAST(strftime('%w', {local}) AS INTEGER) = ?")
            params.append((WEEKDAYS.index(weekday) + 1) % 7)  # sqlite's %w counts from sunday
        if block in TIME_BLOCKS:
            where.append(f"CAST(strftime('%H', {local}) AS INTEGER) / 3 = ?")
            params.append(TIME_BLOCKS.index(block))
    if str(args.get("result") or "").upper() in GAME_RESULTS:
        where.append("g.result = ?")
        params.append(args["result"].upper())
    for field, op in (("since", ">="), ("until", "<")):
        value = str(args.get(field) or "").strip()
        if not value:
            continue
        try:
            if len(value) == 10:  # a date: until is inclusive
                day = datetime.date.fromisoformat(value) + datetime.timedelta(days=field == "until")
                bound = day.isoformat() + " 00:00:00"
            else:  # an exact time: until is exclusive
                bound = parse_time(as_int(value) if value.isdigit() else value)
        except (ValueError, TypeError, OverflowError, OSError):
            continue
        where.append(f"g.timestamp {op} ?")
        params.append(bound)
    player = (args.get("player") or "").strip()
    if player:
        if is_uuid(player):
            where.append("EXISTS (SELECT 1 FROM game_player x WHERE x.game = g.id AND x.uuid = ?)")
            params.append(normalize_uuid(player))
        else:
            where.append("EXISTS (SELECT 1 FROM game_player x WHERE x.game = g.id AND x.username = ?)")
            params.append(player)
    if as_bool(args.get("flagged")):
        where.append(f"EXISTS (SELECT 1 FROM game_player x WHERE x.game = g.id AND {opponent('x')} AND {tag_of('x')} IS NOT NULL)")
    q = (args.get("q") or "").strip()
    if q:
        like = f"%{q}%"
        where.append("""(g.map LIKE ? OR g.mode_name LIKE ? OR g.server LIKE ? OR g.submitted_by LIKE ?
                         OR EXISTS (SELECT 1 FROM game_player x WHERE x.game = g.id AND x.username LIKE ?))""")
        params += [like, like, like, like, like]
    return ("WHERE " + " AND ".join(where)) if where else "", params


GAME_SORTS = {
    "time": "COALESCE(g.started_at, g.timestamp)", "duration": "g.duration", "map": "g.map", "mode": "g.mode_name",
    "players": "g.player_count", "submitter": "g.submitted_by", "result": "g.result", "server": "g.server",
    "finals": "self_final_kills", "beds": "self_beds", "flagged": "flagged_count", "tagged": "tagged_count",
}

GAME_LIST_SQL = f"""
    SELECT g.id, g.timestamp, g.started_at, g.ended_at, g.duration, g.server, g.mode, g.mode_name, g.map, g.result,
           g.end_reason, g.my_team, g.winning_team, g.player_count, g.submitted_by, g.submitter_name,
           g.duplicate_of, g.replay_command, g.private,
           me.final_kills AS self_final_kills, me.final_deaths AS self_final_deaths, me.kills AS self_kills,
           me.deaths AS self_deaths, me.beds_broken AS self_beds, me.bed_lost AS self_bed_lost,
           (SELECT r.conflicts FROM game r WHERE r.id = COALESCE(g.duplicate_of, g.id)) AS copy_conflicts,
           (SELECT COUNT(*) FROM game_player x
             WHERE x.game = g.id AND {opponent('x')} AND {tag_of('x')} IS NOT NULL) AS flagged_count,
           (SELECT COUNT(*) FROM game_player x WHERE x.game = g.id AND {opponent('x')}
              AND (COALESCE(x.tags, '[]') != '[]' OR {tag_of('x')} IS NOT NULL)) AS tagged_count
    FROM game g LEFT JOIN game_player me ON me.game = g.id AND me.self = 1
"""


@app.route("/games/search", methods=["POST"])
@api_auth_required
def search_games():
    """
    filters: q, mode, map, server, submitter, player (name or uuid), result, since, until (YYYY-MM-DD),
             flagged=1 (a blacklisted player was in it), complete_only=1, include_duplicates=1
    sort: time | duration | map | mode | players | submitter | result | server | finals | flagged, order: asc | desc
    paging: page (from 1), limit (max 200)
    all in the json body, e.g. {"mode": "Doubles", "player": "Leyt", "sort": "finals", "order": "desc", "page": 1}
    """
    args = body_args()
    where, params = game_filters(args)
    sort = GAME_SORTS.get(args.get("sort", "time"), "g.timestamp")
    order = "ASC" if args.get("order", "desc").lower() == "asc" else "DESC"
    limit = min(max(as_int(args.get("limit")) or 50, 1), 200)
    page = max(as_int(args.get("page")) or 1, 1)

    con = db()
    total = con.execute(f"SELECT COUNT(*) FROM game g {where}", params).fetchone()[0]
    rows = con.execute(f"{GAME_LIST_SQL} {where} ORDER BY {sort} {order}, g.timestamp DESC LIMIT ? OFFSET ?",
                       params + [limit, (page - 1) * limit]).fetchall()
    games_out = [dict(r) for r in rows]
    senders = game_submitters(con, [x["id"] for x in games_out])
    for x in games_out:
        x["submitters"] = senders.get(x["id"], [])

    # with a player filter, include that player's line for each game
    player = (args.get("player") or "").strip()
    if player and games_out:
        ids = [x["id"] for x in games_out]
        col = "uuid" if is_uuid(player) else "username"
        marks = ",".join("?" * len(ids))
        lines = {r["game"]: dict(r) for r in con.execute(f"""
            SELECT game, username, uuid, nick, main_uuid, main_name, main_method, main_confirmed, team, final_kills, final_deaths, kills, deaths,
                   beds_broken, won, bed_lost
            FROM game_player WHERE {col} = ? AND game IN ({marks})
        """, [normalize_uuid(player) if col == "uuid" else player] + ids)}
        attach_mains(list(lines.values()))
        for x in games_out:
            x["player"] = lines.get(x["id"])

    # searched for someone on the site: say whose games these are and which minecraft accounts they came from
    person = None
    resolved = with_person(args)
    if resolved.get("person_query"):
        account = resolved["submitter"]
        person = {"user": account, "query": resolved["person_query"], "names": account_mc_names(con, account).get(account, [])}
    return jsonify({"success": True, "games": games_out, "total": total, "page": page, "limit": limit,
                    "person": person}), 200


@app.route("/games/query", methods=["POST"])
@api_auth_required
def query_game():
    """body {"id": game id}"""
    game_id = str((json_body() or {}).get("id") or "")
    con = db()
    row = con.execute("SELECT * FROM game WHERE id = ?", (game_id,)).fetchone()
    if row is None:
        return fail("game not found", 404)
    game = dict(row)
    extra = json.loads(game.pop("data") or "{}")
    game["events"] = extra.get("events", [])
    game["result_was"] = extra.get("result_was")  # the sender's result before the copies settled who won
    game["clock_shift"] = extra.get("clock_shift")  # seconds the sender's times were moved: their pc clock was off
    game["recounted"] = extra.get("recounted")  # "doubled" / "impossible": counts rebuilt from the timeline

    # include blacklist tags and latest stats for anyone in the game
    game["players"] = []
    for p in con.execute(f"""
        SELECT gp.*, {tag_of('gp')} AS tag, {tag_of('gp', 'notes')} AS notes, {tag_of('gp', 'added_by')} AS tag_added_by,
               {tag_of('gp', 'added_by_name')} AS tag_added_by_name
        FROM game_player gp
        WHERE gp.game = ?
        ORDER BY gp.team, gp.username
    """, (game_id,)):
        p = dict(p)
        p.pop("game")
        p["tags"] = json.loads(p["tags"]) if p["tags"] else []
        for b in ("nick", "self", "won", "bed_lost"):
            p[b] = None if p[b] is None else bool(p[b])
        game["players"].append(p)
    attach_mains(game["players"])
    game["duplicates"] = [r[0] for r in con.execute("SELECT id FROM game WHERE duplicate_of = ?", (game_id,))]
    game["submitters"] = game_submitters(con, [game_id]).get(game_id, [])
    game["copies_compared"] = game_conflicts(con, game_id)  # null when one person sent it
    game["not_sent_by"] = mod_users_who_didnt_send(con, game_id)
    return jsonify(game), 200


@app.route("/games/person", methods=["POST"])
@api_auth_required
def game_person():
    """body {"q"}: the website user that name is (their account or one of their minecraft names) and all the
    minecraft names they've sent games / tags as, or null"""
    con = db()
    account = person_for(con, (json_body() or {}).get("q"))
    if not account:
        return jsonify({"success": True, "person": None}), 200
    return jsonify({"success": True, "person": {"user": account, "names": account_mc_names(con, account).get(account, [])}}), 200


@app.route("/games/filters", methods=["POST"])
@api_auth_required
def game_filter_options():
    """values for the filter dropdowns"""
    con = db()

    def distinct(column):
        return [r[0] for r in con.execute(
            f"SELECT {column}, COUNT(*) c FROM game WHERE {column} IS NOT NULL AND duplicate_of IS NULL "
            f"GROUP BY {column} ORDER BY c DESC LIMIT 200")]
    players = [r[0] for r in con.execute(
        "SELECT gp.username, COUNT(*) c FROM game_player gp JOIN game g ON g.id = gp.game "
        "WHERE g.duplicate_of IS NULL GROUP BY gp.username ORDER BY c DESC LIMIT 2000")]
    return jsonify({"success": True, "modes": distinct("mode_name"), "maps": sorted(distinct("map")),
                    "submitters": distinct("submitted_by"), "players": players}), 200


# ---------------------------------------------------------------- game summaries (same math as the mod's GameSummary)

FKDR_CAP = 20  # one cheater's FKDR would drown out a lobby's average
ROLLING = 10  # games averaged into each point of a per-game trend
TIME_BLOCKS = ["12am-3am", "3am-6am", "6am-9am", "9am-12pm", "12pm-3pm", "3pm-6pm", "6pm-9pm", "9pm-12am"]
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def subject_rows(args: dict) -> list[dict]:
    """
    one row per game for whoever the numbers are about, oldest first, with their lobby (everyone not on their team):
    - "player" set: that player, in every game they were seen in (anyone's submissions)
    - otherwise: each submitter in their own games (everyone's own stats together, or one user's with "submitter")
    games with only one player recorded are left out, like in the mod
    """
    where, params = game_filters(args)
    player = (args.get("player") or "").strip()
    if player:
        subject, subject_params = ("s.uuid = ?", [normalize_uuid(player)]) if is_uuid(player) else ("s.username = ?", [player])
    else:
        subject, subject_params = "s.self = 1", []
    where = (where + " AND" if where else "WHERE") + " g.player_count > 1"
    rows = db().execute(f"""
        SELECT g.id, g.started_at, g.duration, g.map, g.mode_name, g.mode, g.result, g.submitted_by,
               s.self, s.won, s.team, s.final_kills, s.final_deaths, s.kills, s.deaths, s.beds_broken, s.bed_lost,
               COUNT(o.username) AS others, SUM(o.nick) AS nicks, SUM(o.times_met_before > 0) AS seen,
               SUM(CASE WHEN o.nick = 0 AND o.fkdr >= 0 THEN MIN(o.fkdr, {FKDR_CAP}) END) AS fkdr_sum,
               SUM(o.nick = 0 AND o.fkdr >= 0) AS fkdr_n,
               SUM(CASE WHEN o.nick = 0 AND o.star >= 0 THEN o.star END) AS star_sum,
               SUM(o.nick = 0 AND o.star >= 0) AS star_n,
               SUM(COALESCE(o.tags, '[]') != '[]' OR {tag_of('o')} IS NOT NULL) AS tagged
        FROM game g
        JOIN game_player s ON s.game = g.id AND {subject}
        LEFT JOIN game_player o ON o.game = g.id AND o.username != s.username
             AND (o.team IS NULL OR s.team IS NULL OR o.team != s.team)
        {where}
        GROUP BY g.id, s.username
        ORDER BY g.started_at
    """, subject_params + params).fetchall()
    return [dict(r) for r in rows]


def outcome(r: dict) -> str:
    """win / loss / left (a submitter leaving early, counted as a loss like the mod does) / unknown"""
    if r["self"]:
        return {"WIN": "win", "LOSS": "loss"}.get(r["result"], "left")
    return {1: "win", 0: "loss"}.get(r["won"], "unknown")


def summarize(rows: list[dict]) -> dict:
    s = dict.fromkeys((
        "games", "wins", "losses", "left_early", "unknown", "final_kills", "final_deaths", "kills", "deaths",
        "beds_broken", "beds_lost", "bed_known", "clutch_wins", "timed_seconds", "timed_games", "played_seconds",
        "lobby_games", "lobby_wins", "lobby_players", "tagged_players", "games_with_tagged", "wins_with_tagged",
        "nicks", "seen_before", "opp_fkdr_n", "opp_star_n"), 0)
    s["opp_fkdr_sum"] = s["opp_star_sum"] = 0.0
    for r in rows:
        result = outcome(r)
        won = result == "win"
        s["games"] += 1
        if won:
            s["wins"] += 1
        elif result in ("loss", "left"):
            s["losses"] += 1
            s["left_early"] += result == "left"
        else:
            s["unknown"] += 1
        if r["duration"] and r["duration"] > 0:
            s["played_seconds"] += r["duration"]
            if result in ("win", "loss"):
                s["timed_seconds"] += r["duration"]
                s["timed_games"] += 1
        for k in ("final_kills", "final_deaths", "kills", "deaths", "beds_broken"):
            s[k] += r[k] or 0
        if r["bed_lost"] is not None:
            s["bed_known"] += 1
            if r["bed_lost"]:
                s["beds_lost"] += 1
                s["clutch_wins"] += won
        if r["others"]:
            s["lobby_games"] += 1
            s["lobby_wins"] += won
            s["lobby_players"] += r["others"]
            s["nicks"] += r["nicks"] or 0
            s["seen_before"] += r["seen"] or 0
            s["tagged_players"] += r["tagged"] or 0
            if r["tagged"]:
                s["games_with_tagged"] += 1
                s["wins_with_tagged"] += won
            s["opp_fkdr_sum"] += r["fkdr_sum"] or 0
            s["opp_fkdr_n"] += r["fkdr_n"] or 0
            s["opp_star_sum"] += r["star_sum"] or 0
            s["opp_star_n"] += r["star_n"] or 0

    def pct(a, b):
        return round(100 * a / b, 1) if b else None

    def per(v, n):
        return round(v / n, 2) if n else None

    n, decided, lobbies = s["games"], s["wins"] + s["losses"], s["lobby_games"]
    clean = lobbies - s["games_with_tagged"]
    s.update(
        win_rate=pct(s["wins"], decided), fkdr=ratio(s["final_kills"], s["final_deaths"]) if n else None,
        wlr=ratio(s["wins"], s["losses"]) if decided else None, kdr=ratio(s["kills"], s["deaths"]) if n else None,
        bblr=ratio(s["beds_broken"], s["beds_lost"]) if s["bed_known"] else None,
        finals_pg=per(s["final_kills"], n), final_deaths_pg=per(s["final_deaths"], n), kills_pg=per(s["kills"], n),
        deaths_pg=per(s["deaths"], n), beds_pg=per(s["beds_broken"], n),
        bed_lost_rate=pct(s["beds_lost"], s["bed_known"]), clutch_rate=pct(s["clutch_wins"], s["beds_lost"]),
        avg_seconds=round(s["timed_seconds"] / s["timed_games"]) if s["timed_games"] else None,
        opp_fkdr=per(s["opp_fkdr_sum"], s["opp_fkdr_n"]), opp_star=per(s["opp_star_sum"], s["opp_star_n"]),
        tagged_rate=pct(s["games_with_tagged"], lobbies), tagged_pg=per(s["tagged_players"], lobbies),
        nicks_pg=per(s["nicks"], lobbies), seen_pg=per(s["seen_before"], lobbies),
        wr_tagged=pct(s["wins_with_tagged"], s["games_with_tagged"]),
        wr_clean=pct(s["lobby_wins"] - s["wins_with_tagged"], clean),
    )
    for k in ("opp_fkdr_sum", "opp_star_sum", "opp_fkdr_n", "opp_star_n"):
        del s[k]
    return s


def tz_offset(args: dict) -> datetime.timedelta:
    """the viewer's utc offset in minutes ("tz", e.g. -300 for EST), so days and hours are local like in the mod"""
    minutes = as_int(args.get("tz")) or 0
    return datetime.timedelta(minutes=max(-840, min(840, minutes)))


def local_start(r: dict, tz: datetime.timedelta) -> datetime.datetime:
    return datetime.datetime.strptime(r["started_at"], "%Y-%m-%d %H:%M:%S") + tz


GROUPS = {
    "map": lambda r, tz: r["map"] or "Unknown map",
    "mode": lambda r, tz: r["mode_name"] or r["mode"] or "Unknown mode",
    "time": lambda r, tz: TIME_BLOCKS[local_start(r, tz).hour // 3],
    "day": lambda r, tz: WEEKDAYS[local_start(r, tz).weekday()],
    "lobby": lambda r, tz: "Tagged player in lobby" if r["tagged"] else "No tagged players",
    "user": lambda r, tz: r["submitted_by"] or "?",
}


def subject_label(args: dict) -> str:
    args = with_person(args)
    player = (args.get("player") or "").strip()
    if player:
        if is_uuid(player):  # show their name, not the uuid the page filtered by
            row = db().execute("SELECT username FROM player_stats WHERE uuid = ?", (normalize_uuid(player),)).fetchone()                 or db().execute("SELECT username FROM game_player WHERE uuid = ? ORDER BY rowid DESC LIMIT 1",
                                (normalize_uuid(player),)).fetchone()
            if row:
                return f"player:{row[0]}"
        return f"player:{player}"
    if args.get("submitter"):
        return f"user:{args['submitter']}"
    return "everyone"


@app.route("/games/summary", methods=["POST"])
@api_auth_required
def games_summary():
    """
    totals, ratios, per-game averages and lobby stats for the games matching the /games/search filters
    whose numbers: everyone's own (default), one website user's ("submitter"), or any player's ("player")
    """
    args = body_args()
    rows = subject_rows(args)
    return jsonify({"success": True, "subject": subject_label(args), "summary": summarize(rows),
                    "first": rows[0]["started_at"] if rows else None,
                    "last": rows[-1]["started_at"] if rows else None}), 200


@app.route("/games/overview", methods=["POST"])
@api_auth_required
def games_overview():
    """
    stats about the games themselves (whole lobbies, not anyone's own numbers) for the /games/search filters:
    how many, how long, most played maps / modes / times, players, tagged players and nicks per game, the average
    lobby FKDR and star (the submitter's opponents, FKDR capped like the summary), finals / beds / kills per game
    """
    args = body_args()
    where, params = game_filters(args)
    rows = [dict(r) for r in db().execute(f"""
        SELECT g.id, g.started_at, g.duration, g.result, g.map, g.mode_name, g.mode, g.submitted_by,
               COUNT(x.username) AS players, SUM(x.nick AND {opponent('x')}) AS nicks,
               SUM(CASE WHEN {opponent('x')} AND x.nick = 0 AND x.fkdr >= 0 THEN MIN(x.fkdr, {FKDR_CAP}) END) AS fkdr_sum,
               SUM({opponent('x')} AND x.nick = 0 AND x.fkdr >= 0) AS fkdr_n,
               SUM(CASE WHEN {opponent('x')} AND x.nick = 0 AND x.star >= 0 THEN x.star END) AS star_sum,
               SUM({opponent('x')} AND x.nick = 0 AND x.star >= 0) AS star_n,
               SUM({opponent('x')} AND (COALESCE(x.tags, '[]') != '[]' OR {tag_of('x')} IS NOT NULL)) AS tagged,
               SUM({opponent('x')} AND {tag_of('x')} IS NOT NULL) AS blacklisted,
               SUM(x.final_kills) AS finals, SUM(x.beds_broken) AS beds, SUM(x.kills) AS kills
        FROM game g LEFT JOIN game_player x ON x.game = g.id
        {where}
        GROUP BY g.id ORDER BY g.started_at
    """, params)]
    games = len(rows)
    tz = tz_offset(args)

    def top(key, limit=5):
        counts: dict[str, int] = {}
        for r in rows:
            k = key(r)
            counts[k] = counts.get(k, 0) + 1
        return [{"key": k, "games": c} for k, c in sorted(counts.items(), key=lambda kv: -kv[1])[:limit]]

    def total(col):
        return sum(r[col] or 0 for r in rows)

    def per_game(col):
        return round(total(col) / games, 2) if games else None

    timed = [r["duration"] for r in rows if r["duration"] and r["duration"] > 0 and r["result"] in ("WIN", "LOSS")]
    days = None
    if games:
        first_day = local_start(rows[0], tz).date()
        days = (local_start(rows[-1], tz).date() - first_day).days + 1
    fkdr_n, star_n = total("fkdr_n"), total("star_n")
    return jsonify({
        "success": True, "games": games,
        "first": rows[0]["started_at"] if rows else None, "last": rows[-1]["started_at"] if rows else None,
        "users": len({r["submitted_by"] for r in rows}),
        "days": days, "games_per_day": round(games / days, 2) if days else None,
        "avg_seconds": round(sum(timed) / len(timed)) if timed else None,
        "played_seconds": sum(r["duration"] or 0 for r in rows if (r["duration"] or 0) > 0),
        "maps": top(lambda r: GROUPS["map"](r, tz)),
        "modes": top(lambda r: GROUPS["mode"](r, tz)),
        "times": top(lambda r: GROUPS["time"](r, tz), 3),
        "days_of_week": top(lambda r: GROUPS["day"](r, tz), 3),
        "players_pg": per_game("players"),
        "tagged_pg": per_game("tagged"), "blacklisted_pg": per_game("blacklisted"), "nicks_pg": per_game("nicks"),
        "games_with_tagged": sum(1 for r in rows if r["tagged"]),
        "games_with_blacklisted": sum(1 for r in rows if r["blacklisted"]),
        "lobby_fkdr": round(total("fkdr_sum") / fkdr_n, 2) if fkdr_n else None,
        "lobby_star": round(total("star_sum") / star_n) if star_n else None,
        "finals_pg": per_game("finals"), "beds_pg": per_game("beds"), "kills_pg": per_game("kills"),
    }), 200


@app.route("/games/breakdown", methods=["POST"])
@api_auth_required
def games_breakdown():
    """the summary split by "group": map | mode | time (of day) | day (of week) | lobby (tagged or not) | user"""
    args = body_args()
    group = args.get("group", "map")
    if group not in GROUPS:
        return fail(f"group must be one of {', '.join(GROUPS)}")
    tz, key = tz_offset(args), GROUPS[group]
    rows = subject_rows(args)
    buckets: dict[str, list] = {}
    for r in rows:
        buckets.setdefault(key(r, tz), []).append(r)
    out = [{"key": k, **summarize(v)} for k, v in buckets.items()]
    order = TIME_BLOCKS if group == "time" else WEEKDAYS if group == "day" else None
    if order:
        out.sort(key=lambda x: order.index(x["key"]))
    else:
        out.sort(key=lambda x: (-x["games"], x["key"].lower()))
    return jsonify({"success": True, "group": group, "subject": subject_label(args), "all": summarize(rows),
                    "rows": out}), 200


def bucket_start(dt: datetime.datetime, bucket: str) -> datetime.datetime:
    day = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    if bucket == "week":
        return day - datetime.timedelta(days=day.weekday())  # monday
    if bucket == "month":
        return day.replace(day=1)
    return day


def bucket_end(start: datetime.datetime, bucket: str) -> datetime.datetime:
    if bucket == "month":
        return (start.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
    return start + datetime.timedelta(days=7 if bucket == "week" else 1)


@app.route("/games/trend", methods=["POST"])
@api_auth_required
def games_trend():
    """
    points over time for the trend graph, "bucket": game (rolling average of the last 10) | day | week | month
    each point has the full summary, so any stat can be graphed; "average" is the whole range
    times are local to "tz" (utc offset in minutes); start / end are utc so a point can be opened as a date filter
    """
    args = body_args()
    bucket = args.get("bucket", "day")
    if bucket not in ("game", "day", "week", "month"):
        return fail("bucket must be game, day, week or month")
    tz = tz_offset(args)
    rows = subject_rows(args)
    points = []
    if bucket == "game":
        for i, r in enumerate(rows):
            window = rows[max(0, i - ROLLING + 1):i + 1]
            local = local_start(r, tz)
            points.append({"label": local.strftime("%b %d %H:%M"), "start": r["started_at"], "end": None,
                           "game": r["id"], "count": 1, **summarize(window)})
    else:
        groups: dict[datetime.datetime, list] = {}
        for r in rows:
            groups.setdefault(bucket_start(local_start(r, tz), bucket), []).append(r)
        fmt = {"day": "%b %d", "week": "Week of %b %d", "month": "%b %Y"}[bucket]
        for start in sorted(groups):
            in_bucket = groups[start]
            points.append({
                "label": start.strftime(fmt), "start": (start - tz).strftime("%Y-%m-%d %H:%M:%S"),
                "end": (bucket_end(start, bucket) - tz).strftime("%Y-%m-%d %H:%M:%S"),
                "game": in_bucket[-1]["id"], "count": len(in_bucket), **summarize(in_bucket)})
    return jsonify({"success": True, "bucket": bucket, "subject": subject_label(args),
                    "average": summarize(rows), "points": points}), 200


# one row per person met: a nick gets a new random uuid every game, so nicks are counted by their nick name
PLAYER_KEY = "CASE WHEN x.nick THEN 'nick:' || lower(x.username) ELSE COALESCE(x.uuid, lower(x.username)) END"


@app.route("/games/players", methods=["POST"])
@api_auth_required
def games_players():
    """players met most often, and blacklisted players met, in the games matching the filters"""
    args = body_args()
    where, params = game_filters(args)
    con = db()
    top_players = [dict(r) for r in con.execute(f"""
        SELECT x.username, x.uuid, MAX(x.nick) AS nick, COUNT(*) AS games, SUM(x.final_kills) AS final_kills,
               SUM(x.beds_broken) AS beds_broken, SUM(x.won = 1) AS wins, SUM(x.won = 0) AS losses,
               MAX(x.star) AS star, MAX(x.fkdr) AS fkdr, {tag_of('x')} AS tag, MAX(g.timestamp) AS last_seen
        FROM game g JOIN game_player x ON x.game = g.id AND x.self = 0 {where}
        GROUP BY {PLAYER_KEY} ORDER BY games DESC, final_kills DESC LIMIT 25
    """, params)]
    flagged_players = [dict(r) for r in con.execute(f"""
        SELECT x.username, x.uuid, MAX(x.nick) AS nick, {tag_of('x')} AS tag, COUNT(*) AS games,
               SUM(x.final_kills) AS final_kills, SUM(x.won = 1) AS wins, SUM(x.won = 0) AS losses,
               MAX(x.star) AS star, MAX(x.fkdr) AS fkdr, MAX(g.timestamp) AS last_seen
        FROM game g JOIN game_player x ON x.game = g.id AND {opponent('x')} {where}
        GROUP BY {PLAYER_KEY} HAVING tag IS NOT NULL ORDER BY games DESC LIMIT 25
    """, params)]
    attach_mains(top_players + flagged_players)
    return jsonify({"success": True, "top_players": top_players, "flagged_players": flagged_players}), 200


# ---------------------------------------------------------------- mod releases (update check + download)

VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,31}$")
MAX_MOD_SIZE = 64 * 1024 * 1024


def release_dict(row) -> dict | None:
    if row is None:
        return None
    return {"version": row["version"], "filename": row["filename"], "sha256": row["sha256"], "size": row["size"],
            "notes": row["notes"], "uploaded_by": row["uploaded_by"], "uploaded_at": row["uploaded_at"],
            "current": bool(row["current"])}


def current_release():
    return db().execute("SELECT * FROM mod_release WHERE current = 1").fetchone()


def release_path(filename: str) -> str:
    return os.path.join(MOD_FILES_DIR, filename)


@app.route("/download", methods=["GET"])
@login_required
def download_page():
    releases = [release_dict(r) for r in db().execute("SELECT * FROM mod_release ORDER BY uploaded_at DESC")]
    return render_template("download.html", active_page="download", has_api_key=has_api_key(g.user),
                           current=release_dict(current_release()), releases=releases, is_admin=can_release_mod(g.user),
                           super_admin=SUPER_ADMIN)


@app.route("/mod/version", methods=["POST"])
@api_auth_required
def mod_version():
    """the current mod version, for the mod's update check: {"version": null} until one is uploaded"""
    out = release_dict(current_release()) or {"version": None}
    out.pop("current", None)
    if out["version"]:
        out["download"] = url_for("mod_download")
    return jsonify({"success": True, **out}), 200


@app.route("/mod/releases", methods=["POST"])
@api_auth_required
def mod_releases():
    rows = db().execute("SELECT * FROM mod_release ORDER BY uploaded_at DESC").fetchall()
    return jsonify({"success": True, "releases": [release_dict(r) for r in rows]}), 200


@app.route("/mod/download", methods=["GET"])
@api_auth_required
def mod_download():
    """the current version's jar (website session or api-key header)"""
    row = current_release()
    if row is None or not os.path.isfile(release_path(row["filename"])):
        return fail("no mod version has been uploaded yet", 404)
    return send_file(os.path.abspath(release_path(row["filename"])), as_attachment=True,
                     download_name=row["filename"], mimetype="application/java-archive")


@app.route("/mod/upload", methods=["POST"])
@api_auth_required
def mod_upload():
    """super admin: multipart form with file (.jar), version, notes, current ("1" makes it the current version)"""
    if not can_release_mod(g.user):
        return fail("only the super admin can upload mod versions", 403)
    request.max_content_length = MAX_MOD_SIZE + 64 * 1024  # bigger than the api's usual limit
    version = (request.form.get("version") or "").strip()
    if not VERSION_RE.match(version):
        return fail("version must be 1-32 letters, numbers, dots or dashes, like 1.4.0")
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return fail("choose the mod's .jar file")
    if not upload.filename.lower().endswith(".jar"):
        return fail("the mod file must be a .jar")
    data = upload.read()
    if not data.startswith(b"PK"):
        return fail("that file isn't a valid .jar (not a zip archive)")
    con = db()
    if con.execute("SELECT 1 FROM mod_release WHERE version = ?", (version,)).fetchone():
        return fail(f"version {version} already exists; delete it first to replace the file", 409)

    filename = f"antisniper-{version}.jar"
    os.makedirs(MOD_FILES_DIR, exist_ok=True)
    tmp = release_path(filename + ".part")
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, release_path(filename))

    make_current = as_bool(request.form.get("current")) or current_release() is None
    if make_current:
        con.execute("UPDATE mod_release SET current = 0")
    con.execute("""
        INSERT INTO mod_release (version, filename, sha256, size, notes, uploaded_by, uploaded_at, current)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (version, filename, sha256(data).hexdigest(), len(data), clamp_str(request.form.get("notes"), 2000),
          g.user, now_sql(), int(make_current)))
    con.commit()
    return jsonify({"success": True, "message": f"uploaded {version}" + (" (now current)" if make_current else ""),
                    "release": release_dict(con.execute("SELECT * FROM mod_release WHERE version = ?",
                                                        (version,)).fetchone())}), 200


@app.route("/mod/set-current", methods=["POST"])
@api_auth_required
def mod_set_current():
    """super admin: {"version"} becomes the version the mod's update check and the download page offer"""
    if not can_release_mod(g.user):
        return fail("only the super admin can change the current version", 403)
    version = (json_body() or {}).get("version")
    con = db()
    if not isinstance(version, str) or not con.execute("SELECT 1 FROM mod_release WHERE version = ?", (version,)).fetchone():
        return fail("no such version", 404)
    con.execute("UPDATE mod_release SET current = (version = ?)", (version,))
    con.commit()
    return jsonify({"success": True, "message": f"{version} is now the current version"}), 200


@app.route("/mod/delete", methods=["POST"])
@api_auth_required
def mod_delete():
    """super admin: {"version"} removes an old version and its file (not the current one)"""
    if not can_release_mod(g.user):
        return fail("only the super admin can delete mod versions", 403)
    version = (json_body() or {}).get("version")
    con = db()
    row = con.execute("SELECT * FROM mod_release WHERE version = ?", (version,)).fetchone() if isinstance(version, str) else None
    if row is None:
        return fail("no such version", 404)
    if row["current"]:
        return fail("that's the current version; make another one current first")
    con.execute("DELETE FROM mod_release WHERE version = ?", (version,))
    con.commit()
    message = f"deleted {version}"
    try:
        os.remove(release_path(row["filename"]))
    except FileNotFoundError:
        pass
    except OSError as e:  # windows: someone is still downloading it
        app.logger.warning("could not remove %s: %s", row["filename"], e)
        message += f" (its file is in use, remove {row['filename']} from {MOD_FILES_DIR} later)"
    return jsonify({"success": True, "message": message}), 200


# ---------------------------------------------------------------- db setup / migrations

def columns(con, table: str) -> list[str]:
    return [c[1] for c in con.execute(f"PRAGMA table_info({table})")]


def table_exists(con, table: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is not None


def move_aside(con, table: str) -> None:
    """an old version of a table: dropped if empty, otherwise renamed to <table>_legacy so nothing is lost"""
    if not table_exists(con, table):
        return
    if con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0:
        con.execute(f"DROP TABLE {table}")
        return
    name = f"{table}_legacy"
    n = 1
    while table_exists(con, name):
        n += 1
        name = f"{table}_legacy{n}"
    con.execute(f"ALTER TABLE {table} RENAME TO {name}")


class startup_lock:
    """
    one process at a time sets up the database: with several workers (gunicorn) each one imports the app and would run
    the one-time migrations at once, and the second one fails with "database is locked". the others wait here, then
    find them done. a lock file beside the database, released when the process ends, even if it crashes
    """
    def __init__(self, path: str):
        self.path = os.path.abspath(path) + ".startup-lock"

    def __enter__(self):
        self.file = open(self.path, "a+")
        try:
            import fcntl
            fcntl.flock(self.file, fcntl.LOCK_EX)
        except ImportError:  # windows (local testing): one process anyway
            pass
        return self

    def __exit__(self, *exc):
        self.file.close()  # releases the lock


def init_db(path: str = DB_PATH) -> None:
    with startup_lock(path):
        _init_db(path)


def _init_db(path: str) -> None:
    # waits up to 10 minutes for anything else writing (a request, the backfill thread) instead of failing
    con = connect(path, timeout=600)
    con.execute("PRAGMA journal_mode = WAL")  # readers don't block the writer (backfill thread, submits)

    con.execute("""
        CREATE TABLE IF NOT EXISTS user (
            username TEXT PRIMARY KEY,
            password TEXT NOT NULL,
            admin BOOLEAN NOT NULL DEFAULT 0,
            api_key TEXT UNIQUE
        )
    """)
    if "api_key" not in columns(con, "user"):
        con.execute("ALTER TABLE user ADD COLUMN api_key TEXT")
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS user_api_key ON user(api_key)")
    for col in ("hypixel_key", "urchin_key",  # the user's own keys, for refreshing stats from the website
                "api_key_plain"):  # their api key itself (api_key is its hash), so Settings can show it again
        if col not in columns(con, "user"):
            con.execute(f"ALTER TABLE user ADD COLUMN {col} TEXT")
    if "disabled" not in columns(con, "user"):  # an admin turned the account off: no login, no api key
        con.execute("ALTER TABLE user ADD COLUMN disabled BOOLEAN NOT NULL DEFAULT 0")

    con.execute("""
        CREATE TABLE IF NOT EXISTS player (
            username TEXT PRIMARY KEY COLLATE NOCASE,
            added_by TEXT,
            tag TEXT NOT NULL CHECK (tag IN ('blatant', 'closet', 'booster', 'sniper', 'toggler', 'alt')),
            notes TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            stats TEXT,
            uuid TEXT,
            nick BOOLEAN NOT NULL DEFAULT 0,
            alt_for TEXT,
            added_by_name TEXT  -- minecraft name the mod sent with the tag (added_by is the website account)
        )
    """)
    # older databases were created before these columns existed
    cols = columns(con, "player")
    if "uuid" not in cols:
        con.execute("ALTER TABLE player ADD COLUMN uuid TEXT")
    if "nick" not in cols:
        con.execute("ALTER TABLE player ADD COLUMN nick BOOLEAN NOT NULL DEFAULT 0")
    if "alt_for" not in cols:
        con.execute("ALTER TABLE player ADD COLUMN alt_for TEXT")
    if "added_by_name" not in cols:
        con.execute("ALTER TABLE player ADD COLUMN added_by_name TEXT")
    # databases from before stats moved to player_stats have player.stats REFERENCES stats(username). once the empty
    # stats table is dropped below, sqlite refuses every insert into player ("no such table: main.stats"), so the
    # table is rebuilt once without that foreign key (all rows and columns kept)
    if any(fk["table"] == "stats" for fk in con.execute("PRAGMA foreign_key_list(player)")):
        con.commit()
        con.execute("PRAGMA foreign_keys = OFF")  # only changeable outside a transaction
        keep = ", ".join(columns(con, "player"))
        con.execute("""
            CREATE TABLE player_rebuilt (
                username TEXT PRIMARY KEY COLLATE NOCASE,
                added_by TEXT,
                tag TEXT NOT NULL CHECK (tag IN ('blatant', 'closet', 'booster', 'sniper', 'toggler', 'alt')),
                notes TEXT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                stats TEXT,
                uuid TEXT,
                nick BOOLEAN NOT NULL DEFAULT 0,
                alt_for TEXT,
                added_by_name TEXT
            )
        """)
        con.execute(f"INSERT INTO player_rebuilt ({keep}) SELECT {keep} FROM player")
        con.execute("DROP TABLE player")
        con.execute("ALTER TABLE player_rebuilt RENAME TO player")
        con.commit()
        con.execute("PRAGMA foreign_keys = ON")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS player_uuid ON player(uuid)")
    con.execute("CREATE INDEX IF NOT EXISTS player_timestamp ON player(timestamp)")

    # the old username-keyed stats table was never used, player_stats replaces it
    if table_exists(con, "stats") and con.execute("SELECT COUNT(*) FROM stats").fetchone()[0] == 0:
        con.execute("DROP TABLE stats")

    con.execute("""
        CREATE TABLE IF NOT EXISTS player_stats (
            uuid TEXT PRIMARY KEY,
            username TEXT NOT NULL COLLATE NOCASE,
            star INTEGER, fkdr REAL, wlr REAL, finals INTEGER, beds INTEGER, wins INTEGER,
            first_login INTEGER,  -- unix ms
            updated_at DATETIME NOT NULL,
            source TEXT
        )
    """)
    added = {"rank": "TEXT", "experience": "INTEGER", "losses": "INTEGER", "final_deaths": "INTEGER", "kills": "INTEGER",
             "deaths": "INTEGER", "beds_lost": "INTEGER", "games": "INTEGER", "winstreak": "INTEGER", "bblr": "REAL",
             "kdr": "REAL", "daily": "TEXT", "weekly": "TEXT", "monthly": "TEXT", "periods_at": "DATETIME",
             "winstreak_estimated": "INTEGER"}  # 1: the winstreak is urchin's guess (hypixel hides it), often wrong
    have = columns(con, "player_stats")
    for col, kind in added.items():
        if col not in have:
            con.execute(f"ALTER TABLE player_stats ADD COLUMN {col} {kind}")
    con.execute("CREATE INDEX IF NOT EXISTS player_stats_username ON player_stats(username)")

    # bedwars cosmetics each player has selected (hypixel's stats.Bedwars "active*" fields), for denicking by them.
    # cosmetics_known: when they were last read, also for players with none selected (a missing slot is the default)
    con.execute("""
        CREATE TABLE IF NOT EXISTS cosmetics_known (
            uuid TEXT PRIMARY KEY,
            updated_at DATETIME NOT NULL
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS player_cosmetic (
            uuid TEXT NOT NULL,
            slot TEXT NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY (uuid, slot)
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS player_cosmetic_value ON player_cosmetic(slot, value)")
    # what each cosmetic looks like in a game, learned from every user's games: a real player whose selected
    # cosmetic is known showed this key (a kill message's wording, a trail's particle, a death cry's sound).
    # value "default" = nothing selected in that slot. shared, so nobody has to see every cosmetic themselves
    con.execute("""
        CREATE TABLE IF NOT EXISTS cosmetic_signature (
            slot TEXT NOT NULL,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            times INTEGER NOT NULL,
            updated_at DATETIME NOT NULL,
            PRIMARY KEY (slot, key, value)
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS stat_snapshot (
            uuid TEXT NOT NULL,
            username TEXT NOT NULL,
            at DATETIME NOT NULL,
            star INTEGER, finals INTEGER, beds INTEGER, wins INTEGER, fkdr REAL
        )
    """)
    have = columns(con, "stat_snapshot")
    for col in ("experience", "losses", "final_deaths", "kills", "deaths", "beds_lost", "games"):
        if col not in have:
            con.execute(f"ALTER TABLE stat_snapshot ADD COLUMN {col} INTEGER")
    con.execute("CREATE INDEX IF NOT EXISTS stat_snapshot_uuid ON stat_snapshot(uuid, at)")
    con.execute("CREATE INDEX IF NOT EXISTS stat_snapshot_finals ON stat_snapshot(finals)")
    con.execute("CREATE INDEX IF NOT EXISTS stat_snapshot_beds ON stat_snapshot(beds)")

    con.execute("""
        CREATE TABLE IF NOT EXISTS urchin_tag (
            uuid TEXT PRIMARY KEY,
            tags TEXT NOT NULL,  -- json list of {type, reason, added_on, expires_at, added_by}, [] when untagged
            fetched_at DATETIME NOT NULL,
            fetched_by TEXT
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS skin_seen (
            hash TEXT NOT NULL,
            uuid TEXT,
            username TEXT NOT NULL COLLATE NOCASE,
            nick BOOLEAN NOT NULL DEFAULT 0,
            owner_uuid TEXT,  -- profileId from the signed skin data, when sent
            first_seen DATETIME NOT NULL,
            last_seen DATETIME NOT NULL,
            times INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (hash, username)
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS skin_seen_uuid ON skin_seen(uuid)")

    # games were reworked twice, move older game tables out of the way
    if table_exists(con, "game") and "mode_name" not in columns(con, "game"):
        move_aside(con, "game_player")
        move_aside(con, "game")

    con.execute("""
        CREATE TABLE IF NOT EXISTS game (
            id TEXT PRIMARY KEY,
            timestamp DATETIME NOT NULL,  -- when the game ended (started_at if unknown), utc
            started_at DATETIME NOT NULL,
            ended_at DATETIME,
            duration INTEGER,  -- seconds
            server TEXT,
            mode TEXT,       -- hypixel's code, BEDWARS_EIGHT_TWO
            mode_name TEXT,  -- Doubles
            map TEXT,
            result TEXT,     -- WIN / LOSS / UNKNOWN for the submitter
            end_reason TEXT,
            my_team TEXT,
            winning_team TEXT,
            player_count INTEGER,
            replay_command TEXT,
            submitted_by TEXT,    -- website account of the api key
            submitter_name TEXT,  -- minecraft name of the submitter in that game
            submitter_uuid TEXT,
            duplicate_of TEXT REFERENCES game(id) ON DELETE SET NULL,
            received_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            data TEXT  -- events and anything else without its own column
        )
    """)
    for col in ("edited_by", "edited_at"):  # the admin who last fixed this game's stats by hand, and when
        if col not in columns(con, "game"):
            con.execute(f"ALTER TABLE game ADD COLUMN {col} TEXT")
    for col, kind in (("filled_lines", "INTEGER"), ("filled_from", "TEXT")):  # lines copied in from another copy
        if col not in columns(con, "game"):
            con.execute(f"ALTER TABLE game ADD COLUMN {col} {kind}")
    if "private" not in columns(con, "game"):
        # a private game (the mod sent privateGame): hidden from game lists and stats unless asked for
        con.execute("ALTER TABLE game ADD COLUMN private BOOLEAN NOT NULL DEFAULT 0")
    if "partial" not in columns(con, "game"):
        # the sender says they missed part of the game (disconnected and came back): fewer lines are expected
        con.execute("ALTER TABLE game ADD COLUMN partial BOOLEAN NOT NULL DEFAULT 0")
    if "repeats_removed" not in columns(con, "game"):
        # how many chat lines the sender's client showed twice were taken out of this game (NULL: none)
        con.execute("ALTER TABLE game ADD COLUMN repeats_removed INTEGER")
        repeats_new = True
    else:
        repeats_new = False
    if "conflicts" not in columns(con, "game"):
        # on a game's first copy: how many things its copies disagree on (NULL when one person sent it)
        con.execute("ALTER TABLE game ADD COLUMN conflicts INTEGER")  # counted below
    if repeats_new:
        clean_stored_repeats(con)
    con.execute("CREATE INDEX IF NOT EXISTS game_started_at ON game(started_at)")
    if con.execute("PRAGMA user_version").fetchone()[0] < 1:
        relink_same_games(con)
        con.execute("PRAGMA user_version = 1")
    if con.execute("PRAGMA user_version").fetchone()[0] < 3:
        # once: copies that missed part of their game get it filled in from a complete copy, then every game sent by
        # several people is compared again, timeline by timeline
        for (root,) in con.execute("SELECT DISTINCT duplicate_of FROM game WHERE duplicate_of IS NOT NULL").fetchall():
            refresh_conflicts(con, root)
        con.execute("PRAGMA user_version = 3")
    if con.execute("PRAGMA user_version").fetchone()[0] < 4:
        # once: games that ended after they arrived (the sender's pc clock ran ahead) moved back onto the real clock
        fixed = 0
        for r in con.execute("SELECT id, started_at, ended_at, received_at, data FROM game WHERE received_at IS NOT NULL "
                             "AND started_at IS NOT NULL").fetchall():
            shift = clock_error(r["started_at"], r["ended_at"], r["received_at"])
            if not shift:
                continue
            try:
                data = json.loads(r["data"] or "{}")
            except ValueError:
                data = {}
            data["clock_shift"] = data.get("clock_shift", 0) + shift
            con.execute("UPDATE game SET started_at = ?, ended_at = ?, timestamp = ?, data = ? WHERE id = ?",
                        (shift_sql(r["started_at"], shift), shift_sql(r["ended_at"], shift),
                         shift_sql(r["ended_at"] or r["started_at"], shift), json.dumps(data), r["id"]))
            fixed += 1
        if fixed:
            print(f"[startup] moved {fixed} games dated in the future back onto the real clock", flush=True)
        # repeated lines by the stricter rules (a final kill / bed seen twice at any time, a kill within 4 seconds),
        # then copies whose counts are double their timeline or impossible (the mod's double-counting bug)
        clean_stored_repeats(con, refresh=False)
        recounted = {}
        for (game_id,) in con.execute("SELECT id FROM game").fetchall():
            why = recount_copy(con, game_id)
            if why:
                recounted[why] = recounted.get(why, 0) + 1
        if recounted:
            print(f"[startup] recounted from their timelines: {recounted.get('doubled', 0)} games with every count doubled, "
                  f"{recounted.get('impossible', 0)} with impossible counts", flush=True)
        # once: games that are the same game sent by several people but weren't combined (small private lobbies,
        # pc clocks more than 2 minutes apart), with the looser matching
        relink_same_games(con)
        for (root,) in con.execute("SELECT id FROM game WHERE private = 1 AND duplicate_of IS NULL").fetchall():
            sync_private(con, root)
        # and the copies of every game sent by several people agree on who won (a sender who left early wins with
        # their team), then are compared again
        roots = con.execute("SELECT DISTINCT duplicate_of FROM game WHERE duplicate_of IS NOT NULL").fetchall()
        before = con.execute("SELECT COUNT(*) FROM game WHERE conflicts > 0").fetchone()[0]
        for (root,) in roots:
            refresh_conflicts(con, root)
        after = con.execute("SELECT COUNT(*) FROM game WHERE conflicts > 0").fetchone()[0]
        print(f"[startup] settled who won in {len(roots)} games sent by several people; games whose copies disagree: "
              f"{before} -> {after}", flush=True)
        con.execute("PRAGMA user_version = 4")
    if con.execute("PRAGMA user_version").fetchone()[0] < 6:
        # once: every stored game checked again for other copies of it (copies sent at the same second missed each
        # other before the write lock), players without a team worked out from the timeline, and every game sent by
        # several people filled in from its other copies again (map / mode / server, stars and teams, and every line
        # one copy saw that another's timeline is missing)
        fresh = con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'game_player'").fetchone() is None
        teams = 0 if fresh else sum(infer_teams(con, game_id) for (game_id,) in con.execute(
            "SELECT DISTINCT game FROM game_player WHERE team IS NULL OR team = ''").fetchall())
        linked = con.execute("SELECT COUNT(*) FROM game WHERE duplicate_of IS NOT NULL").fetchone()[0]
        relink_same_games(con)
        roots = con.execute("SELECT DISTINCT duplicate_of FROM game WHERE duplicate_of IS NOT NULL").fetchall()
        for (root,) in roots:
            refresh_conflicts(con, root)
        linked = con.execute("SELECT COUNT(*) FROM game WHERE duplicate_of IS NOT NULL").fetchone()[0] - linked
        print(f"[startup] {teams} players got their team from the timeline; {linked} more copies combined; "
              f"{len(roots)} games sent by several people filled in from each other", flush=True)
        con.execute("PRAGMA user_version = 6")
    for index in ("timestamp", "mode_name", "map", "submitted_by", "server, started_at", "duplicate_of"):
        con.execute(f"CREATE INDEX IF NOT EXISTS game_{index.split(',')[0]} ON game({index})")

    # one row per player per game
    con.execute("""
        CREATE TABLE IF NOT EXISTS game_player (
            game TEXT NOT NULL REFERENCES game(id) ON DELETE CASCADE,
            uuid TEXT,
            username TEXT NOT NULL COLLATE NOCASE,
            team TEXT,
            nick BOOLEAN NOT NULL DEFAULT 0,
            self BOOLEAN NOT NULL DEFAULT 0,
            star INTEGER, fkdr REAL, wlr REAL,
            finals_total INTEGER, beds_total INTEGER, wins_total INTEGER, first_login INTEGER,
            skin_hash TEXT,
            tags TEXT,  -- json list, "urchin:sniper" etc as the mod saw them
            times_met_before INTEGER,
            final_kills INTEGER NOT NULL DEFAULT 0,
            final_deaths INTEGER NOT NULL DEFAULT 0,
            kills INTEGER NOT NULL DEFAULT 0,
            deaths INTEGER NOT NULL DEFAULT 0,
            beds_broken INTEGER NOT NULL DEFAULT 0,
            bed_lost BOOLEAN,
            bed_lost_at INTEGER,
            bed_lost_by TEXT,
            won BOOLEAN,
            eliminated_at INTEGER,
            PRIMARY KEY (game, username)
        )
    """)
    # who a nick really was, when the mod denicked them: method "skin" | "skin_match", confirmed by a count or not
    for col, kind in (("main_uuid", "TEXT"), ("main_name", "TEXT"), ("main_method", "TEXT"), ("main_confirmed", "INTEGER")):
        if col not in columns(con, "game_player"):
            con.execute(f"ALTER TABLE game_player ADD COLUMN {col} {kind}")
    con.execute("""
        CREATE TABLE IF NOT EXISTS known_main (  -- latest denick the mod reported for a nick name
            name_lc TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            main_uuid TEXT,
            main_name TEXT NOT NULL,
            source TEXT,  -- who reported it: "game:<user>" | "stats:<user>"
            method TEXT,  -- how the mod found it: "skin" | "skin_match"
            confirmed INTEGER,  -- 1: a final / bed count matched too, 0: only the skin
            at TEXT NOT NULL
        )
    """)
    for col, kind in (("method", "TEXT"), ("confirmed", "INTEGER")):
        if col not in columns(con, "known_main"):
            con.execute(f"ALTER TABLE known_main ADD COLUMN {col} {kind}")
    con.execute("CREATE INDEX IF NOT EXISTS game_player_uuid ON game_player(uuid)")
    con.execute("CREATE INDEX IF NOT EXISTS game_player_username ON game_player(username)")
    con.execute("CREATE INDEX IF NOT EXISTS game_player_self ON game_player(game, self)")
    con.execute("CREATE INDEX IF NOT EXISTS game_player_skin ON game_player(skin_hash)")

    con.execute("""
        CREATE TABLE IF NOT EXISTS mod_release (
            version TEXT PRIMARY KEY,
            filename TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            size INTEGER NOT NULL,
            notes TEXT,
            uploaded_by TEXT,
            uploaded_at TEXT NOT NULL,
            current BOOLEAN NOT NULL DEFAULT 0
        )
    """)

    # create main admin user
    admin_name, admin_password = os.getenv("ADMIN_USERNAME"), os.getenv("ADMIN_PASSWORD")
    if admin_name and admin_password:
        con.execute("""
            INSERT INTO user (username, password, admin) VALUES (?, ?, 1)
            ON CONFLICT DO NOTHING
        """, (admin_name, hash_password(admin_password)))
    if admin_name:  # the super admin is always an admin and can't be locked out
        con.execute("UPDATE user SET admin = 1, disabled = 0 WHERE username = ?", (admin_name.strip(),))

    con.commit()
    con.close()


init_db()

if __name__ == "__main__":
    app.run(port=int(os.getenv("PORT") or 5000))
