#!/usr/bin/env python3
"""GrabKaro user store — free-tier limits + paid unlimited packs (v1).

SQLite-backed, shared by bot.py (Telegram bot) and app.py (Mini App).
One row per Telegram user, a download log (for the rolling-24h free
limit) and a payment-claim table (manual UPI claims approved by admin).

Config (environment variables, safe defaults):
  DATA_DIR            directory for the SQLite file
                      (default: this project directory)
  UPI_ID              UPI id shown on the paywall for manual payment
                      (default: the owner's PhonePe UPI id)
  ADMIN_TELEGRAM_USERNAME  Telegram username of the owner/admin who
                      receives payment claims (default: unknownbaba30).
                      Bots cannot DM by username before contact, so the
                      admin chat is discovered when that user first
                      messages the bot (see record_admin_chat).
  ADMIN_TELEGRAM_ID   optional numeric Telegram user id of the admin;
                      when set it works as the admin chat immediately
                      (default: 0 = not set)

Plans:
  FREE_LIMIT  3 downloads per rolling 24 hours
  "pack15"    Rs 21  -> 15 days unlimited
  "pack30"    Rs 39  -> 30 days unlimited

Owner exemption: the admin identity (ADMIN_TELEGRAM_ID /
ADMIN_TELEGRAM_USERNAME above) is treated as permanently premium by
check_quota() — no download counting, no limit, and (via the "admin"
flag in the quota dict) no ad step / ad-gate anywhere.

NOTE: on Render's free tier the filesystem is ephemeral — this DB is
wiped on every redeploy/restart. Acceptable for v1 testing only.
"""
import os
import sqlite3
import threading
import time

# --------------------------------------------------------------------------
# Config
DATA_DIR = os.environ.get("DATA_DIR", "").strip() or os.path.dirname(
    os.path.abspath(__file__))
DB_PATH = os.path.join(DATA_DIR, "grabkaro.db")

UPI_ID = os.environ.get("UPI_ID", "").strip() or "9175648660@ybl"
ADMIN_TELEGRAM_USERNAME = (os.environ.get("ADMIN_TELEGRAM_USERNAME", "")
                           .strip().lstrip("@").lower() or "unknownbaba30")
try:
    ADMIN_TELEGRAM_ID = int(os.environ.get("ADMIN_TELEGRAM_ID", "0") or 0)
except ValueError:
    ADMIN_TELEGRAM_ID = 0

FREE_LIMIT = 3
WINDOW_SECONDS = 24 * 3600

PLANS = {
    "pack15": {"days": 15, "price": 21, "label": "15 days"},
    "pack30": {"days": 30, "price": 39, "label": "30 days"},
}

_LOCK = threading.Lock()


def _is_locked(exc) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _ensure_wal(conn):
    """Best-effort switch to WAL journal mode.

    start.sh launches the bot and the web server in the same container;
    both import this module at the same instant and race to initialise
    the DB. Setting WAL needs a brief exclusive lock, so a bare
    ``PRAGMA journal_mode=WAL`` from the losing process used to raise
    ``sqlite3.OperationalError: database is locked`` and kill it
    (Render deploy crash, 2026-12-07). WAL persists in the DB file once
    set, so if the other process already set it — or still holds the
    lock after all retries — this is a no-op success: it must never
    raise. The schema init in _init() retries as well, and every
    connection carries a busy timeout, so the DB stays fully usable.
    """
    for attempt in range(20):
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            if row and str(row[0]).lower() == "wal":
                return
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if not _is_locked(exc) or attempt == 19:
                return
            time.sleep(0.5)


def _conn():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    _ensure_wal(conn)
    return conn


