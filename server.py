#!/usr/bin/env python3
"""Team Tasks — a task tracker for team leaders and their team members.

Python 3.9+ standard library (http.server + sqlite3). Phone push notifications also need the
`cryptography` package (see requirements.txt); without it everything else still works.
Run:  python3 server.py      then open http://127.0.0.1:8000
"""
import base64
import csv
import difflib
import io
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import struct
import sys
import threading
import time
import traceback
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

try:  # Web Push encryption (RFC 8291) and VAPID signing (RFC 8292)
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    PUSH_AVAILABLE = True
except ImportError:
    PUSH_AVAILABLE = False

BASE = Path(__file__).resolve().parent
STATIC = (BASE / "static").resolve()
DB_PATH = Path(os.environ.get("TEAM_TASKS_DB", BASE / "data" / "team_tasks.db"))
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))
SECURE_COOKIES = os.environ.get("SECURE_COOKIES") == "1"
# When set, new team leaders must enter this code to sign up (recommended when hosted publicly).
LEADER_SIGNUP_CODE = os.environ.get("LEADER_SIGNUP_CODE", "").strip()
COOKIE = "tt_session"
SESSION_DAYS = 400       # browsers cap cookie lifetime at about 400 days
SESSION_RENEW_DAYS = 1   # renew the session at most once a day while it's in use
PBKDF2_ITERATIONS = 200_000
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  email TEXT NOT NULL UNIQUE COLLATE NOCASE,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('leader', 'member')),
  leader_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
  can_lead INTEGER NOT NULL DEFAULT 0,  -- a member who also leads their own team (sub-leader)
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS app_meta (
  key TEXT PRIMARY KEY,  -- one-time data changes that have already run
  value TEXT
);
-- Job categories for tasks. One list per manager (top-level account), shared with everyone under them.
CREATE TABLE IF NOT EXISTS task_categories (
  id INTEGER PRIMARY KEY,
  owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  sort INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
-- A job's ready-made checklist (e.g. Events: Design, Booth, ...), copied onto each new task with that job.
CREATE TABLE IF NOT EXISTS category_steps (
  id INTEGER PRIMARY KEY,
  category_id INTEGER NOT NULL REFERENCES task_categories(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  sort INTEGER NOT NULL DEFAULT 0
);
-- A task's own checklist.
CREATE TABLE IF NOT EXISTS task_steps (
  id INTEGER PRIMARY KEY,
  task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  done INTEGER NOT NULL DEFAULT 0,
  done_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
  done_at TEXT,
  sort INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_task_steps_task ON task_steps(task_id);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY,
  leader_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  assignee_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  priority TEXT NOT NULL DEFAULT 'normal' CHECK (priority IN ('low', 'normal', 'high')),
  due_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done')),
  done_at TEXT,
  created_at TEXT NOT NULL,
  parent_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE,  -- set when cascaded from a leader's task
  updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL,  -- last person to change the details
  updated_at TEXT
);
-- Gifts & giveaways stock. Each team leader owns one private stock list.
CREATE TABLE IF NOT EXISTS stock_locations (
  id INTEGER PRIMARY KEY,
  owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  sort INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
-- Team members the owner assigned to fill in a location's stock.
CREATE TABLE IF NOT EXISTS stock_editors (
  location_id INTEGER NOT NULL REFERENCES stock_locations(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  PRIMARY KEY (location_id, user_id)
);
CREATE TABLE IF NOT EXISTS stock_items (
  id INTEGER PRIMARY KEY,
  owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  code TEXT NOT NULL DEFAULT '',           -- the company's item code (e.g. Oracle), used to match uploads
  category TEXT NOT NULL DEFAULT 'giveaway' CHECK (category IN ('gift', 'giveaway')),
  notes TEXT NOT NULL DEFAULT '',
  min_qty INTEGER NOT NULL DEFAULT 0,      -- flag as low stock at or below this total (0 = off)
  photo BLOB,
  photo_mime TEXT,
  photo_version INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS stock_levels (
  item_id INTEGER NOT NULL REFERENCES stock_items(id) ON DELETE CASCADE,
  location_id INTEGER NOT NULL REFERENCES stock_locations(id) ON DELETE CASCADE,
  qty INTEGER NOT NULL DEFAULT 0,
  updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
  updated_at TEXT,
  PRIMARY KEY (item_id, location_id)
);
CREATE TABLE IF NOT EXISTS stock_history (
  id INTEGER PRIMARY KEY,
  item_id INTEGER NOT NULL REFERENCES stock_items(id) ON DELETE CASCADE,
  location_id INTEGER NOT NULL REFERENCES stock_locations(id) ON DELETE CASCADE,
  old_qty INTEGER NOT NULL,
  new_qty INTEGER NOT NULL,
  user_name TEXT NOT NULL,
  at TEXT NOT NULL
);
-- Read-only link the owner can give their manager.
CREATE TABLE IF NOT EXISTS stock_shares (
  owner_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  token TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL
);
-- Phones and browsers that asked for push notifications (one row per device).
CREATE TABLE IF NOT EXISTS push_subscriptions (
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  endpoint TEXT NOT NULL UNIQUE,
  p256dh TEXT NOT NULL,
  auth TEXT NOT NULL,
  tz_offset INTEGER NOT NULL DEFAULT 0,  -- minutes east of UTC, for showing times in the push text
  origin TEXT NOT NULL DEFAULT '',       -- the site's address, used as the VAPID contact
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_push_user ON push_subscriptions(user_id);
-- The local date each person last got their daily overdue summary, so it goes out once a day at most.
CREATE TABLE IF NOT EXISTS push_daily (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  last_sent_date TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stock_loc_owner ON stock_locations(owner_id);
CREATE INDEX IF NOT EXISTS idx_stock_items_owner ON stock_items(owner_id);
CREATE INDEX IF NOT EXISTS idx_stock_editors_user ON stock_editors(user_id);
CREATE INDEX IF NOT EXISTS idx_stock_history_item ON stock_history(item_id);
CREATE INDEX IF NOT EXISTS idx_users_leader ON users(leader_id);
CREATE INDEX IF NOT EXISTS idx_tasks_leader ON tasks(leader_id);
CREATE INDEX IF NOT EXISTS idx_tasks_assignee ON tasks(assignee_id);
"""


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------- helpers ----------

def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso():
    return iso(datetime.now(timezone.utc))


def parse_deadline(value):
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, "A deadline is required.")
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise ApiError(400, "The deadline must be a valid date and time.")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return iso(dt)


def text(data, key, required=True, max_len=200):
    value = data.get(key, "")
    if not isinstance(value, str):
        raise ApiError(400, f"{key} must be text.")
    value = value.strip()
    if required and not value:
        raise ApiError(400, f"{key.replace('_', ' ').capitalize()} is required.")
    if len(value) > max_len:
        raise ApiError(400, f"{key.replace('_', ' ').capitalize()} is too long.")
    return value


def valid_email(data):
    email = text(data, "email").lower()
    if not EMAIL_RE.match(email):
        raise ApiError(400, "Enter a valid email address.")
    return email


def valid_password(data, key="password"):
    pw = data.get(key, "")
    if not isinstance(pw, str) or len(pw) < 6:
        raise ApiError(400, "Password must be at least 6 characters.")
    if len(pw) > 200:
        raise ApiError(400, "Password is too long.")
    return pw


def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), PBKDF2_ITERATIONS).hex()
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${digest}"


def check_password(password, stored):
    try:
        _, iterations, salt, digest = stored.split("$")
        candidate = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(iterations)).hex()
        return hmac.compare_digest(candidate, digest)
    except (ValueError, AttributeError):
        return False


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def public_user(row, conn=None):
    user = {"id": row["id"], "name": row["name"], "email": row["email"],
            "role": row["role"], "leader_id": row["leader_id"], "can_lead": can_lead(row)}
    if conn is not None and row["leader_id"]:
        leader = conn.execute("SELECT name FROM users WHERE id = ?", (row["leader_id"],)).fetchone()
        user["leader_name"] = leader["name"] if leader else None
    return user


def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


MIGRATIONS = [
    ("users", "can_lead", "ALTER TABLE users ADD COLUMN can_lead INTEGER NOT NULL DEFAULT 0"),
    ("tasks", "parent_id", "ALTER TABLE tasks ADD COLUMN parent_id INTEGER REFERENCES tasks(id) ON DELETE CASCADE"),
    ("tasks", "updated_by", "ALTER TABLE tasks ADD COLUMN updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL"),
    ("tasks", "updated_at", "ALTER TABLE tasks ADD COLUMN updated_at TEXT"),
    ("stock_items", "code", "ALTER TABLE stock_items ADD COLUMN code TEXT NOT NULL DEFAULT ''"),
    ("tasks", "category_id", "ALTER TABLE tasks ADD COLUMN category_id INTEGER REFERENCES task_categories(id) ON DELETE SET NULL"),
]


# One-time data changes, run once per database (recorded in app_meta).
DATA_MIGRATIONS = [
    # Managers' direct reports are team leaders: let all of them run their own team.
    ("direct_reports_lead",
     "UPDATE users SET can_lead = 1 WHERE role = 'member' "
     "AND leader_id IN (SELECT id FROM users WHERE role = 'leader')"),
]


def migrate(conn):
    """Add missing columns and run one-time data changes, after taking a backup copy."""
    pending = [sql for table, column, sql in MIGRATIONS
               if column not in {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}]
    done = {r["key"] for r in conn.execute("SELECT key FROM app_meta")}
    data_pending = [(key, sql) for key, sql in DATA_MIGRATIONS if key not in done]
    if pending or data_pending:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        backup_path = DB_PATH.with_name(f"{DB_PATH.stem}.backup-{stamp}{DB_PATH.suffix}")
        backup = sqlite3.connect(backup_path)
        conn.backup(backup)
        backup.close()
        print(f"Database backed up to {backup_path} before upgrading.")
        for sql in pending:
            conn.execute(sql)
        for key, sql in data_pending:
            changed = conn.execute(sql).rowcount
            conn.execute("INSERT INTO app_meta (key, value) VALUES (?, ?)", (key, now_iso()))
            print(f"Upgrade '{key}': {changed} row(s) updated.")
        conn.commit()
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_id)")


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = db()
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    migrate(conn)
    conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now_iso(),))
    conn.commit()
    conn.close()


# ---------- API endpoints ----------
# Each takes (handler, conn, *url_groups) and returns (status, payload).

def start_session(h, conn, user_id):
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)
    conn.execute("INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                 (hash_token(token), user_id, iso(expires)))
    h.set_cookie(token, SESSION_DAYS * 86400)


def api_config(h, conn):
    return 200, {"signup_code_required": bool(LEADER_SIGNUP_CODE)}


def api_signup(h, conn):
    data = h.read_json()
    if LEADER_SIGNUP_CODE:
        code = str(data.get("invite_code", "")).strip()
        if not hmac.compare_digest(code.encode(), LEADER_SIGNUP_CODE.encode()):
            raise ApiError(403, "That invite code isn't right. Ask the app owner for the team leader invite code.")
    name = text(data, "name", max_len=80)
    email = valid_email(data)
    password = valid_password(data)
    if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        raise ApiError(409, "An account with this email already exists.")
    cur = conn.execute(
        "INSERT INTO users (name, email, password_hash, role, created_at) VALUES (?, ?, ?, 'leader', ?)",
        (name, email, hash_password(password), now_iso()))
    start_session(h, conn, cur.lastrowid)
    user = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
    return 201, {"user": public_user(user, conn)}


def api_login(h, conn):
    data = h.read_json()
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))
    user = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if not user or not check_password(password, user["password_hash"]):
        raise ApiError(401, "Wrong email or password.")
    start_session(h, conn, user["id"])
    return 200, {"user": public_user(user, conn)}


def api_logout(h, conn):
    token = h.session_token()
    if token:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_token(token),))
    h.set_cookie("", 0)
    return 200, {"ok": True}


def api_me(h, conn):
    user = h.current_user(conn)
    payload = public_user(user, conn)
    # Leaders keep a stock list; members see it only for the locations they were assigned to fill in.
    payload["stock_access"] = can_lead(user) or conn.execute(
        "SELECT 1 FROM stock_editors WHERE user_id = ?", (user["id"],)).fetchone() is not None
    return 200, {"user": payload}


def can_lead(user):
    """Top-level leaders and sub-leaders both manage a team."""
    return user["role"] == "leader" or bool(user["can_lead"])


def require_leader(h, conn):
    user = h.current_user(conn)
    if not can_lead(user):
        raise ApiError(403, "Only team leaders can do this.")
    return user


def own_member(conn, leader, member_id):
    member = conn.execute("SELECT * FROM users WHERE id = ? AND leader_id = ? AND role = 'member'",
                          (int(member_id), leader["id"])).fetchone()
    if not member:
        raise ApiError(404, "Team member not found.")
    return member


def api_members_list(h, conn):
    leader = require_leader(h, conn)
    rows = conn.execute("""
        SELECT u.id, u.name, u.email, u.can_lead,
          (SELECT COUNT(*) FROM users sub WHERE sub.leader_id = u.id) AS team_size,
          SUM(CASE WHEN t.status = 'open' THEN 1 ELSE 0 END) AS open_count,
          SUM(CASE WHEN t.status = 'open' AND t.due_at < ? THEN 1 ELSE 0 END) AS overdue_count,
          SUM(CASE WHEN t.status = 'done' THEN 1 ELSE 0 END) AS done_count
        FROM users u LEFT JOIN tasks t ON t.assignee_id = u.id
        WHERE u.leader_id = ? AND u.role = 'member'
        GROUP BY u.id ORDER BY u.name COLLATE NOCASE
    """, (now_iso(), leader["id"])).fetchall()
    members = [{**dict(r), "can_lead": bool(r["can_lead"]), "open_count": r["open_count"] or 0, "overdue_count": r["overdue_count"] or 0,
                "done_count": r["done_count"] or 0} for r in rows]
    return 200, {"members": members}


def api_members_create(h, conn):
    leader = require_leader(h, conn)
    data = h.read_json()
    name = text(data, "name", max_len=80)
    email = valid_email(data)
    password = valid_password(data)
    if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        raise ApiError(409, "An account with this email already exists.")
    # A manager's direct reports are team leaders unless the manager says otherwise.
    lead = bool(data.get("can_lead", leader["role"] == "leader"))
    cur = conn.execute(
        "INSERT INTO users (name, email, password_hash, role, leader_id, can_lead, created_at) "
        "VALUES (?, ?, ?, 'member', ?, ?, ?)",
        (name, email, hash_password(password), leader["id"], int(lead), now_iso()))
    return 201, {"member": {"id": cur.lastrowid, "name": name, "email": email, "can_lead": lead}}


def api_members_update(h, conn, member_id):
    leader = require_leader(h, conn)
    member = own_member(conn, leader, member_id)
    data = h.read_json()
    if "name" in data:
        conn.execute("UPDATE users SET name = ? WHERE id = ?", (text(data, "name", max_len=80), member["id"]))
    if "password" in data:
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                     (hash_password(valid_password(data)), member["id"]))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (member["id"],))
    if "can_lead" in data:
        make_lead = bool(data["can_lead"])
        if not make_lead and conn.execute("SELECT 1 FROM users WHERE leader_id = ?", (member["id"],)).fetchone():
            raise ApiError(409, f"{member['name']} still leads a team. They need to remove their team members first.")
        conn.execute("UPDATE users SET can_lead = ? WHERE id = ?", (int(make_lead), member["id"]))
    return 200, {"ok": True}


def api_members_delete(h, conn, member_id):
    leader = require_leader(h, conn)
    member = own_member(conn, leader, member_id)
    # Tasks this member cascaded from someone else's task: re-check those parents once they're gone.
    parents = [r["parent_id"] for r in conn.execute(
        "SELECT DISTINCT parent_id FROM tasks WHERE parent_id IS NOT NULL AND (assignee_id = ? OR leader_id = ?)",
        (member["id"], member["id"]))]
    conn.execute("DELETE FROM users WHERE id = ?", (member["id"],))  # cascades to their team, tasks, sessions
    for parent_id in parents:
        refresh_parent(conn, parent_id)
    return 200, {"ok": True}


TASK_SELECT = """
    SELECT t.*, a.name AS assignee_name, l.name AS leader_name, e.name AS updated_by_name,
           c.name AS category_name FROM tasks t
    JOIN users a ON a.id = t.assignee_id
    JOIN users l ON l.id = t.leader_id
    LEFT JOIN users e ON e.id = t.updated_by
    LEFT JOIN task_categories c ON c.id = t.category_id
"""


def refresh_parent(conn, parent_id, completed=None):
    """A cascaded (parent) task is done exactly when all of its cascaded copies are done.

    Walks up the chain, so completing the last task at the bottom completes every level above.
    If `completed` is a list, the ids of parent tasks that just became done are added to it.
    """
    while parent_id:
        parent = conn.execute("SELECT id, status, parent_id FROM tasks WHERE id = ?", (parent_id,)).fetchone()
        if not parent:
            return
        total, done = conn.execute(
            "SELECT COUNT(*), SUM(status = 'done') FROM tasks WHERE parent_id = ?", (parent_id,)).fetchone()
        if total:
            status = "done" if done == total else "open"
            if status != parent["status"]:
                conn.execute("UPDATE tasks SET status = ?, done_at = ? WHERE id = ?",
                             (status, now_iso() if status == "done" else None, parent_id))
                if status == "done" and completed is not None:
                    completed.append(parent_id)
        parent_id = parent["parent_id"]


def with_children(conn, tasks):
    """Attach each task's cascaded copies (who has it and whether it's done)."""
    by_id = {t["id"]: {**dict(t), "children": []} for t in tasks}
    if by_id:
        marks = ",".join("?" * len(by_id))
        rows = conn.execute(
            f"SELECT c.id, c.parent_id, c.assignee_id, c.status, c.due_at, a.name AS assignee_name "
            f"FROM tasks c JOIN users a ON a.id = c.assignee_id WHERE c.parent_id IN ({marks}) "
            f"ORDER BY a.name COLLATE NOCASE", list(by_id)).fetchall()
        for r in rows:
            by_id[r["parent_id"]]["children"].append(dict(r))
        for t in by_id.values():
            t["steps"] = []
        rows = conn.execute(
            f"SELECT s.id, s.task_id, s.name, s.done, u.name AS done_by_name FROM task_steps s "
            f"LEFT JOIN users u ON u.id = s.done_by WHERE s.task_id IN ({marks}) ORDER BY s.sort, s.id",
            list(by_id)).fetchall()
        for r in rows:
            step = dict(r)
            step["done"] = bool(step["done"])
            by_id[step.pop("task_id")]["steps"].append(step)
    return list(by_id.values())


def check_assignee(conn, leader, value):
    try:
        assignee_id = int(value)
    except (TypeError, ValueError):
        raise ApiError(400, "Choose who the task is for.")
    if assignee_id == leader["id"]:
        return assignee_id
    own_member(conn, leader, assignee_id)
    return assignee_id


DEFAULT_CATEGORIES = ["Branding", "Advertising", "Social media", "Media", "Production", "Events"]
EVENT_STEPS = ["Design", "Booth", "Branding elements", "Ice box", "Ushers", "Shirts", "Activation",
               "Testing", "Installation", "Production files"]
MAX_STEPS = 60


def org_root(conn, user):
    """The manager at the top of this person's team tree (the person themself if they're on top)."""
    seen = set()
    while user["leader_id"] and user["id"] not in seen:
        seen.add(user["id"])
        boss = conn.execute("SELECT * FROM users WHERE id = ?", (user["leader_id"],)).fetchone()
        if not boss:
            break
        user = boss
    return user


def categories_for(conn, user):
    root = org_root(conn, user)
    seeded = f"categories_seeded:{root['id']}"
    if not conn.execute("SELECT 1 FROM app_meta WHERE key = ?", (seeded,)).fetchone():
        if not conn.execute("SELECT 1 FROM task_categories WHERE owner_id = ?", (root["id"],)).fetchone():
            for i, name in enumerate(DEFAULT_CATEGORIES):
                conn.execute("INSERT INTO task_categories (owner_id, name, sort, created_at) VALUES (?, ?, ?, ?)",
                             (root["id"], name, i, now_iso()))
        conn.execute("INSERT INTO app_meta (key, value) VALUES (?, ?)", (seeded, now_iso()))
    seed_events(conn, root)
    rows = conn.execute("SELECT id, name FROM task_categories WHERE owner_id = ? ORDER BY sort, id",
                        (root["id"],)).fetchall()
    cats = [{**dict(r), "steps": []} for r in rows]
    if cats:
        by_id = {c["id"]: c for c in cats}
        marks = ",".join("?" * len(by_id))
        for r in conn.execute(f"SELECT category_id, name FROM category_steps WHERE category_id IN ({marks}) "
                              f"ORDER BY sort, id", list(by_id)):
            by_id[r["category_id"]]["steps"].append(r["name"])
    return root, cats


def seed_events(conn, root):
    """Once per team: make sure there's an Events job with its starting checklist."""
    key = f"events_seeded:{root['id']}"
    if conn.execute("SELECT 1 FROM app_meta WHERE key = ?", (key,)).fetchone():
        return
    cat = conn.execute("SELECT id FROM task_categories WHERE owner_id = ? AND name = 'Events' COLLATE NOCASE",
                       (root["id"],)).fetchone()
    if cat:
        cat_id = cat["id"]
    else:
        sort = conn.execute("SELECT COALESCE(MAX(sort), -1) + 1 FROM task_categories WHERE owner_id = ?",
                            (root["id"],)).fetchone()[0]
        cat_id = conn.execute("INSERT INTO task_categories (owner_id, name, sort, created_at) VALUES (?, ?, ?, ?)",
                              (root["id"], "Events", sort, now_iso())).lastrowid
    if not conn.execute("SELECT 1 FROM category_steps WHERE category_id = ?", (cat_id,)).fetchone():
        set_category_steps(conn, cat_id, EVENT_STEPS)
    conn.execute("INSERT INTO app_meta (key, value) VALUES (?, ?)", (key, now_iso()))


def clean_steps(value):
    if not isinstance(value, list):
        raise ApiError(400, "The checklist must be a list.")
    steps = []
    for item in value:
        if not isinstance(item, str):
            raise ApiError(400, "Each checklist item must be text.")
        item = item.strip()
        if not item:
            continue
        if len(item) > 80:
            raise ApiError(400, f"“{item[:30]}…” is too long for a checklist item (80 characters at most).")
        steps.append(item)
    if len(steps) > MAX_STEPS:
        raise ApiError(400, f"A checklist can have up to {MAX_STEPS} items.")
    return steps


def set_category_steps(conn, cat_id, names):
    conn.execute("DELETE FROM category_steps WHERE category_id = ?", (cat_id,))
    conn.executemany("INSERT INTO category_steps (category_id, name, sort) VALUES (?, ?, ?)",
                     [(cat_id, n, i) for i, n in enumerate(names)])


def template_steps(conn, cat_id):
    if not cat_id:
        return []
    return [r["name"] for r in conn.execute(
        "SELECT name FROM category_steps WHERE category_id = ? ORDER BY sort, id", (cat_id,))]


def add_task_steps(conn, task_id, names):
    start = conn.execute("SELECT COALESCE(MAX(sort), -1) + 1 FROM task_steps WHERE task_id = ?",
                         (task_id,)).fetchone()[0]
    conn.executemany("INSERT INTO task_steps (task_id, name, sort) VALUES (?, ?, ?)",
                     [(task_id, n, start + i) for i, n in enumerate(names)])


def check_category(conn, user, value, required=False):
    """A category id from this person's team list, or None when left empty (and allowed)."""
    _, cats = categories_for(conn, user)
    if value in (None, ""):
        if required and cats:
            raise ApiError(400, "Choose the job this task is for.")
        return None
    try:
        cat_id = int(value)
    except (TypeError, ValueError):
        raise ApiError(400, "Choose the job from the list.")
    if cat_id not in {c["id"] for c in cats}:
        raise ApiError(404, "That job isn't in your list.")
    return cat_id


def require_category_owner(h, conn):
    user = h.current_user(conn)
    if user["role"] != "leader" or user["leader_id"]:
        raise ApiError(403, "Only the manager can change the job list.")
    return user


def api_categories_list(h, conn):
    user = h.current_user(conn)
    root, cats = categories_for(conn, user)
    return 200, {"categories": cats, "can_edit": root["id"] == user["id"]}


def api_categories_create(h, conn):
    user = require_category_owner(h, conn)
    categories_for(conn, user)
    name = text(h.read_json(), "name", max_len=40)
    if conn.execute("SELECT 1 FROM task_categories WHERE owner_id = ? AND name = ? COLLATE NOCASE",
                    (user["id"], name)).fetchone():
        raise ApiError(409, f"“{name}” is already in the list.")
    sort = conn.execute("SELECT COALESCE(MAX(sort), -1) + 1 FROM task_categories WHERE owner_id = ?",
                        (user["id"],)).fetchone()[0]
    cur = conn.execute("INSERT INTO task_categories (owner_id, name, sort, created_at) VALUES (?, ?, ?, ?)",
                       (user["id"], name, sort, now_iso()))
    return 201, {"id": cur.lastrowid, "name": name}


def owned_category(conn, user, cat_id):
    cat = conn.execute("SELECT * FROM task_categories WHERE id = ? AND owner_id = ?",
                       (int(cat_id), user["id"])).fetchone()
    if not cat:
        raise ApiError(404, "Job not found.")
    return cat


def api_categories_update(h, conn, cat_id):
    user = require_category_owner(h, conn)
    cat = owned_category(conn, user, cat_id)
    name = text(h.read_json(), "name", max_len=40)
    if conn.execute("SELECT 1 FROM task_categories WHERE owner_id = ? AND name = ? COLLATE NOCASE AND id != ?",
                    (user["id"], name, cat["id"])).fetchone():
        raise ApiError(409, f"“{name}” is already in the list.")
    conn.execute("UPDATE task_categories SET name = ? WHERE id = ?", (name, cat["id"]))
    return 200, {"ok": True}


def api_categories_steps(h, conn, cat_id):
    """Replace a job's ready-made checklist. Tasks already created keep their own checklist."""
    user = require_category_owner(h, conn)
    cat = owned_category(conn, user, cat_id)
    steps = clean_steps(h.read_json().get("steps"))
    set_category_steps(conn, cat["id"], steps)
    return 200, {"ok": True, "steps": steps}


def api_categories_delete(h, conn, cat_id):
    user = require_category_owner(h, conn)
    cat = owned_category(conn, user, cat_id)
    used = conn.execute("SELECT COUNT(*) FROM tasks WHERE category_id = ?", (cat["id"],)).fetchone()[0]
    conn.execute("UPDATE tasks SET category_id = NULL WHERE category_id = ?", (cat["id"],))
    conn.execute("DELETE FROM task_categories WHERE id = ?", (cat["id"],))
    return 200, {"ok": True, "tasks_cleared": used}


def check_priority(value):
    if value not in ("low", "normal", "high"):
        raise ApiError(400, "Priority must be low, normal or high.")
    return value


def api_tasks_list(h, conn):
    user = h.current_user(conn)
    # Tasks I gave out plus tasks given to me (a sub-leader has both).
    rows = conn.execute(TASK_SELECT + " WHERE t.leader_id = ? OR t.assignee_id = ? ORDER BY t.due_at",
                        (user["id"], user["id"])).fetchall()
    tasks = with_children(conn, rows)
    if can_lead(user):
        # Also the tasks the leaders below me (at any level) gave to themselves and their teams.
        # These are view-only: only the two people on a task can change it.
        rows = conn.execute("""
            WITH RECURSIVE below(id) AS (
              SELECT id FROM users WHERE leader_id = ?
              UNION
              SELECT u.id FROM users u JOIN below b ON u.leader_id = b.id
            )""" + TASK_SELECT + """
            WHERE t.leader_id IN (SELECT id FROM below) AND t.assignee_id != ?
            ORDER BY t.due_at""", (user["id"], user["id"])).fetchall()
        for t in with_children(conn, rows):
            t["team_view"] = True
            tasks.append(t)
    return 200, {"tasks": tasks}


def api_tasks_create(h, conn):
    leader = require_leader(h, conn)
    data = h.read_json()
    title = text(data, "title", max_len=140)
    description = text(data, "description", required=False, max_len=2000)
    assignee_id = check_assignee(conn, leader, data.get("assignee_id"))
    due_at = parse_deadline(data.get("due_at"))
    priority = check_priority(data.get("priority", "normal"))
    category_id = check_category(conn, leader, data.get("category_id"), required=True)
    cur = conn.execute(
        "INSERT INTO tasks (leader_id, assignee_id, title, description, priority, due_at, created_at, category_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (leader["id"], assignee_id, title, description, priority, due_at, now_iso(), category_id))
    # The form sends the checklist (the job's list, as edited); without one, use the job's list.
    steps = clean_steps(data["steps"]) if "steps" in data else template_steps(conn, category_id)
    add_task_steps(conn, cur.lastrowid, steps)
    queue_new_task_push(h, leader, assignee_id, cur.lastrowid, title, due_at)
    task = conn.execute(TASK_SELECT + " WHERE t.id = ?", (cur.lastrowid,)).fetchone()
    return 201, {"task": with_children(conn, [task])[0]}


def api_tasks_update(h, conn, task_id):
    user = h.current_user(conn)
    task = conn.execute("SELECT * FROM tasks WHERE id = ?", (int(task_id),)).fetchone()
    is_creator = task and task["leader_id"] == user["id"]
    is_assignee = task and task["assignee_id"] == user["id"]
    if not task or not (is_creator or is_assignee):
        raise ApiError(404, "Task not found.")
    has_children = conn.execute("SELECT 1 FROM tasks WHERE parent_id = ?", (task["id"],)).fetchone() is not None
    data = h.read_json()
    updates = {}

    if "status" in data:
        if data["status"] not in ("open", "done"):
            raise ApiError(400, "Status must be open or done.")
        if data["status"] != task["status"]:
            if has_children:
                raise ApiError(409, "This task was cascaded to a team. It completes by itself when all of "
                                    "their copies are done.")
            updates["status"] = data["status"]
            updates["done_at"] = now_iso() if data["status"] == "done" else None

    # Both the person who assigned the task and the person doing it can edit its details.
    # Only the assigner can hand it to someone else (or delete it).
    if "assignee_id" in data and not is_creator and str(data["assignee_id"]) != str(task["assignee_id"]):
        raise ApiError(403, "Only the person who assigned this task can give it to someone else.")
    if "title" in data:
        updates["title"] = text(data, "title", max_len=140)
    if "description" in data:
        updates["description"] = text(data, "description", required=False, max_len=2000)
    if "assignee_id" in data and is_creator:
        assignee_id = check_assignee(conn, user, data["assignee_id"])
        if assignee_id != task["assignee_id"] and has_children:
            raise ApiError(409, "This task has already been cascaded to a team, so it can't be reassigned. "
                                "Delete it and assign a new one instead.")
        updates["assignee_id"] = assignee_id
    if "due_at" in data:
        updates["due_at"] = check_child_deadline(conn, task["parent_id"], parse_deadline(data["due_at"]))
    if "priority" in data:
        updates["priority"] = check_priority(data["priority"])
    if "category_id" in data:
        updates["category_id"] = check_category(conn, user, data["category_id"])

    # Record who last changed the details, but only when something actually changed.
    detail_cols = {"title", "description", "assignee_id", "due_at", "priority", "category_id"}
    if any(col in detail_cols and updates[col] != task[col] for col in updates):
        updates["updated_by"] = user["id"]
        updates["updated_at"] = now_iso()

    if updates:
        assignments = ", ".join(f"{col} = ?" for col in updates)
        conn.execute(f"UPDATE tasks SET {assignments} WHERE id = ?", (*updates.values(), task["id"]))
    # Moving a task to a job with a checklist gives it that checklist, if it doesn't have one yet.
    if updates.get("category_id") and updates["category_id"] != task["category_id"] and \
            not conn.execute("SELECT 1 FROM task_steps WHERE task_id = ?", (task["id"],)).fetchone():
        add_task_steps(conn, task["id"], template_steps(conn, updates["category_id"]))
    completed_parents = []
    if "status" in updates:
        refresh_parent(conn, task["parent_id"], completed_parents)
    queue_task_pushes(h, conn, user, task, updates, completed_parents)
    row = conn.execute(TASK_SELECT + " WHERE t.id = ?", (task["id"],)).fetchone()
    return 200, {"task": with_children(conn, [row])[0]}


def check_child_deadline(conn, parent_id, due_at):
    """A cascaded copy can't be due later than the task it came from."""
    if parent_id:
        parent = conn.execute("SELECT due_at FROM tasks WHERE id = ?", (parent_id,)).fetchone()
        if parent and due_at > parent["due_at"]:
            raise ApiError(400, "The deadline can't be later than the original task's deadline.")
    return due_at


def api_tasks_delete(h, conn, task_id):
    user = h.current_user(conn)
    task = conn.execute("SELECT id, parent_id FROM tasks WHERE id = ? AND leader_id = ?",
                        (int(task_id), user["id"])).fetchone()
    if not task:
        raise ApiError(404, "Task not found.")
    conn.execute("DELETE FROM tasks WHERE id = ?", (task["id"],))  # also deletes its cascaded copies
    refresh_parent(conn, task["parent_id"])
    return 200, {"ok": True}


def step_task(h, conn, task_id):
    """The task, if this person assigned it or is doing it (both can work its checklist)."""
    user = h.current_user(conn)
    task = conn.execute("SELECT * FROM tasks WHERE id = ? AND (leader_id = ? OR assignee_id = ?)",
                        (int(task_id), user["id"], user["id"])).fetchone()
    if not task:
        raise ApiError(404, "Task not found.")
    return user, task


def task_with_steps(conn, task_id):
    row = conn.execute(TASK_SELECT + " WHERE t.id = ?", (task_id,)).fetchone()
    return 200, {"task": with_children(conn, [row])[0]}


def api_steps_create(h, conn, task_id):
    user, task = step_task(h, conn, task_id)
    data = h.read_json()
    names = clean_steps(data["names"]) if "names" in data else [text(data, "name", max_len=80)]
    count = conn.execute("SELECT COUNT(*) FROM task_steps WHERE task_id = ?", (task["id"],)).fetchone()[0]
    if count + len(names) > MAX_STEPS:
        raise ApiError(400, f"A checklist can have up to {MAX_STEPS} items.")
    add_task_steps(conn, task["id"], names)
    return task_with_steps(conn, task["id"])


def own_step(conn, task, step_id):
    step = conn.execute("SELECT * FROM task_steps WHERE id = ? AND task_id = ?",
                        (int(step_id), task["id"])).fetchone()
    if not step:
        raise ApiError(404, "Checklist item not found.")
    return step


def api_steps_update(h, conn, task_id, step_id):
    user, task = step_task(h, conn, task_id)
    step = own_step(conn, task, step_id)
    data = h.read_json()
    if "name" in data:
        conn.execute("UPDATE task_steps SET name = ? WHERE id = ?", (text(data, "name", max_len=80), step["id"]))
    if "done" in data:
        done = bool(data["done"])
        if done != bool(step["done"]):
            conn.execute("UPDATE task_steps SET done = ?, done_by = ?, done_at = ? WHERE id = ?",
                         (int(done), user["id"] if done else None, now_iso() if done else None, step["id"]))
    return task_with_steps(conn, task["id"])


def api_steps_delete(h, conn, task_id, step_id):
    user, task = step_task(h, conn, task_id)
    step = own_step(conn, task, step_id)
    conn.execute("DELETE FROM task_steps WHERE id = ?", (step["id"],))
    return task_with_steps(conn, task["id"])


def api_tasks_cascade(h, conn, task_id):
    """A sub-leader passes a task they received down to chosen members of their own team."""
    user = require_leader(h, conn)
    task = conn.execute("SELECT * FROM tasks WHERE id = ? AND assignee_id = ?",
                        (int(task_id), user["id"])).fetchone()
    if not task:
        raise ApiError(404, "Task not found.")
    data = h.read_json()
    ids = data.get("assignee_ids")
    if not isinstance(ids, list) or not ids:
        raise ApiError(400, "Choose at least one team member.")
    due_at = task["due_at"]
    if data.get("due_at"):
        due_at = check_child_deadline(conn, task["id"], parse_deadline(data["due_at"]))
    already = {r["assignee_id"] for r in conn.execute(
        "SELECT assignee_id FROM tasks WHERE parent_id = ?", (task["id"],))}
    parent_steps = [r["name"] for r in conn.execute(
        "SELECT name FROM task_steps WHERE task_id = ? ORDER BY sort, id", (task["id"],))]
    created = 0
    for raw_id in dict.fromkeys(ids):
        try:
            member = own_member(conn, user, int(raw_id))
        except (TypeError, ValueError):
            raise ApiError(400, "Choose people from your own team.")
        if member["id"] in already:
            continue
        cur = conn.execute(
            "INSERT INTO tasks (leader_id, assignee_id, title, description, priority, due_at, created_at, parent_id, "
            "category_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (user["id"], member["id"], task["title"], task["description"], task["priority"], due_at,
             now_iso(), task["id"], task["category_id"]))
        add_task_steps(conn, cur.lastrowid, parent_steps)  # each copy gets its own, unticked checklist
        queue_new_task_push(h, user, member["id"], cur.lastrowid, task["title"], due_at, cascaded=True)
        created += 1
    refresh_parent(conn, task["id"])
    row = conn.execute(TASK_SELECT + " WHERE t.id = ?", (task["id"],)).fetchone()
    return 201, {"created": created, "skipped": len(dict.fromkeys(ids)) - created,
                 "task": with_children(conn, [row])[0]}


# ---------- phone push notifications (Web Push) ----------
# Whoever is given a task (assigned, cascaded or reassigned to them) gets a push.
# When someone finishes, reopens, reschedules or edits a task, the other person on that task
# (whoever assigned it, or whoever it's assigned to) gets a push on every device they turned
# notifications on for. Messages are encrypted per RFC 8291 and signed with VAPID (RFC 8292),
# so the phone's push service (Apple, Google, Mozilla) only relays them and can't read them.

PUSH_TTL = 86400          # push services keep an undelivered message for up to a day
_vapid_lock = threading.Lock()
_vapid = {}               # cached private key and public key (base64url) for this database


def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64u_decode(value):
    value = value.strip()
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def vapid_keys(conn):
    """The server's VAPID key pair, made once and kept in the database so subscriptions survive restarts."""
    with _vapid_lock:
        if not _vapid:
            row = conn.execute("SELECT value FROM app_meta WHERE key = 'vapid_private_pem'").fetchone()
            if row:
                key = serialization.load_pem_private_key(row["value"].encode(), password=None)
            else:
                key = ec.generate_private_key(ec.SECP256R1())
                pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()).decode()
                conn.execute("INSERT INTO app_meta (key, value) VALUES ('vapid_private_pem', ?)", (pem,))
                conn.commit()
            public = key.public_key().public_bytes(serialization.Encoding.X962,
                                                   serialization.PublicFormat.UncompressedPoint)
            _vapid.update(key=key, public=b64u(public))
        return _vapid["key"], _vapid["public"]


def _hkdf_sha256(salt, ikm, info, length):
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()[:length]


def encrypt_push(payload, ua_public_b64, auth_b64, as_private=None, salt=None):
    """Encrypt a push message for one subscription (RFC 8291, aes128gcm, one record)."""
    ua_public = b64u_decode(ua_public_b64)
    auth_secret = b64u_decode(auth_b64)
    as_private = as_private or ec.generate_private_key(ec.SECP256R1())
    as_public = as_private.public_key().public_bytes(serialization.Encoding.X962,
                                                     serialization.PublicFormat.UncompressedPoint)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    ecdh_secret = as_private.exchange(ec.ECDH(), ua_key)
    ikm = _hkdf_sha256(auth_secret, ecdh_secret, b"WebPush: info\x00" + ua_public + as_public, 32)
    salt = salt or secrets.token_bytes(16)
    cek = _hkdf_sha256(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf_sha256(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    ciphertext = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    header = salt + struct.pack("!IB", 4096, len(as_public)) + as_public
    return header + ciphertext


def vapid_header(endpoint, subject, conn=None, key=None, public=None):
    if key is None:
        key, public = vapid_keys(conn)
    url = urlparse(endpoint)
    claims = {"aud": f"{url.scheme}://{url.netloc}", "exp": int(time.time()) + 12 * 3600, "sub": subject}
    signing_input = (b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode()) + "." +
                     b64u(json.dumps(claims, separators=(",", ":")).encode()))
    r, s = decode_dss_signature(key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256())))
    jwt = signing_input + "." + b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={jwt}, k={public}"


def fmt_when(iso_value, tz_offset):
    dt = datetime.fromisoformat(iso_value.replace("Z", "+00:00")) + timedelta(minutes=tz_offset)
    return dt.strftime("%a %-d %b, %H:%M")


def queue_push(h, user_id, title, body, tag, due_at=None):
    """Remember a push to send once the request's database changes are saved."""
    if PUSH_AVAILABLE and user_id:
        h.push_queue.append({"user_id": user_id, "title": title, "body": body, "tag": tag, "due_at": due_at})


def queue_new_task_push(h, giver, assignee_id, task_id, title, due_at, cascaded=False):
    """Tell someone they've just been given a task (nothing to tell when it's your own)."""
    if assignee_id == giver["id"]:
        return
    heading = f"{giver['name']} cascaded a task to you" if cascaded else f"{giver['name']} gave you a task"
    queue_push(h, assignee_id, heading, f"{title}\nDue: {{due}}", f"task-{task_id}", due_at=due_at)


def queue_task_pushes(h, conn, actor, task, updates, completed_parents):
    """Work out who to tell about a change to a task, and what to say."""
    if task["leader_id"] == task["assignee_id"]:
        other = None  # a task someone gave themselves: nobody else to tell
    else:
        other = task["leader_id"] if actor["id"] == task["assignee_id"] else task["assignee_id"]
    title = updates.get("title", task["title"])
    name = actor["name"]
    tag = f"task-{task['id']}"
    new_assignee = updates.get("assignee_id")
    if new_assignee and new_assignee != task["assignee_id"]:
        queue_new_task_push(h, actor, new_assignee, task["id"], title, updates.get("due_at", task["due_at"]))
    if other:
        if updates.get("status") == "done":
            queue_push(h, other, f"{name} finished a task", title, tag)
        elif updates.get("status") == "open":
            queue_push(h, other, f"{name} reopened a task", title, tag)
        changed = [c for c in ("title", "description", "priority", "category_id", "assignee_id", "due_at")
                   if c in updates and updates[c] != task[c]]
        if "due_at" in changed:
            queue_push(h, other, f"{name} changed a deadline", f"{title}\nNew deadline: {{due}}", tag,
                       due_at=updates["due_at"])
            changed.remove("due_at")
        if changed:
            labels = {"title": "title", "description": "details", "priority": "priority",
                      "category_id": "job", "assignee_id": "who it's for"}
            what = ", ".join(labels[c] for c in changed)
            queue_push(h, other, f"{name} edited a task", f"{title}\nChanged: {what}", tag)
    # A cascaded task completes when its whole team is done: tell whoever assigned it.
    for parent_id in completed_parents:
        parent = conn.execute("SELECT t.id, t.title, t.leader_id, t.assignee_id, a.name AS assignee_name "
                              "FROM tasks t JOIN users a ON a.id = t.assignee_id WHERE t.id = ?",
                              (parent_id,)).fetchone()
        if parent and parent["leader_id"] != parent["assignee_id"]:
            queue_push(h, parent["leader_id"], f"{parent['assignee_name']}'s team finished a task",
                       f"{parent['title']}\nEveryone it was cascaded to is done.", f"task-{parent['id']}")


def send_pushes(queue):
    """Deliver queued pushes (runs on a background thread so the app stays fast)."""
    conn = db()
    try:
        for item in queue:
            subs = conn.execute("SELECT * FROM push_subscriptions WHERE user_id = ?", (item["user_id"],)).fetchall()
            for sub in subs:
                body = item["body"]
                if item["due_at"]:
                    body = body.replace("{due}", fmt_when(item["due_at"], sub["tz_offset"]))
                payload = json.dumps({"title": item["title"], "body": body, "tag": item["tag"], "url": "/"}).encode()
                try:
                    data = encrypt_push(payload, sub["p256dh"], sub["auth"])
                    req = urllib.request.Request(sub["endpoint"], data=data, method="POST", headers={
                        "Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
                        "TTL": str(PUSH_TTL), "Urgency": "high",
                        "Authorization": vapid_header(sub["endpoint"], sub["origin"] or "mailto:push@localhost", conn),
                    })
                    urllib.request.urlopen(req, timeout=10).close()
                except urllib.error.HTTPError as e:
                    if e.code in (404, 410):  # the device unsubscribed or the app was removed
                        with conn:
                            conn.execute("DELETE FROM push_subscriptions WHERE id = ?", (sub["id"],))
                    else:
                        print(f"Push to user {item['user_id']} failed: HTTP {e.code} {e.read()[:200]!r}")
                except Exception as e:  # a bad subscription must never break other pushes
                    print(f"Push to user {item['user_id']} failed: {e}")
    finally:
        conn.close()


OVERDUE_HOUR = 9          # local time the daily overdue summary goes out
OVERDUE_CHECK_SECONDS = 300


def _titles(rows, with_names=False, limit=3):
    items = [f"{r['assignee_name']}: {r['title']}" if with_names else r["title"] for r in rows[:limit]]
    if len(rows) > limit:
        items.append(f"+{len(rows) - limit} more")
    return "; ".join(items)


def send_daily_overdue(now=None):
    """Once a day per person, at OVERDUE_HOUR their time: one push listing what's overdue.

    Covers tasks assigned to them and, for leaders, tasks they gave out. Nobody overdue, no push.
    The date is recorded before sending, so a restart can't send it twice.
    """
    now = now or datetime.now(timezone.utc)
    now_s = iso(now)
    conn = db()
    queue = []
    try:
        users = conn.execute("SELECT user_id, MIN(tz_offset) AS tz FROM push_subscriptions GROUP BY user_id").fetchall()
        for u in users:
            local = now + timedelta(minutes=u["tz"])
            if local.hour < OVERDUE_HOUR:
                continue
            today = local.strftime("%Y-%m-%d")
            last = conn.execute("SELECT last_sent_date FROM push_daily WHERE user_id = ?", (u["user_id"],)).fetchone()
            if last and last["last_sent_date"] == today:
                continue
            with conn:
                conn.execute("INSERT INTO push_daily (user_id, last_sent_date) VALUES (?, ?) "
                             "ON CONFLICT(user_id) DO UPDATE SET last_sent_date = excluded.last_sent_date",
                             (u["user_id"], today))
            mine = conn.execute(
                "SELECT t.title FROM tasks t WHERE t.assignee_id = ? AND t.status = 'open' AND t.due_at < ? "
                "AND NOT EXISTS (SELECT 1 FROM tasks c WHERE c.parent_id = t.id) "  # cascaded on: listed under Team
                "ORDER BY t.due_at", (u["user_id"], now_s)).fetchall()
            # Tasks they gave out, including ones the assignee cascaded further down.
            team = conn.execute(
                "SELECT t.title, a.name AS assignee_name FROM tasks t JOIN users a ON a.id = t.assignee_id "
                "WHERE t.leader_id = ? AND t.assignee_id != ? AND t.status = 'open' AND t.due_at < ? "
                "ORDER BY t.due_at",
                (u["user_id"], u["user_id"], now_s)).fetchall()
            total = len(mine) + len(team)
            if not total:
                continue
            lines = []
            if mine:
                lines.append(f"Yours: {_titles(mine)}")
            if team:
                lines.append(f"Team: {_titles(team, with_names=True)}")
            queue.append({"user_id": u["user_id"], "title": f"{total} overdue task{'s' if total != 1 else ''}",
                          "body": "\n".join(lines), "tag": "overdue-daily", "due_at": None})
    finally:
        conn.close()
    if queue:
        send_pushes(queue)
    return queue


def overdue_loop():
    while True:
        try:
            send_daily_overdue()
        except Exception:
            traceback.print_exc()
        time.sleep(OVERDUE_CHECK_SECONDS)


def require_push():
    if not PUSH_AVAILABLE:
        raise ApiError(503, "Phone notifications aren't set up on this server yet.")


def api_push_key(h, conn):
    if not PUSH_AVAILABLE:
        return 200, {"enabled": False}
    user = h.current_user(conn)
    _, public = vapid_keys(conn)
    count = conn.execute("SELECT COUNT(*) FROM push_subscriptions WHERE user_id = ?", (user["id"],)).fetchone()[0]
    return 200, {"enabled": True, "public_key": public, "devices": count}


def api_push_subscribe(h, conn):
    require_push()
    user = h.current_user(conn)
    data = h.read_json()
    endpoint = data.get("endpoint")
    keys = data.get("keys") or {}
    if not isinstance(endpoint, str) or not endpoint.startswith("https://") or len(endpoint) > 1000:
        raise ApiError(400, "That notification address isn't valid.")
    try:
        p256dh, auth = str(keys["p256dh"]), str(keys["auth"])
        if len(b64u_decode(p256dh)) != 65 or len(b64u_decode(auth)) != 16:
            raise ValueError
    except (KeyError, ValueError, TypeError):
        raise ApiError(400, "That notification key isn't valid.")
    try:
        tz_offset = max(-900, min(900, int(data.get("tz_offset", 0))))
    except (TypeError, ValueError):
        tz_offset = 0
    host = h.headers.get("Host", "")
    origin = f"{'https' if SECURE_COOKIES else 'http'}://{host}" if host else ""
    conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))  # device changed hands
    conn.execute("INSERT INTO push_subscriptions (user_id, endpoint, p256dh, auth, tz_offset, origin, created_at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?)", (user["id"], endpoint, p256dh, auth, tz_offset, origin, now_iso()))
    return 201, {"ok": True}


def api_push_unsubscribe(h, conn):
    user = h.current_user(conn)
    data = h.read_json()
    conn.execute("DELETE FROM push_subscriptions WHERE user_id = ? AND endpoint = ?",
                 (user["id"], str(data.get("endpoint", ""))))
    return 200, {"ok": True}


def api_push_test(h, conn):
    require_push()
    user = h.current_user(conn)
    if not conn.execute("SELECT 1 FROM push_subscriptions WHERE user_id = ?", (user["id"],)).fetchone():
        raise ApiError(409, "Turn on notifications on this device first.")
    queue_push(h, user["id"], "Notifications are on", "You'll hear here about new tasks, and when a task you "
               "share with someone is finished, rescheduled or edited.", "test")
    return 200, {"ok": True}


# ---------- gifts & giveaways stock ----------
# Every team leader owns one private stock list. They choose which of their team members
# fill in each location, and can hand their manager a read-only link.

DEFAULT_LOCATIONS = ["HQ Store", "Yadaodeh Store", "Marketing Store", "Marketing Office"]
CATEGORIES = ("gift", "giveaway")
MAX_QTY = 1_000_000
MAX_PHOTO_BYTES = 3_000_000
PHOTO_TYPES = {b"\xff\xd8\xff": "image/jpeg", b"\x89PNG": "image/png", b"RIFF": "image/webp"}


def stock_role(conn, user, owner_id):
    """Returns (is_owner, ids of locations this user may edit). 404 if they have no access."""
    owner_id = int(owner_id)
    if owner_id == user["id"] and can_lead(user):
        ids = {r["id"] for r in conn.execute("SELECT id FROM stock_locations WHERE owner_id = ?", (owner_id,))}
        return True, ids
    ids = {r["id"] for r in conn.execute(
        "SELECT l.id FROM stock_editors e JOIN stock_locations l ON l.id = e.location_id "
        "WHERE e.user_id = ? AND l.owner_id = ?", (user["id"], owner_id))}
    if not ids:
        raise ApiError(404, "Stock list not found.")
    return False, ids


def seed_locations(conn, owner_id):
    has_any = conn.execute("SELECT 1 FROM stock_locations WHERE owner_id = ? UNION ALL "
                           "SELECT 1 FROM stock_items WHERE owner_id = ? LIMIT 1", (owner_id, owner_id)).fetchone()
    if not has_any:
        for i, name in enumerate(DEFAULT_LOCATIONS):
            conn.execute("INSERT INTO stock_locations (owner_id, name, sort, created_at) VALUES (?, ?, ?, ?)",
                         (owner_id, name, i, now_iso()))


def build_stock(conn, owner, visible_ids=None, is_owner=False):
    """The stock list as JSON. visible_ids limits it to some locations (None = all)."""
    locations = [dict(r) for r in conn.execute(
        "SELECT id, name FROM stock_locations WHERE owner_id = ? ORDER BY sort, id", (owner["id"],))]
    if visible_ids is not None:
        locations = [l for l in locations if l["id"] in visible_ids]
    shown = {l["id"] for l in locations}
    if is_owner:
        for loc in locations:
            loc["editor_ids"] = [r["user_id"] for r in conn.execute(
                "SELECT user_id FROM stock_editors WHERE location_id = ?", (loc["id"],))]
    items = {}
    for r in conn.execute("""
        SELECT i.id, i.name, i.code, i.category, i.notes, i.min_qty, i.photo_version, i.created_at,
               i.photo IS NOT NULL AS has_photo, i.updated_at, u.name AS updated_by_name
        FROM stock_items i LEFT JOIN users u ON u.id = i.updated_by
        WHERE i.owner_id = ? ORDER BY i.name COLLATE NOCASE""", (owner["id"],)):
        items[r["id"]] = {**dict(r), "has_photo": bool(r["has_photo"]), "qty": {}}
    for r in conn.execute("""
        SELECT s.item_id, s.location_id, s.qty, s.updated_at, u.name AS updated_by_name
        FROM stock_levels s JOIN stock_items i ON i.id = s.item_id LEFT JOIN users u ON u.id = s.updated_by
        WHERE i.owner_id = ?""", (owner["id"],)):
        item = items.get(r["item_id"])
        if not item or r["location_id"] not in shown:
            continue
        item["qty"][str(r["location_id"])] = r["qty"]
        # Show the most recent change the viewer is allowed to see.
        if r["updated_at"] and (not item["updated_at"] or r["updated_at"] > item["updated_at"]):
            item["updated_at"], item["updated_by_name"] = r["updated_at"], r["updated_by_name"]
    return {"owner_id": owner["id"], "owner_name": owner["name"], "is_owner": is_owner,
            "locations": locations, "items": list(items.values())}


def api_stock(h, conn):
    user = h.current_user(conn)
    lists = []
    if can_lead(user):
        seed_locations(conn, user["id"])
        mine = build_stock(conn, user, is_owner=True)
        share = conn.execute("SELECT token FROM stock_shares WHERE owner_id = ?", (user["id"],)).fetchone()
        mine["share_token"] = share["token"] if share else None
        mine["editable_ids"] = [l["id"] for l in mine["locations"]]
        lists.append(mine)
    owners = conn.execute("""
        SELECT DISTINCT u.* FROM stock_editors e JOIN stock_locations l ON l.id = e.location_id
        JOIN users u ON u.id = l.owner_id WHERE e.user_id = ? AND u.id != ?""", (user["id"], user["id"])).fetchall()
    for owner in owners:
        _, ids = stock_role(conn, user, owner["id"])
        lst = build_stock(conn, owner, visible_ids=ids)
        lst["editable_ids"] = sorted(ids)
        lists.append(lst)
    return 200, {"lists": lists}


def owned_location(conn, user, location_id):
    if not can_lead(user):
        raise ApiError(403, "Only team leaders can change locations.")
    loc = conn.execute("SELECT * FROM stock_locations WHERE id = ? AND owner_id = ?",
                       (int(location_id), user["id"])).fetchone()
    if not loc:
        raise ApiError(404, "Location not found.")
    return loc


def set_editors(conn, leader, location_id, editor_ids):
    if not isinstance(editor_ids, list):
        raise ApiError(400, "Choose team members from the list.")
    conn.execute("DELETE FROM stock_editors WHERE location_id = ?", (location_id,))
    for raw in dict.fromkeys(editor_ids):
        try:
            member = own_member(conn, leader, int(raw))
        except (TypeError, ValueError):
            raise ApiError(400, "Choose team members from the list.")
        conn.execute("INSERT INTO stock_editors (location_id, user_id) VALUES (?, ?)", (location_id, member["id"]))


def api_stock_location_create(h, conn):
    leader = require_leader(h, conn)
    data = h.read_json()
    name = text(data, "name", max_len=80)
    sort = conn.execute("SELECT COALESCE(MAX(sort), -1) + 1 FROM stock_locations WHERE owner_id = ?",
                        (leader["id"],)).fetchone()[0]
    cur = conn.execute("INSERT INTO stock_locations (owner_id, name, sort, created_at) VALUES (?, ?, ?, ?)",
                       (leader["id"], name, sort, now_iso()))
    if "editor_ids" in data:
        set_editors(conn, leader, cur.lastrowid, data["editor_ids"])
    return 201, {"id": cur.lastrowid}


def api_stock_location_update(h, conn, location_id):
    leader = h.current_user(conn)
    loc = owned_location(conn, leader, location_id)
    data = h.read_json()
    if "name" in data:
        conn.execute("UPDATE stock_locations SET name = ? WHERE id = ?", (text(data, "name", max_len=80), loc["id"]))
    if "editor_ids" in data:
        set_editors(conn, leader, loc["id"], data["editor_ids"])
    return 200, {"ok": True}


def api_stock_location_delete(h, conn, location_id):
    loc = owned_location(conn, h.current_user(conn), location_id)
    if conn.execute("SELECT 1 FROM stock_levels WHERE location_id = ? AND qty > 0", (loc["id"],)).fetchone():
        raise ApiError(409, f"{loc['name']} still has stock. Move it into another location first.")
    conn.execute("DELETE FROM stock_locations WHERE id = ?", (loc["id"],))
    return 200, {"ok": True}


def api_stock_location_remove(h, conn, location_id):
    """Delete a location with everything in it: its quantities, and items that were only stocked there."""
    loc = owned_location(conn, h.current_user(conn), location_id)
    only_here = [r["id"] for r in conn.execute("""
        SELECT i.id FROM stock_items i JOIN stock_levels s ON s.item_id = i.id
        WHERE i.owner_id = ? AND s.location_id = ? AND s.qty > 0
          AND NOT EXISTS (SELECT 1 FROM stock_levels o WHERE o.item_id = i.id AND o.location_id != ? AND o.qty > 0)
    """, (loc["owner_id"], loc["id"], loc["id"]))]
    pieces = conn.execute("SELECT COALESCE(SUM(qty), 0) FROM stock_levels WHERE location_id = ?",
                          (loc["id"],)).fetchone()[0]
    conn.executemany("DELETE FROM stock_items WHERE id = ?", [(i,) for i in only_here])
    conn.execute("DELETE FROM stock_locations WHERE id = ?", (loc["id"],))  # its quantities go with it
    return 200, {"deleted_items": len(only_here), "deleted_qty": pieces, "name": loc["name"]}


def api_stock_location_move(h, conn, location_id):
    """Add every quantity in this location to another of the owner's locations, then delete it."""
    user = h.current_user(conn)
    loc = owned_location(conn, user, location_id)
    data = h.read_json()
    try:
        target = owned_location(conn, user, int(data.get("into")))
    except (TypeError, ValueError):
        raise ApiError(400, "Choose where the stock should go.")
    if target["id"] == loc["id"]:
        raise ApiError(400, "Choose a different location to move the stock into.")
    all_ids = {r["id"] for r in conn.execute("SELECT id FROM stock_locations WHERE owner_id = ?", (user["id"],))}
    moved_items = moved_qty = 0
    for r in conn.execute("SELECT item_id, qty FROM stock_levels WHERE location_id = ? AND qty > 0",
                          (loc["id"],)).fetchall():
        have = conn.execute("SELECT qty FROM stock_levels WHERE item_id = ? AND location_id = ?",
                            (r["item_id"], target["id"])).fetchone()
        total = (have["qty"] if have else 0) + r["qty"]
        if total > MAX_QTY:
            raise ApiError(400, "That would put more than 1,000,000 of one item in a location.")
        save_levels(conn, user, r["item_id"], all_ids, {str(target["id"]): total})
        moved_items += 1
        moved_qty += r["qty"]
    conn.execute("DELETE FROM stock_locations WHERE id = ?", (loc["id"],))
    return 200, {"moved_items": moved_items, "moved_qty": moved_qty, "into": target["name"]}


def decode_photo(value):
    if not isinstance(value, str) or "," not in value:
        raise ApiError(400, "That photo couldn't be read. Try a JPG or PNG.")
    try:
        raw = base64.b64decode(value.split(",", 1)[1], validate=True)
    except (ValueError, base64.binascii.Error):
        raise ApiError(400, "That photo couldn't be read. Try a JPG or PNG.")
    if len(raw) > MAX_PHOTO_BYTES:
        raise ApiError(413, "That photo is too large.")
    for magic, mime in PHOTO_TYPES.items():
        if raw.startswith(magic) and (mime != "image/webp" or raw[8:12] == b"WEBP"):
            return raw, mime
    raise ApiError(400, "Photos must be JPG, PNG or WebP.")


def int_field(value, label, low=0, high=MAX_QTY):
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ApiError(400, f"{label} must be a whole number.")
    if isinstance(value, float) and value != n or not low <= n <= high:
        raise ApiError(400, f"{label} must be between {low} and {high:,}.")
    return n


def save_levels(conn, user, item_id, editable_ids, qty):
    """Apply {location_id: qty} and record each change in the history."""
    if not isinstance(qty, dict):
        raise ApiError(400, "Quantities are invalid.")
    for raw_loc, raw_n in qty.items():
        try:
            loc_id = int(raw_loc)
        except (TypeError, ValueError):
            raise ApiError(400, "Quantities are invalid.")
        if loc_id not in editable_ids:
            raise ApiError(403, "You can only update the locations you're assigned to.")
        n = int_field(raw_n, "Quantity")
        row = conn.execute("SELECT qty FROM stock_levels WHERE item_id = ? AND location_id = ?",
                           (item_id, loc_id)).fetchone()
        old = row["qty"] if row else 0
        if row and old == n:
            continue
        if not row and n == 0:
            continue
        conn.execute("""INSERT INTO stock_levels (item_id, location_id, qty, updated_by, updated_at)
                        VALUES (?, ?, ?, ?, ?) ON CONFLICT (item_id, location_id)
                        DO UPDATE SET qty = excluded.qty, updated_by = excluded.updated_by,
                                      updated_at = excluded.updated_at""",
                     (item_id, loc_id, n, user["id"], now_iso()))
        conn.execute("INSERT INTO stock_history (item_id, location_id, old_qty, new_qty, user_name, at) "
                     "VALUES (?, ?, ?, ?, ?, ?)", (item_id, loc_id, old, n, user["name"], now_iso()))


def item_fields(data, partial):
    fields = {}
    if not partial or "name" in data:
        fields["name"] = text(data, "name", max_len=120)
    if not partial or "code" in data:
        fields["code"] = text(data, "code", required=False, max_len=40)
    if not partial or "category" in data:
        cat = data.get("category", "giveaway")
        if cat not in CATEGORIES:
            raise ApiError(400, "Type must be gift or giveaway.")
        fields["category"] = cat
    if not partial or "notes" in data:
        fields["notes"] = text(data, "notes", required=False, max_len=1000)
    if not partial or "min_qty" in data:
        fields["min_qty"] = int_field(data.get("min_qty", 0) or 0, "Low stock alert")
    return fields


def api_stock_item_create(h, conn):
    user = h.current_user(conn)
    data = h.read_json(max_bytes=5_000_000)
    owner_id = data.get("owner_id", user["id"])
    _, editable = stock_role(conn, user, owner_id)
    fields = item_fields(data, partial=False)
    photo, mime = decode_photo(data["photo"]) if data.get("photo") else (None, None)
    cur = conn.execute(
        "INSERT INTO stock_items (owner_id, name, code, category, notes, min_qty, photo, photo_mime, photo_version, "
        "created_at, updated_by, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (int(owner_id), fields["name"], fields["code"], fields["category"], fields["notes"], fields["min_qty"],
         photo, mime, 1 if photo else 0, now_iso(), user["id"], now_iso()))
    save_levels(conn, user, cur.lastrowid, editable, data.get("qty") or {})
    return 201, {"id": cur.lastrowid}


