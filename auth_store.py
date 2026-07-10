"""
auth_store.py — optional multi-user auth (SQLite).

Enable with FORGECAD_AUTH=1. When off, UI behaves as before (open local tool).
Passwords: stdlib hashlib.scrypt. Sessions: random token cookies.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent
_DEFAULT_DB = ROOT / "data" / "forgecad_users.db"


def auth_enabled() -> bool:
    return os.environ.get("FORGECAD_AUTH", "0") in ("1", "true", "True", "yes")


def db_path() -> str:
    return os.environ.get("FORGECAD_AUTH_DB", str(_DEFAULT_DB))


def connect() -> sqlite3.Connection:
    p = Path(db_path())
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            created_at REAL NOT NULL,
            is_admin INTEGER DEFAULT 0
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            username TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(id)
        )"""
    )
    conn.commit()
    return conn


def _hash_password(password: str, salt: bytes = None) -> tuple:
    salt = salt or secrets.token_bytes(16)
    h = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32
    )
    return h.hex(), salt.hex()


def verify_password(password: str, password_hash: str, salt_hex: str) -> bool:
    try:
        salt = bytes.fromhex(salt_hex)
        h, _ = _hash_password(password, salt)
        return secrets.compare_digest(h, password_hash)
    except Exception:
        return False


def ensure_admin_seed() -> Optional[str]:
    """Create admin from env if no users. Returns username or None."""
    conn = connect()
    n = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
    if n > 0:
        return None
    user = os.environ.get("FORGECAD_ADMIN_USER", "admin")
    pw = os.environ.get("FORGECAD_ADMIN_PASSWORD", "forgecad")
    ph, salt = _hash_password(pw)
    conn.execute(
        "INSERT INTO users (username, password_hash, salt, created_at, is_admin) VALUES (?,?,?,?,1)",
        (user, ph, salt, time.time()),
    )
    conn.commit()
    return user


def create_user(username: str, password: str, *, is_admin: bool = False) -> dict:
    username = (username or "").strip().lower()
    if not username or len(username) < 2:
        raise ValueError("username too short")
    if not password or len(password) < 4:
        raise ValueError("password too short")
    conn = connect()
    ph, salt = _hash_password(password)
    try:
        cur = conn.execute(
            "INSERT INTO users (username, password_hash, salt, created_at, is_admin) VALUES (?,?,?,?,?)",
            (username, ph, salt, time.time(), 1 if is_admin else 0),
        )
        conn.commit()
        return {"id": cur.lastrowid, "username": username}
    except sqlite3.IntegrityError:
        raise ValueError("username already exists")


def authenticate(username: str, password: str) -> Optional[dict]:
    conn = connect()
    row = conn.execute(
        "SELECT * FROM users WHERE username = ?",
        ((username or "").strip().lower(),),
    ).fetchone()
    if not row:
        return None
    if not verify_password(password, row["password_hash"], row["salt"]):
        return None
    return {"id": row["id"], "username": row["username"], "is_admin": bool(row["is_admin"])}


def create_session(user: dict, ttl_hours: float = 72) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    conn = connect()
    conn.execute(
        "INSERT INTO sessions (token, user_id, username, created_at, expires_at) VALUES (?,?,?,?,?)",
        (token, user["id"], user["username"], now, now + ttl_hours * 3600),
    )
    conn.commit()
    return token


def session_user(token: str) -> Optional[dict]:
    if not token:
        return None
    conn = connect()
    row = conn.execute(
        "SELECT * FROM sessions WHERE token = ?", (token,)
    ).fetchone()
    if not row:
        return None
    if row["expires_at"] < time.time():
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        conn.commit()
        return None
    return {
        "id": row["user_id"],
        "username": row["username"],
        "token": token,
    }


def destroy_session(token: str) -> None:
    if not token:
        return
    conn = connect()
    conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
    conn.commit()


# Seed on import when auth enabled (fail-open)
if auth_enabled():
    try:
        ensure_admin_seed()
    except Exception:
        pass