def _init_once():
    with _LOCK, _conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                telegram_id   INTEGER PRIMARY KEY,
                username      TEXT DEFAULT '',
                first_name    TEXT DEFAULT '',
                plan_type     TEXT DEFAULT 'free',
                plan_expiry   INTEGER,          -- unix ts, NULL = no plan
                awaiting_plan TEXT DEFAULT '',  -- pack key while UTR expected
                created_at    INTEGER NOT NULL,
                updated_at    INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS downloads (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                ts          INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_downloads_user_ts
                ON downloads (telegram_id, ts);
            CREATE TABLE IF NOT EXISTS claims (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                username    TEXT DEFAULT '',
                plan        TEXT NOT NULL,
                amount      INTEGER NOT NULL,
                utr         TEXT NOT NULL,
                status      TEXT NOT NULL DEFAULT 'pending',
                forwarded   INTEGER NOT NULL DEFAULT 0,
                created_at  INTEGER NOT NULL,
                decided_at  INTEGER
            );
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        try:  # migrate DBs created before the `forwarded` column existed
            conn.execute("ALTER TABLE claims ADD COLUMN forwarded"
                         " INTEGER NOT NULL DEFAULT 0")
        except Exception:
            pass


def _init():
    """Schema init with retries: bot + web server import this module at
    the same moment (see _ensure_wal), so a transient 'database is
    locked' from the racing process must not crash the import. The DDL
    is all IF NOT EXISTS, so re-running it is harmless."""
    for attempt in range(10):
        try:
            _init_once()
            return
        except sqlite3.OperationalError as exc:
            if not _is_locked(exc) or attempt == 9:
                raise
            time.sleep(0.4)


_init()


# --------------------------------------------------------------------------
# Users
def get_or_create_user(telegram_id: int, username: str = "",
                       first_name: str = "") -> dict:
    now = int(time.time())
    with _LOCK, _conn() as conn:
        conn.execute(
            "INSERT INTO users (telegram_id, username, first_name, created_at,"
            " updated_at) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(telegram_id) DO UPDATE SET"
            " username = CASE WHEN excluded.username != ''"
            "                 THEN excluded.username ELSE users.username END,"
            " first_name = CASE WHEN excluded.first_name != ''"
            "                 THEN excluded.first_name ELSE users.first_name END,"
            " updated_at = excluded.updated_at",
            (int(telegram_id), username or "", first_name or "", now, now))
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?",
                           (int(telegram_id),)).fetchone()
    return dict(row)


def get_user(telegram_id: int):
    with _conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?",
                           (int(telegram_id),)).fetchone()
    return dict(row) if row else None


def is_premium(user: dict, now: int = None) -> bool:
    """Premium while a paid plan's expiry is in the future."""
    if not user:
        return False
    exp = user.get("plan_expiry")
    return bool(exp) and int(exp) > (now if now is not None
                                     else int(time.time()))


# --------------------------------------------------------------------------
# Free-limit accounting (rolling 24h)
def downloads_used(telegram_id: int, now: int = None) -> int:
    now = now if now is not None else int(time.time())
    with _conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM downloads"
            " WHERE telegram_id = ? AND ts > ?",
            (int(telegram_id), now - WINDOW_SECONDS)).fetchone()
    return int(row["n"])


def check_quota(telegram_id: int, username: str = "", first_name: str = "",
                now: int = None) -> dict:
    """Return {premium, admin, used, remaining, allowed, plan_expiry}.

    The owner/admin (matched against the ADMIN_TELEGRAM_ID /
    ADMIN_TELEGRAM_USERNAME config, by the passed username or the one
    already stored for this user) is permanently premium: always
    allowed, downloads never counted by callers, and the "admin" flag
    tells the bot / Mini App to skip every ad step and ad-gate."""
    now = now if now is not None else int(time.time())
    user = get_or_create_user(telegram_id, username, first_name)
    admin = (is_admin_user(telegram_id, username)
             or is_admin_user(telegram_id, user.get("username", "")))
    premium = admin or is_premium(user, now)
    used = downloads_used(telegram_id, now)
    remaining = max(0, FREE_LIMIT - used)
    return {
        "premium": premium,
        "admin": admin,
        "used": used,
        "remaining": remaining,
        "allowed": premium or remaining > 0,
        "plan_expiry": user.get("plan_expiry"),
    }


def record_download(telegram_id: int, now: int = None) -> dict:
    """Record one delivered download; returns the post-download quota."""
    now = now if now is not None else int(time.time())
    with _LOCK, _conn() as conn:
        conn.execute("INSERT INTO downloads (telegram_id, ts) VALUES (?, ?)",
                     (int(telegram_id), now))
    return check_quota(telegram_id, now=now)


# --------------------------------------------------------------------------
# Payment claims (manual UPI + admin approval)
def set_awaiting_plan(telegram_id: int, plan: str):
    with _LOCK, _conn() as conn:
        conn.execute("UPDATE users SET awaiting_plan = ? WHERE telegram_id = ?",
                     (plan or "", int(telegram_id)))


def create_claim(telegram_id: int, username: str, plan: str,
                 utr: str) -> dict:
    if plan not in PLANS:
        raise ValueError(f"unknown plan: {plan}")
    now = int(time.time())
    with _LOCK, _conn() as conn:
        cur = conn.execute(
            "INSERT INTO claims (telegram_id, username, plan, amount, utr,"
            " status, created_at) VALUES (?, ?, ?, ?, ?, 'pending', ?)",
            (int(telegram_id), username or "", plan, PLANS[plan]["price"],
             str(utr).strip(), now))
        claim_id = cur.lastrowid
        conn.execute("UPDATE users SET awaiting_plan = ''"
                     " WHERE telegram_id = ?", (int(telegram_id),))
        row = conn.execute("SELECT * FROM claims WHERE id = ?",
                           (claim_id,)).fetchone()
    return dict(row)