def stock_item(conn, user, item_id):
    item = conn.execute("SELECT id, owner_id, name, code, category, notes, min_qty, photo_version FROM stock_items "
                        "WHERE id = ?", (int(item_id),)).fetchone()
    if not item:
        raise ApiError(404, "Item not found.")
    try:
        is_owner, editable = stock_role(conn, user, item["owner_id"])
    except ApiError:
        raise ApiError(404, "Item not found.")
    return item, is_owner, editable


def api_stock_item_update(h, conn, item_id):
    user = h.current_user(conn)
    item, is_owner, editable = stock_item(conn, user, item_id)
    data = h.read_json(max_bytes=5_000_000)
    if not is_owner:
        data.pop("min_qty", None)  # the low stock alert is the owner's setting
    updates ={k: v for k, v in item_fields(data, partial=True).items() if v != item[k]}
    if data.get("photo"):
        updates["photo"], updates["photo_mime"] = decode_photo(data["photo"])
        updates["photo_version"] = item["photo_version"] + 1
    elif data.get("remove_photo"):
        updates.update(photo=None, photo_mime=None, photo_version=item["photo_version"] + 1)
    if updates:
        updates.update(updated_by=user["id"], updated_at=now_iso())
        assignments = ", ".join(f"{col} = ?" for col in updates)
        conn.execute(f"UPDATE stock_items SET {assignments} WHERE id = ?", (*updates.values(), item["id"]))
    if "qty" in data:
        save_levels(conn, user, item["id"], editable, data["qty"])
    return 200, {"ok": True}


