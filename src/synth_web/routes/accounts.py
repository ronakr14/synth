"""Sign-in and user administration."""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from synth_web import auth
from synth_web.auth import User, admin_user, current_user

router = APIRouter(prefix="/api")


class Credentials(BaseModel):
    username: str
    password: str


class NewUser(Credentials):
    is_admin: bool = False


class UserChange(BaseModel):
    active: bool | None = None
    is_admin: bool | None = None
    password: str | None = None


def _public(user: User) -> dict:
    return {"username": user.username, "is_admin": user.is_admin}


@router.post("/login")
def login(body: Credentials, request: Request, response: Response) -> dict:
    state = request.app.state
    key = (body.username.casefold(), request.client.host if request.client else "")
    state.limiter.check(key)
    token = auth.login(state.db, body.username, body.password)
    if not token:
        state.limiter.failed(key)
        raise HTTPException(401, "Wrong username or password")
    state.limiter.succeeded(key)
    response.set_cookie(
        auth.COOKIE, token, max_age=auth.SESSION_SECONDS, httponly=True, samesite="strict", secure=state.secure_cookies,
    )
    row = state.db.one("SELECT username, is_admin FROM users WHERE username = ?", body.username)
    return {"username": row["username"], "is_admin": bool(row["is_admin"])}


@router.post("/logout")
def logout(request: Request, response: Response, user: User = Depends(current_user)) -> dict:
    auth.logout(request.app.state.db, request.cookies[auth.COOKIE])
    response.delete_cookie(auth.COOKIE)
    return {}


@router.get("/me")
def me(user: User = Depends(current_user)) -> dict:
    return _public(user)


@router.get("/users")
def list_users(request: Request, _: User = Depends(admin_user)) -> list[dict]:
    rows = request.app.state.db.query("SELECT id, username, is_admin, active FROM users ORDER BY username")
    return [{**r, "is_admin": bool(r["is_admin"]), "active": bool(r["active"])} for r in rows]


@router.post("/users")
def create_user(body: NewUser, request: Request, _: User = Depends(admin_user)) -> dict:
    username = body.username.strip()
    if not username:
        raise HTTPException(400, "Username is required")
    try:
        request.app.state.db.execute(
            "INSERT INTO users (username, pw_hash, is_admin) VALUES (?, ?, ?)",
            username, auth.hash_password(body.password), int(body.is_admin),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, f"User '{username}' already exists") from exc
    return {}


@router.patch("/users/{user_id}")
def change_user(user_id: int, body: UserChange, request: Request, admin: User = Depends(admin_user)) -> dict:
    db = request.app.state.db
    if not db.one("SELECT id FROM users WHERE id = ?", user_id):
        raise HTTPException(404, "User not found")
    if user_id == admin.id and (body.active is False or body.is_admin is False):
        raise HTTPException(400, "You cannot disable or demote your own account")
    if body.password is not None:
        try:
            db.execute("UPDATE users SET pw_hash = ? WHERE id = ?", auth.hash_password(body.password), user_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if body.active is not None:
        db.execute("UPDATE users SET active = ? WHERE id = ?", int(body.active), user_id)
    if body.is_admin is not None:
        db.execute("UPDATE users SET is_admin = ? WHERE id = ?", int(body.is_admin), user_id)
    if body.password is not None or body.active is False:
        db.execute("DELETE FROM sessions WHERE user_id = ?", user_id)
    return {}