def get_claim(claim_id: int):
    with _conn() as conn:
        row = conn.execute("SELECT * FROM claims WHERE id = ?",
                           (int(claim_id),)).fetchone()
    return dict(row) if row else None


def decide_claim(claim_id: int, approve: bool, now: int = None):
    """Approve -> activate/extend the user's plan; reject -> just mark it.
    Returns (claim, user) or None if the claim is missing/already decided."""
    now = now if now is not None else int(time.time())
    with _LOCK, _conn() as conn:
        row = conn.execute("SELECT * FROM claims WHERE id = ?",
                           (int(claim_id),)).fetchone()
        if not row or row["status"] != "pending":
            return None
        claim = dict(row)
        status = "approved" if approve else "rejected"
        conn.execute("UPDATE claims SET status = ?, decided_at = ?"
                     " WHERE id = ?", (status, now, int(claim_id)))
        if approve:
            plan = PLANS[claim["plan"]]
            urow = conn.execute("SELECT plan_expiry FROM users"
                                " WHERE telegram_id = ?",
                                (claim["telegram_id"],)).fetchone()
            base = now
            if urow and urow["plan_expiry"] and int(urow["plan_expiry"]) > now:
                base = int(urow["plan_expiry"])  # extend an active plan
            expiry = base + plan["days"] * 86400
            conn.execute(
                "INSERT INTO users (telegram_id, plan_type, plan_expiry,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(telegram_id) DO UPDATE SET"
                " plan_type = excluded.plan_type,"
                " plan_expiry = excluded.plan_expiry,"
                " updated_at = excluded.updated_at",
                (claim["telegram_id"], claim["plan"], expiry, now, now))
        urow = conn.execute("SELECT * FROM users WHERE telegram_id = ?",
                            (claim["telegram_id"],)).fetchone()
    claim["status"] = status
    return claim, (dict(urow) if urow else None)


def upi_link(plan: str) -> str:
    """UPI intent link for a plan (QR-friendly text form)."""
    p = PLANS[plan]
    return (f"upi://pay?pa={UPI_ID}&pn=GrabKaro"
            f"&am={p['price']}&cu=INR&tn=GrabKaro {plan}")


# --------------------------------------------------------------------------
# Admin discovery + claim forwarding queue.
# A bot cannot message a user by username before that user contacts it,
# so the admin chat is learned the first time the admin (matched by
# ADMIN_TELEGRAM_ID or ADMIN_TELEGRAM_USERNAME) messages the bot.
# Claims filed before that moment stay queued (forwarded = 0) and are
# delivered as soon as the admin chat becomes known.
def _set_setting(key: str, value: str):
    with _LOCK, _conn() as conn:
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)"
                     " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (key, str(value)))


def _get_setting(key: str):
    with _conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?",
                           (key,)).fetchone()
    return row["value"] if row else None


def is_admin_user(telegram_id, username: str = "") -> bool:
    if ADMIN_TELEGRAM_ID and telegram_id and int(telegram_id) == ADMIN_TELEGRAM_ID:
        return True
    return bool(username) and username.lstrip("@").lower() == ADMIN_TELEGRAM_USERNAME


def record_admin_chat(chat_id: int, telegram_id: int = None):
    """Remember where to send claims. Returns the admin chat id."""
    _set_setting("admin_chat_id", int(chat_id))
    if telegram_id:
        _set_setting("admin_user_id", int(telegram_id))
    return int(chat_id)


def get_admin_chat_id():
    """Chat id for claim delivery, or None if the admin is not known yet.
    An ADMIN_TELEGRAM_ID from the environment counts immediately (in a
    private chat, chat id == user id)."""
    stored = _get_setting("admin_chat_id")
    if stored:
        return int(stored)
    return ADMIN_TELEGRAM_ID or None


def unforwarded_claims() -> list:
    with _conn() as conn:
        rows = conn.execute(
            "SELECT * FROM claims WHERE status = 'pending' AND forwarded = 0"
            " ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def mark_claim_forwarded(claim_id: int):
    with _LOCK, _conn() as conn:
        conn.execute("UPDATE claims SET forwarded = 1 WHERE id = ?",
                     (int(claim_id),))