def api_stock_item_delete(h, conn, item_id):
    user = h.current_user(conn)
    item, is_owner, _ = stock_item(conn, user, item_id)
    if not is_owner:
        raise ApiError(403, "Only the list owner can delete items.")
    conn.execute("DELETE FROM stock_items WHERE id = ?", (item["id"],))
    return 200, {"ok": True}


def api_stock_item_history(h, conn, item_id):
    user = h.current_user(conn)
    item, _, editable = stock_item(conn, user, item_id)
    marks = ",".join("?" * len(editable)) or "NULL"
    rows = conn.execute(
        f"SELECT h.old_qty, h.new_qty, h.user_name, h.at, l.name AS location_name FROM stock_history h "
        f"JOIN stock_locations l ON l.id = h.location_id WHERE h.item_id = ? AND h.location_id IN ({marks}) "
        f"ORDER BY h.id DESC LIMIT 30", (item["id"], *editable)).fetchall()
    return 200, {"history": [dict(r) for r in rows]}


def send_photo(h, conn, owner_id, item_id):
    row = conn.execute("SELECT photo, photo_mime FROM stock_items WHERE id = ? AND owner_id = ?",
                       (int(item_id), owner_id)).fetchone()
    if not row or row["photo"] is None:
        raise ApiError(404, "No photo.")
    return "bytes", (row["photo"], row["photo_mime"])


