"""Built-in user accounts: argon2 password hashes and server-side sessions."""
from __future__ import annotations

import hashlib
import secrets
import time
from collections import defaultdict
from dataclasses import dataclass

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, InvalidHashError
from fastapi import Depends, HTTPException, Request

from synth_web.db import Database

COOKIE = "synth_session"
SESSION_SECONDS = 12 * 3600
MIN_PASSWORD = 10
MAX_FAILURES = 5
LOCKOUT_SECONDS = 300

_hasher = PasswordHasher()
# verified against when the user does not exist, so both cases take the same time
_DUMMY_HASH = _hasher.hash(secrets.token_hex(16))


@dataclass(frozen=True)
class User:
    id: int
    username: str
    is_admin: bool


def hash_password(password: str) -> str:
    """Hash ``password``; ValueError if it is too short."""
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"Password must be at least {MIN_PASSWORD} characters")
    return _hasher.hash(password)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class LoginLimiter:
    """Blocks a (username, address) pair for a while after repeated failures. In memory only."""

    def __init__(self) -> None:
        self._failures: dict[tuple[str, str], list[float]] = defaultdict(list)

    def check(self, key: tuple[str, str]) -> None:
        recent = [t for t in self._failures.get(key, []) if time.monotonic() - t < LOCKOUT_SECONDS]
        self._failures[key] = recent
        if len(recent) >= MAX_FAILURES:
            raise HTTPException(429, "Too many failed sign-ins. Try again in a few minutes.")

    def failed(self, key: tuple[str, str]) -> None:
        self._failures[key].append(time.monotonic())

    def succeeded(self, key: tuple[str, str]) -> None:
        self._failures.pop(key, None)


def login(db: Database, username: str, password: str) -> str | None:
    """A new session token, or None if the username or password is wrong or the user is disabled."""
    row = db.one("SELECT * FROM users WHERE username = ?", username)
    try:
        _hasher.verify(row["pw_hash"] if row else _DUMMY_HASH, password)
    except (Argon2Error, InvalidHashError):
        return None
    if not row or not row["active"]:
        return None
    token = secrets.token_urlsafe(32)
    db.execute("DELETE FROM sessions WHERE expires < ?", time.time())
    db.execute(
        "INSERT INTO sessions (token_hash, user_id, expires) VALUES (?, ?, ?)",
        _token_hash(token), row["id"], time.time() + SESSION_SECONDS,
    )
    return token


def logout(db: Database, token: str) -> None:
    db.execute("DELETE FROM sessions WHERE token_hash = ?", _token_hash(token))


def current_user(request: Request) -> User:
    """Dependency: the signed-in user, else 401."""
    token = request.cookies.get(COOKIE)
    row = token and request.app.state.db.one(
        "SELECT u.id, u.username, u.is_admin FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.token_hash = ? AND s.expires > ? AND u.active = 1",
        _token_hash(token), time.time(),
    )
    if not row:
        raise HTTPException(401, "Sign in required")
    return User(row["id"], row["username"], bool(row["is_admin"]))


def admin_user(user: User = Depends(current_user)) -> User:
    """Dependency: the signed-in user if they are an admin, else 403."""
    if not user.is_admin:
        raise HTTPException(403, "Administrator access required")
    return user
