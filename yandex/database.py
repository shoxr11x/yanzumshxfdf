import hashlib
import secrets
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from config import DATABASE_PATH

DB_PATH = Path(DATABASE_PATH)
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

conn = sqlite3.connect(DB_PATH, check_same_thread=False)
conn.row_factory = sqlite3.Row
cur = conn.cursor()

# ──────────────────────────── Создание таблиц ────────────────────────────────

cur.execute(
    """
CREATE TABLE IF NOT EXISTS orders (
    order_id    TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL DEFAULT 0,
    status      TEXT,
    updated_at  TEXT
)
"""
)

cur.execute(
    """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""
)

cur.execute(
    """
CREATE TABLE IF NOT EXISTS pickup_reminders (
    order_id                 TEXT PRIMARY KEY,
    last_overdue_notified_at TEXT NOT NULL
)
"""
)

cur.execute(
    """
CREATE TABLE IF NOT EXISTS order_notifications (
    user_id     INTEGER NOT NULL,
    order_id    TEXT NOT NULL,
    kind        TEXT NOT NULL,
    notified_at TEXT NOT NULL,
    PRIMARY KEY (user_id, order_id, kind)
)
"""
)

cur.execute(
    """
CREATE TABLE IF NOT EXISTS users (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id         INTEGER UNIQUE,
    phone           TEXT UNIQUE,
    login           TEXT UNIQUE NOT NULL,
    password_hash   TEXT NOT NULL,
    password_salt   TEXT NOT NULL,
    uzum_api_key    TEXT,
    shop_id         INTEGER,
    is_active       INTEGER NOT NULL DEFAULT 1,
    bootstrapped    INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    last_login_at   TEXT
)
"""
)

conn.commit()

# ──────────────────────────── Миграции ───────────────────────────────────────

def _column_exists(table: str, column: str) -> bool:
    cur.execute(f"PRAGMA table_info({table})")
    return any(row[1] == column for row in cur.fetchall())


if not _column_exists("orders", "user_id"):
    cur.execute("ALTER TABLE orders ADD COLUMN user_id INTEGER NOT NULL DEFAULT 0")
    conn.commit()

cur.execute(
    """
    INSERT OR IGNORE INTO order_notifications (user_id, order_id, kind, notified_at)
    SELECT user_id, order_id, 'new', COALESCE(updated_at, ?)
    FROM orders
    WHERE status = 'CREATED'
    """,
    (datetime.now(timezone.utc).isoformat(),),
)
conn.commit()


# ──────────────────────────── Helpers ────────────────────────────────────────

def _hash_password(password: str, salt: str) -> str:
    return hashlib.sha256((salt + password).encode("utf-8")).hexdigest()


# ──────────────────────────── Users ──────────────────────────────────────────

def create_user(login: str, password: str, phone: str | None = None, chat_id: int | None = None) -> int:
    """Создаёт пользователя, сразу привязывает chat_id если передан."""
    salt = secrets.token_hex(16)
    ph = _hash_password(password, salt)
    cur.execute(
        """
        INSERT INTO users (login, password_hash, password_salt, phone, chat_id, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (login, ph, salt, phone, chat_id, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    return cur.lastrowid


def get_user_by_login(login: str) -> sqlite3.Row | None:
    cur.execute("SELECT * FROM users WHERE login = ?", (login,))
    return cur.fetchone()


def get_user_by_chat_id(chat_id: int) -> sqlite3.Row | None:
    cur.execute("SELECT * FROM users WHERE chat_id = ?", (chat_id,))
    return cur.fetchone()


def get_user_by_phone(phone: str) -> sqlite3.Row | None:
    cur.execute("SELECT * FROM users WHERE phone = ?", (phone,))
    return cur.fetchone()


def verify_password(user: sqlite3.Row, password: str) -> bool:
    return _hash_password(password, user["password_salt"]) == user["password_hash"]


def link_chat_id(user_id: int, chat_id: int | None) -> None:
    cur.execute(
        "UPDATE users SET chat_id = ?, last_login_at = ? WHERE id = ?",
        (chat_id, datetime.now(timezone.utc).isoformat(), user_id),
    )
    conn.commit()


def set_user_api_key(user_id: int, api_key: str, shop_id: int | None = None) -> None:
    cur.execute(
        "UPDATE users SET uzum_api_key = ?, shop_id = ? WHERE id = ?",
        (api_key.strip(), shop_id, user_id),
    )
    conn.commit()


def get_all_active_users() -> list[sqlite3.Row]:
    """Все пользователи с chat_id и api_key — получают уведомления."""
    cur.execute(
        "SELECT * FROM users WHERE is_active = 1 AND chat_id IS NOT NULL AND uzum_api_key IS NOT NULL"
    )
    return cur.fetchall()


def set_user_bootstrapped(user_id: int) -> None:
    cur.execute("UPDATE users SET bootstrapped = 1 WHERE id = ?", (user_id,))
    conn.commit()


def is_user_bootstrapped(user_id: int) -> bool:
    cur.execute("SELECT bootstrapped FROM users WHERE id = ?", (user_id,))
    row = cur.fetchone()
    return bool(row and row[0])


def login_exists(login: str) -> bool:
    cur.execute("SELECT 1 FROM users WHERE login = ?", (login,))
    return cur.fetchone() is not None


def phone_exists(phone: str) -> bool:
    cur.execute("SELECT 1 FROM users WHERE phone = ?", (phone,))
    return cur.fetchone() is not None


# ──────────────────────────── Orders ─────────────────────────────────────────

def is_bootstrapped() -> bool:
    cur.execute("SELECT value FROM meta WHERE key = ?", ("bootstrapped",))
    row = cur.fetchone()
    return row is not None and row[0] == "1"


def set_bootstrapped():
    cur.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        ("bootstrapped", "1"),
    )
    conn.commit()


def get_order_status(order_id: str, user_id: int = 0):
    cur.execute(
        "SELECT status FROM orders WHERE order_id = ? AND user_id = ?",
        (order_id, user_id),
    )
    row = cur.fetchone()
    return row[0] if row else None


def upsert_order(order_id: str, status: str | None, user_id: int = 0):
    cur.execute(
        """
        INSERT OR REPLACE INTO orders (order_id, user_id, status, updated_at)
        VALUES (?, ?, ?, ?)
        """,
        (order_id, user_id, status, datetime.now().isoformat()),
    )
    conn.commit()


def mark_order_notification_sent(user_id: int, order_id: str, kind: str) -> bool:
    cur.execute(
        """
        INSERT OR IGNORE INTO order_notifications (user_id, order_id, kind, notified_at)
        VALUES (?, ?, ?, ?)
        """,
        (user_id, order_id, kind, datetime.now(timezone.utc).isoformat()),
    )
    inserted = cur.rowcount == 1
    conn.commit()
    return inserted


def clear_pickup_reminder(order_id: str):
    cur.execute("DELETE FROM pickup_reminders WHERE order_id = ?", (order_id,))
    conn.commit()


def get_pickup_reminder_sent_at(order_id: str) -> str | None:
    cur.execute(
        "SELECT last_overdue_notified_at FROM pickup_reminders WHERE order_id = ?",
        (order_id,),
    )
    row = cur.fetchone()
    return row[0] if row else None


def mark_pickup_reminder(order_id: str):
    cur.execute(
        """
        INSERT OR REPLACE INTO pickup_reminders (order_id, last_overdue_notified_at)
        VALUES (?, ?)
        """,
        (order_id, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()


def unlink_chat_id(user_id: int) -> None:
    """Отвязывает Telegram chat_id от пользователя (выход)."""
    cur.execute("UPDATE users SET chat_id = NULL WHERE id = ?", (user_id,))
    conn.commit()