def api_stock_item_photo(h, conn, item_id):
    user = h.current_user(conn)
    item, _, _ = stock_item(conn, user, item_id)
    return send_photo(h, conn, item["owner_id"], item["id"])


# ---------- stock upload (Excel .xlsx or CSV) ----------
# The owner uploads a spreadsheet; each sheet goes into one location they choose. Rows need an item
# name or code and a quantity. Items are matched by their code, so uploading again updates them.

MAX_UPLOAD_BYTES = 20_000_000   # Excel files with pictures get big
MAX_UPLOAD_ROWS = 5000
XL = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
XL_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
CODE_WORDS = ("code", "sku", "كود", "رمز", "رقم الصنف")
QTY_WORDS = ("qty", "quantity", "quantities", "count", "stock", "balance", "on hand", "الكمية", "كمية", "العدد")
NAME_WORDS = ("description", "desc", "item", "name", "product", "الوصف", "اسم", "الصنف", "المادة")


def clean_cell(value):
    value = unicodedata.normalize("NFKC", str(value if value is not None else ""))
    return re.sub(r"\s+", " ", value).strip()


def name_key(name):
    return clean_cell(name).casefold()


def col_index(ref):
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group():
        n = n * 26 + ord(ch) - 64
    return n - 1


PKG_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"
XDR = "{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}"
DML = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
R_EMBED = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"
R_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def zip_path(base, target):
    """Resolve a relationship target (relative to the part `base`) to a path inside the zip."""
    if target.startswith("/"):
        return target.lstrip("/")
    parts = base.split("/")[:-1]
    for piece in target.split("/"):
        if piece == "..":
            if parts:
                parts.pop()
        elif piece and piece != ".":
            parts.append(piece)
    return "/".join(parts)


def part_rels(z, part):
    """{rId: (type, resolved path)} for a part, from its _rels file (empty if it has none)."""
    folder, _, name = part.rpartition("/")
    rels_path = f"{folder}/_rels/{name}.rels" if folder else f"_rels/{name}.rels"
    if rels_path not in z.namelist():
        return {}
    return {r.get("Id"): (r.get("Type", ""), zip_path(part, r.get("Target", "")))
            for r in ET.fromstring(z.read(rels_path)).iter(PKG_REL)}


def picture(z, path):
    """(bytes, mime) for a JPG/PNG/WebP picture in the file, or None for other formats."""
    if path not in z.namelist():
        return None
    data = z.read(path)
    for magic, mime in PHOTO_TYPES.items():
        if data.startswith(magic) and (mime != "image/webp" or data[8:12] == b"WEBP"):
            return data, mime
    return None


def drawing_pictures(z, sheet_part):
    """Pictures placed over the sheet: {0-based row: [(first row, last row, col, picture)]}."""
    found = []
    for kind, drawing in part_rels(z, sheet_part).values():
        if not kind.endswith("/drawing") or drawing not in z.namelist():
            continue
        media = part_rels(z, drawing)
        for anchor in ET.fromstring(z.read(drawing)):
            start = anchor.find(XDR + "from")
            if start is None:
                continue  # absolute anchors aren't tied to a row
            end = anchor.find(XDR + "to")
            row, col = int(start.findtext(XDR + "row", "0")), int(start.findtext(XDR + "col", "0"))
            last = int(end.findtext(XDR + "row", str(row))) if end is not None else row
            for blip in anchor.iter(DML + "blip"):
                target = media.get(blip.get(R_EMBED))
                pic = picture(z, target[1]) if target else None
                if pic:
                    found.append((row, last, col, pic))
                    break
    return found


def cell_pictures(z):
    """Pictures placed in cells (Excel's "Place in cell"): {value-metadata index (1-based): picture}."""
    names = set(z.namelist())
    if "xl/metadata.xml" not in names or "xl/richData/rdrichvalue.xml" not in names:
        return {}
    rich = "{http://schemas.microsoft.com/office/spreadsheetml/2017/richdata}"
    rich2 = "{http://schemas.microsoft.com/office/spreadsheetml/2017/richdata2}"
    rel_ns = "{http://schemas.microsoft.com/office/spreadsheetml/2022/richvaluerel}"
    # Which position in each rich value holds the picture's number.
    key_pos = {}
    if "xl/richData/rdrichvaluestructure.xml" in names:
        for i, st in enumerate(ET.fromstring(z.read("xl/richData/rdrichvaluestructure.xml")).iter(rich + "s")):
            for j, k in enumerate(st.iter(rich + "k")):
                if k.get("n") == "_rvRel:LocalImageIdentifier":
                    key_pos[i] = j
    values = []
    for rv in ET.fromstring(z.read("xl/richData/rdrichvalue.xml")).iter(rich + "rv"):
        vs = [v.text for v in rv.iter(rich + "v")]
        pos = key_pos.get(int(rv.get("s", "0")), 0)
        values.append(int(vs[pos]) if pos < len(vs) and (vs[pos] or "").isdigit() else None)
    rel_part = "xl/richData/richValueRel.xml"
    rel_ids = [r.get(R_ID) for r in ET.fromstring(z.read(rel_part)).iter()
               if r.tag.endswith("}rel")] if rel_part in names else []
    media = part_rels(z, rel_part)
    # Cell vm="n" → valueMetadata block n → futureMetadata block → rich value index.
    meta = ET.fromstring(z.read("xl/metadata.xml"))
    future = []
    for fm in meta.iter(XL + "futureMetadata"):
        if fm.get("name") == "XLRICHVALUE":
            for bk in fm.iter(XL + "bk"):
                rvb = next((e for e in bk.iter() if e.tag.endswith("}rvb")), None)
                future.append(int(rvb.get("i")) if rvb is not None else None)
    value_meta = meta.find(XL + "valueMetadata")
    blocks = list(value_meta.iter(XL + "bk")) if value_meta is not None else []
    result = {}
    for n, bk in enumerate(blocks, start=1):
        rc = bk.find(XL + "rc")
        v = int(rc.get("v", "0")) if rc is not None else n - 1
        rv_index = future[v] if v < len(future) else n - 1
        if rv_index is None or rv_index >= len(values) or values[rv_index] is None:
            continue
        rel_index = values[rv_index]
        if rel_index < len(rel_ids) and rel_ids[rel_index] in media:
            pic = picture(z, media[rel_ids[rel_index]][1])
            if pic:
                result[n] = pic
    return result


def read_xlsx(raw):
    """Sheets of an .xlsx file as [(name, rows, pictures)], using only the standard library.

    rows[i] is spreadsheet row i + 1 (blank rows included, so pictures line up with their rows);
    pictures is {row index: (bytes, mime)} for the JPG/PNG/WebP pictures sitting on or in a row.
    """
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
        strings = []
        if "xl/sharedStrings.xml" in z.namelist():
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(XL + "si"):
                strings.append("".join(t.text or "" for t in si.iter(XL + "t")))
        rels = part_rels(z, "xl/workbook.xml")
        in_cell = cell_pictures(z)
        sheets = []
        for sh in ET.fromstring(z.read("xl/workbook.xml")).iter(XL + "sheet"):
            if sh.get("state") in ("hidden", "veryHidden"):
                continue
            target = rels[sh.get(XL_REL)][1]
            rows, pictures = [], {}
            for row in ET.fromstring(z.read(target)).iter(XL + "row"):
                number = int(row.get("r") or len(rows) + 1)
                if number > MAX_UPLOAD_ROWS + 1:
                    raise ApiError(413, f"That sheet has more than {MAX_UPLOAD_ROWS:,} rows.")
                while len(rows) < number - 1:
                    rows.append([])
                cells = {}
                for c in row.iter(XL + "c"):
                    v, kind = c.find(XL + "v"), c.get("t")
                    if c.get("vm") and int(c.get("vm")) in in_cell:
                        pictures.setdefault(number - 1, in_cell[int(c.get("vm"))])
                        val = ""
                    elif kind == "s" and v is not None:
                        val = strings[int(v.text)]
                    elif kind == "inlineStr":
                        val = "".join(t.text or "" for t in c.iter(XL + "t"))
                    else:
                        val = v.text if v is not None else ""
                    ref = c.get("r")
                    cells[col_index(ref) if ref else len(cells)] = val
                rows.append([cells.get(i, "") for i in range(max(cells) + 1)] if cells else [])
            # A floating picture belongs to the first row it covers that has something in it.
            for first, last, col, pic in sorted(drawing_pictures(z, target), key=lambda p: (p[0], p[2])):
                for r in range(first, max(first, last) + 1):
                    if r < len(rows) and any(clean_cell(x) for x in rows[r]):
                        pictures.setdefault(r, pic)
                        break
            sheets.append((clean_cell(sh.get("name")) or "Sheet", rows, pictures))
        return sheets
    except ApiError:
        raise
    except Exception:
        raise ApiError(400, "That Excel file couldn't be read. Save it as .xlsx (or CSV) and try again.")


def read_csv_file(raw, filename):
    for enc in ("utf-8-sig", "cp1256", "latin-1"):
        try:
            content = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    rows = [r for r in csv.reader(io.StringIO(content)) if any(c.strip() for c in r)]
    return [(re.sub(r"\.csv$", "", filename or "Sheet", flags=re.I) or "Sheet", rows[:MAX_UPLOAD_ROWS + 1], {})]


def to_qty(value):
    v = clean_cell(value).replace(",", "")
    if not v:
        return 0
    n = float(v)
    if n != int(n) or not 0 <= n <= MAX_QTY:
        raise ValueError
    return int(n)


def find_columns(rows):
    """(header row index, {"code": i, "name": i, "qty": i}) from the headings, or a guess from the data."""
    for hi, row in enumerate(rows[:10]):
        cols = {}
        for i, cell in enumerate(row):
            h = clean_cell(cell).casefold()
            if not h:
                continue
            if "code" not in cols and any(w in h for w in CODE_WORDS):
                cols["code"] = i
            elif "qty" not in cols and any(w in h for w in QTY_WORDS):
                cols["qty"] = i
            elif "name" not in cols and any(w in h for w in NAME_WORDS):
                cols["name"] = i
        if "qty" in cols and ("name" in cols or "code" in cols):
            return hi, cols
    # No headings: numbers are the quantity, the longest text is the name.
    width = max((len(r) for r in rows), default=0)
    stats = []
    for i in range(width):
        vals = [clean_cell(r[i]) for r in rows if i < len(r) and clean_cell(r[i])]
        numeric = sum(1 for v in vals if re.fullmatch(r"[\d,]+(\.0+)?", v))
        stats.append((i, len(vals), numeric, sum(len(v) for v in vals) / (len(vals) or 1)))
    qty = max((s for s in stats if s[1] and s[2] / s[1] > 0.8), key=lambda s: s[2], default=None)
    texts = [s for s in stats if s[1] and (not qty or s[0] != qty[0])]
    if not qty or not texts:
        return None, {}
    texts.sort(key=lambda s: -s[3])
    cols = {"qty": qty[0], "name": texts[0][0]}
    if len(texts) > 1:
        cols["code"] = texts[1][0]
    return -1, cols


def parse_upload(data):
    raw_value = data.get("file")
    if not isinstance(raw_value, str) or not raw_value:
        raise ApiError(400, "Choose an Excel or CSV file.")
    try:
        raw = base64.b64decode(raw_value.split(",", 1)[-1], validate=True)
    except (ValueError, base64.binascii.Error):
        raise ApiError(400, "That file couldn't be read.")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ApiError(413, "That file is too large (20 MB at most).")
    filename = str(data.get("filename", ""))
    if raw[:2] == b"PK":
        sheets = read_xlsx(raw)
    elif raw[:4] == b"\xd0\xcf\x11\xe0":
        raise ApiError(400, "That's an old .xls file. Open it in Excel and save it as .xlsx, then upload it again.")
    else:
        sheets = read_csv_file(raw, filename)
    parsed = []
    for idx, (name, rows, pictures) in enumerate(sheets):
        header, cols = find_columns(rows)
        sheet = {"index": idx, "name": name, "rows": [], "skipped": 0, "columns": {}, "photos_too_large": 0}
        if header is not None:
            heads = rows[header] if header >= 0 else []
            sheet["columns"] = {k: clean_cell(heads[i]) if i < len(heads) else f"Column {i + 1}" for k, i in cols.items()}
            for number, row in enumerate(rows[header + 1:], start=header + 1):
                get = lambda k: row[cols[k]] if k in cols and cols[k] < len(row) else ""
                code, name_ = clean_cell(get("code"))[:40], clean_cell(get("name"))
                if not code and not name_:
                    continue
                if not re.search(r"\w", name_):
                    name_ = code  # a placeholder like "." for a name
                try:
                    qty = to_qty(get("qty"))
                except ValueError:
                    sheet["skipped"] += 1
                    continue
                entry = {"code": code, "name": name_[:120], "qty": qty}
                pic = pictures.get(number)
                if pic and len(pic[0]) > MAX_PHOTO_BYTES:
                    sheet["photos_too_large"] += 1
                elif pic:
                    entry["photo"] = pic
                sheet["rows"].append(entry)
        parsed.append(sheet)
    if not any(s["rows"] for s in parsed):
        raise ApiError(400, "No items found. The file needs columns for the item (name or code) and the quantity.")
    return parsed


def item_keys(sheets):
    """How rows are matched to items: by code, except codes reused for different items in one sheet."""
    ambiguous = set()
    for s in sheets:
        names = {}
        for r in s["rows"]:
            if r["code"]:
                names.setdefault(r["code"].casefold(), set()).add(name_key(r["name"]))
        ambiguous |= {c for c, n in names.items() if len(n) > 1}

    def key(code, name):
        c = code.casefold()
        if c and c not in ambiguous:
            return ("c", c)
        return ("cn", c, name_key(name))
    return key


def suggest_location(sheet_name, locations):
    best, score = None, 0.0
    target = name_key(sheet_name)
    for loc in locations:
        ratio = difflib.SequenceMatcher(None, target, name_key(loc["name"])).ratio()
        if ratio > score:
            best, score = loc, ratio
    return best["id"] if best and score >= 0.75 else None


def api_stock_import(h, conn):
    owner = require_leader(h, conn)
    data = h.read_json(max_bytes=28_000_000)
    seed_locations(conn, owner["id"])
    sheets = parse_upload(data)
    locations = [dict(r) for r in conn.execute(
        "SELECT id, name FROM stock_locations WHERE owner_id = ? ORDER BY sort, id", (owner["id"],))]
    if "sheets" not in data:  # preview: nothing is saved yet
        return 200, {"sheets": [{
            "index": s["index"], "name": s["name"], "count": len(s["rows"]), "skipped": s["skipped"],
            "total": sum(r["qty"] for r in s["rows"]), "columns": s["columns"],
            "sample": [{k: r[k] for k in ("code", "name", "qty")} for r in s["rows"][:4]],
            "photos": sum(1 for r in s["rows"] if "photo" in r), "photos_too_large": s["photos_too_large"],
            "suggested_location_id": suggest_location(s["name"], locations),
        } for s in sheets]}

    # Apply: each chosen sheet goes into one of the owner's existing locations.
    choices = data["sheets"]
    if not isinstance(choices, list):
        raise ApiError(400, "Choose a location for each sheet.")
    loc_ids = {l["id"] for l in locations}
    by_index = {s["index"]: s for s in sheets}
    plan = []
    for choice in choices:
        sheet = by_index.get(choice.get("index") if isinstance(choice, dict) else None)
        if not sheet:
            raise ApiError(400, "That sheet isn't in the file.")
        # Uploads only fill existing locations; new ones are added in "Locations & people".
        try:
            loc_id = int(choice.get("location_id"))
        except (TypeError, ValueError):
            raise ApiError(400, f"Choose a location for “{sheet['name']}”.")
        if loc_id not in loc_ids:
            raise ApiError(404, "Location not found.")
        plan.append((sheet, loc_id))
    if not plan:
        raise ApiError(400, "Choose at least one sheet to upload.")

    key = item_keys([s for s, _ in plan])
    items, info = {}, {}
    for it in conn.execute("SELECT id, name, code FROM stock_items WHERE owner_id = ? ORDER BY id", (owner["id"],)):
        info[it["id"]] = {"name": it["name"], "code": it["code"]}
        items.setdefault(key(it["code"], it["name"]), it["id"])
        if not it["code"]:
            items.setdefault(("n", name_key(it["name"])), it["id"])
    # ref is an item id, or ("new", n) for an item the file adds. Nothing is written in this loop.
    levels, parts, new_items, photos = {}, {}, {}, {}
    for sheet, loc_id in plan:
        for r in sheet["rows"]:
            k = key(r["code"], r["name"])
            ref = items.get(k) or (None if r["code"] else items.get(("n", name_key(r["name"]))))
            if not ref:
                ref = ("new", len(new_items))
                new_items[ref] = {"name": r["name"], "code": r["code"]}
            items[k] = ref
            if "photo" in r:
                photos.setdefault(ref, r["photo"])  # the first picture found for an item wins
            levels.setdefault(ref, {}).setdefault(loc_id, 0)
            levels[ref][loc_id] += r["qty"]  # the same item twice for one location: add them up
            parts.setdefault((ref, loc_id), []).append(r["qty"])

    current = {}
    for row in conn.execute("SELECT s.item_id, s.location_id, s.qty FROM stock_levels s "
                            "JOIN stock_items i ON i.id = s.item_id WHERE i.owner_id = ?", (owner["id"],)):
        current[(row["item_id"], row["location_id"])] = row["qty"]
    if data.get("reset"):  # start from zero: any quantity the file doesn't give, in any location, becomes 0
        for (item_id, loc_id), n in current.items():
            if n > 0:
                levels.setdefault(item_id, {}).setdefault(loc_id, 0)

    if data.get("dry_run"):  # the difference this upload would make; nothing is saved
        added, changed, unchanged = [], [], 0
        for ref, qty in levels.items():
            if ref in new_items:
                added.append({**new_items[ref], "qty": {str(l): n for l, n in qty.items()},
                              "repeats": {str(l): parts[(ref, l)] for l in qty if len(parts[(ref, l)]) > 1}})
                continue
            for loc_id, n in qty.items():
                old = current.get((ref, loc_id), 0)
                if old == n:
                    unchanged += 1
                    continue
                entry = {**info[ref], "location_id": loc_id, "old": old, "new": n}
                if len(parts.get((ref, loc_id), ())) > 1:
                    entry["repeats"] = parts[(ref, loc_id)]
                changed.append(entry)
        # Stock in the chosen locations that the file doesn't mention (it stays as it is).
        target = {loc_id for _, loc_id in plan}
        missing = [{**info[item_id], "location_id": loc_id, "qty": n}
                   for (item_id, loc_id), n in current.items()
                   if n > 0 and loc_id in target and loc_id not in levels.get(item_id, {})]
        return 200, {"new": added, "changed": changed, "unchanged": unchanged, "missing": missing}

    created = len(new_items)
    for ref, item in new_items.items():
        item_id = conn.execute(
            "INSERT INTO stock_items (owner_id, name, code, category, created_at, updated_by, updated_at) "
            "VALUES (?, ?, ?, 'giveaway', ?, ?, ?)",
            (owner["id"], item["name"], item["code"], now_iso(), owner["id"], now_iso())).lastrowid
        levels[item_id] = levels.pop(ref)
        if ref in photos:
            photos[item_id] = photos.pop(ref)
    before = conn.execute("SELECT COUNT(*) FROM stock_history").fetchone()[0]
    for item_id, qty in levels.items():
        save_levels(conn, owner, item_id, loc_ids, {str(l): n for l, n in qty.items()})
    changed = conn.execute("SELECT COUNT(*) FROM stock_history").fetchone()[0] - before
    # Pictures fill items that have none; with replace_photos they also replace existing ones.
    replace = bool(data.get("replace_photos"))
    photos_added = 0
    for item_id, (pic, mime) in photos.items():
        has = conn.execute("SELECT photo IS NOT NULL AS has FROM stock_items WHERE id = ?", (item_id,)).fetchone()["has"]
        if has and not replace:
            continue
        conn.execute("UPDATE stock_items SET photo = ?, photo_mime = ?, photo_version = photo_version + 1 WHERE id = ?",
                     (pic, mime, item_id))
        photos_added += 1
    return 200, {"created": created, "updated": len(levels) - created, "quantities_changed": changed,
                 "photos_added": photos_added}


def api_stock_share(h, conn):
    """Turn the manager's read-only link on (a fresh link each time) or off."""
    leader = require_leader(h, conn)
    data = h.read_json()
    conn.execute("DELETE FROM stock_shares WHERE owner_id = ?", (leader["id"],))
    token = None
    if data.get("enabled"):
        token = secrets.token_urlsafe(24)
        conn.execute("INSERT INTO stock_shares (owner_id, token, created_at) VALUES (?, ?, ?)",
                     (leader["id"], token, now_iso()))
    return 200, {"share_token": token}


def shared_owner(conn, token):
    row = conn.execute("SELECT u.* FROM stock_shares s JOIN users u ON u.id = s.owner_id WHERE s.token = ?",
                       (token,)).fetchone()
    if not row:
        raise ApiError(404, "This link was turned off or replaced. Ask for a new one.")
    return row


def api_stock_shared(h, conn, token):
    return 200, {"list": build_stock(conn, shared_owner(conn, token))}


def api_stock_shared_photo(h, conn, token, item_id):
    return send_photo(h, conn, shared_owner(conn, token)["id"], item_id)


ROUTES = [
    ("GET", r"/api/config", api_config),
    ("POST", r"/api/signup", api_signup),
    ("POST", r"/api/login", api_login),
    ("POST", r"/api/logout", api_logout),
    ("GET", r"/api/me", api_me),
    ("GET", r"/api/members", api_members_list),
    ("POST", r"/api/members", api_members_create),
    ("PATCH", r"/api/members/(\d+)", api_members_update),
    ("DELETE", r"/api/members/(\d+)", api_members_delete),
    ("GET", r"/api/categories", api_categories_list),
    ("POST", r"/api/categories", api_categories_create),
    ("PATCH", r"/api/categories/(\d+)", api_categories_update),
    ("DELETE", r"/api/categories/(\d+)", api_categories_delete),
    ("PATCH", r"/api/categories/(\d+)/steps", api_categories_steps),
    ("POST", r"/api/tasks/(\d+)/steps", api_steps_create),
    ("PATCH", r"/api/tasks/(\d+)/steps/(\d+)", api_steps_update),
    ("DELETE", r"/api/tasks/(\d+)/steps/(\d+)", api_steps_delete),
    ("GET", r"/api/tasks", api_tasks_list),
    ("POST", r"/api/tasks", api_tasks_create),
    ("PATCH", r"/api/tasks/(\d+)", api_tasks_update),
    ("DELETE", r"/api/tasks/(\d+)", api_tasks_delete),
    ("POST", r"/api/tasks/(\d+)/cascade", api_tasks_cascade),
    ("GET", r"/api/push/key", api_push_key),
    ("POST", r"/api/push/subscribe", api_push_subscribe),
    ("POST", r"/api/push/unsubscribe", api_push_unsubscribe),
    ("POST", r"/api/push/test", api_push_test),
    ("GET", r"/api/stock", api_stock),
    ("POST", r"/api/stock/locations", api_stock_location_create),
    ("PATCH", r"/api/stock/locations/(\d+)", api_stock_location_update),
    ("DELETE", r"/api/stock/locations/(\d+)", api_stock_location_delete),
    ("POST", r"/api/stock/locations/(\d+)/move", api_stock_location_move),
    ("POST", r"/api/stock/locations/(\d+)/remove", api_stock_location_remove),
    ("POST", r"/api/stock/items", api_stock_item_create),
    ("PATCH", r"/api/stock/items/(\d+)", api_stock_item_update),
    ("DELETE", r"/api/stock/items/(\d+)", api_stock_item_delete),
    ("GET", r"/api/stock/items/(\d+)/history", api_stock_item_history),
    ("GET", r"/api/stock/items/(\d+)/photo", api_stock_item_photo),
    ("POST", r"/api/stock/share", api_stock_share),
    ("POST", r"/api/stock/import", api_stock_import),
    ("GET", r"/api/stock/shared/([\w-]{20,64})", api_stock_shared),
    ("GET", r"/api/stock/shared/([\w-]{20,64})/items/(\d+)/photo", api_stock_shared_photo),
]


# ---------- HTTP handler ----------

class Handler(BaseHTTPRequestHandler):
    server_version = "TeamTasks/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.log_date_time_string(), fmt % args))

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_PATCH(self):
        self.dispatch("PATCH")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def dispatch(self, method):
        self.extra_headers = []
        self.push_queue = []
        path = urlparse(self.path).path
        if path.startswith("/api/"):
            self.handle_api(method, path)
        elif method == "GET":
            self.serve_static(path)
        else:
            self.send_json(405, {"error": "Method not allowed."})

    def handle_api(self, method, path):
        for route_method, pattern, fn in ROUTES:
            match = re.fullmatch(pattern, path)
            if route_method != method or not match:
                continue
            conn = db()
            try:
                with conn:
                    status, payload = fn(self, conn, *match.groups())
                if self.push_queue:  # changes are saved: now tell people's phones
                    threading.Thread(target=send_pushes, args=(self.push_queue,), daemon=True).start()
                if status == "bytes":
                    self.send_bytes(*payload)
                else:
                    self.send_json(status, payload)
            except ApiError as e:
                self.send_json(e.status, {"error": e.message})
            except Exception:
                traceback.print_exc()
                self.send_json(500, {"error": "Something went wrong on the server."})
            finally:
                conn.close()
            return
        self.send_json(404, {"error": "Not found."})

    # --- request helpers ---
    def read_json(self, max_bytes=100_000):
        # Requiring a JSON content type blocks cross-site form posts (CSRF).
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            raise ApiError(415, "Expected a JSON request.")
        length = int(self.headers.get("Content-Length") or 0)
        if length > max_bytes:
            raise ApiError(413, "Request is too large. Try a smaller photo." if max_bytes > 100_000
                           else "Request is too large.")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            raise ApiError(400, "Invalid JSON.")
        if not isinstance(data, dict):
            raise ApiError(400, "Invalid JSON.")
        return data

    def session_token(self):
        try:
            jar = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        except cookies.CookieError:
            return None
        return jar[COOKIE].value if COOKIE in jar else None

    def current_user(self, conn):
        token = self.session_token()
        if token:
            token_hash = hash_token(token)
            row = conn.execute(
                "SELECT u.*, s.expires_at AS session_expires FROM sessions s JOIN users u ON u.id = s.user_id "
                "WHERE s.token_hash = ? AND s.expires_at > ?", (token_hash, now_iso())).fetchone()
            if row:
                # Sliding session: whenever the app is used, push the expiry out again so
                # people stay signed in until they choose "Sign out".
                renew_after = datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS - SESSION_RENEW_DAYS)
                if row["session_expires"] < iso(renew_after):
                    new_expiry = datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)
                    conn.execute("UPDATE sessions SET expires_at = ? WHERE token_hash = ?",
                                 (iso(new_expiry), token_hash))
                    self.set_cookie(token, SESSION_DAYS * 86400)
                return row
        raise ApiError(401, "Please sign in.")

    def set_cookie(self, value, max_age):
        parts = [f"{COOKIE}={value}", "Path=/", "HttpOnly", "SameSite=Lax", f"Max-Age={max_age}"]
        if SECURE_COOKIES:
            parts.append("Secure")
        self.extra_headers.append(("Set-Cookie", "; ".join(parts)))

    # --- responses ---
    def common_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
        for key, value in self.extra_headers:
            self.send_header(key, value)

    def send_json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.common_headers()
        self.end_headers()
        self.wfile.write(body)

    def send_bytes(self, body, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # Photo URLs carry ?v=<version>, so a changed photo gets a new URL.
        self.send_header("Cache-Control", "private, max-age=86400")
        self.common_headers()
        self.end_headers()
        self.wfile.write(body)

    def serve_static(self, path):
        if path == "/":
            path = "/index.html"
        target = (STATIC / path.lstrip("/")).resolve()
        if STATIC not in target.parents or not target.is_file():
            self.send_json(404, {"error": "Not found."})
            return
        body = target.read_bytes()
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript",):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.common_headers()
        self.end_headers()
        self.wfile.write(body)


def apply_env_password_reset():
    """One-time password reset from env vars, for a leader locked out of a hosted instance.

    Set RESET_ACCOUNT_EMAIL and RESET_ACCOUNT_PASSWORD, restart, sign in, then delete both.
    """
    email = os.environ.get("RESET_ACCOUNT_EMAIL", "").strip().lower()
    password = os.environ.get("RESET_ACCOUNT_PASSWORD", "")
    if not email and not password:
        return
    if not email or len(password) < 6:
        print("Password reset skipped: set RESET_ACCOUNT_EMAIL and a RESET_ACCOUNT_PASSWORD "
              "of at least 6 characters.")
        return
    conn = db()
    try:
        user = conn.execute("SELECT id, password_hash FROM users WHERE email = ?", (email,)).fetchone()
        if not user:
            print(f"Password reset skipped: no account with the email {email}.")
        elif check_password(password, user["password_hash"]):
            print(f"Password for {email} is already set from RESET_ACCOUNT_PASSWORD. "
                  "Delete RESET_ACCOUNT_EMAIL and RESET_ACCOUNT_PASSWORD from your variables.")
        else:
            with conn:
                conn.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                             (hash_password(password), user["id"]))
                conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
            print(f"Password reset for {email}. Sign in, then delete RESET_ACCOUNT_EMAIL and "
                  "RESET_ACCOUNT_PASSWORD from your variables.")
    finally:
        conn.close()


def main():
    mimetypes.add_type("application/javascript", ".js")
    mimetypes.add_type("application/manifest+json", ".webmanifest")
    if not PUSH_AVAILABLE:
        print("Phone notifications are off: install the 'cryptography' package (pip install -r requirements.txt).")
    init_db()
    apply_env_password_reset()
    if PUSH_AVAILABLE:  # daily overdue summary, checked every few minutes
        threading.Thread(target=overdue_loop, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Team Tasks running at http://{HOST}:{PORT}  (database: {DB_PATH})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
