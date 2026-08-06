"""spwa.identity — FastAPI router for user identity (email-loop signup + login).

Usage:
    from fastapi import FastAPI
    from spwa import db, identity

    engine, dialect = db.make_engine()
    get_db = db.get_db_dependency(engine)

    app = FastAPI()
    app.include_router(identity.router(get_db, dialect, app_url="https://myapp.com"))

Provides:
    POST   /login                 → {token, expires}
    POST   /logout                → {ok: 1}
    POST   /register              → {ok, message}  (201; sends verification email)
    GET    /verify_email/{token}  → {ok, message}

Depends on framework tables (_auth, _sessions, _email_verifications,
_login_attempts) — applied by `spwa deploy` before app migrations.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.engine import Connection

from spwa import mail
from spwa.auth import (
    check_rate_limit,
    clear_login_failures,
    extract_bearer_token,
    generate_salt,
    generate_token,
    hash_password,
    make_get_current_user,
    record_login_failure,
)
from spwa.db import SQLDialect, get_row


def router(get_db, dialect: SQLDialect, *,
           app_name: str = "spwa app",
           app_url: str = "",
           email_template: str | Path | None = None,
           require_verification: bool = True) -> APIRouter:
    """Build a router with /login, /logout, /register, /verify_email/{token}."""
    r = APIRouter(tags=["identity"])

    def _err(msg: str, status: int = 400) -> JSONResponse:
        return JSONResponse({"error": msg}, status_code=status)

    @r.post("/login")
    async def login(request: Request, db: Connection = Depends(get_db)):
        try:
            body = await request.json()
        except Exception:
            return _err("Missing credentials", 400)

        username = (body.get("username") or "").strip()
        password = body.get("password") or ""
        if not username or not password:
            return _err("Missing credentials", 400)

        rate_msg = check_rate_limit(db, username)
        if rate_msg:
            return _err(rate_msg, 429)

        user = get_row(db, "_auth", {"username": username})
        salt = user["password_salt"] if user else "0" * 32
        ok = user is not None and hash_password(salt, password) == user["password_hash"]

        if not ok:
            record_login_failure(db, username)
            return _err("Invalid credentials", 401)

        clear_login_failures(db, username)

        if require_verification and not user.get("email_verified"):
            return _err("Please verify your email before logging in", 403)

        token = generate_token()
        expires = int(time.time()) + 86400 * 7
        db.execute(
            text(f"""
                INSERT INTO _sessions (token, user_id, expires_at)
                VALUES (:token, :user_id, {dialect.from_unixtime(':expires')})
            """),
            {"token": token, "user_id": user["id"], "expires": expires},
        )
        return {"token": token, "expires": expires}

    @r.post("/logout")
    async def logout(request: Request, db: Connection = Depends(get_db)):
        token = extract_bearer_token(request.headers.get("authorization"))
        if token:
            db.execute(text("DELETE FROM _sessions WHERE token = :t"), {"t": token})
        return {"ok": 1}

    @r.post("/register", status_code=201)
    async def register(request: Request, db: Connection = Depends(get_db)):
        try:
            body = await request.json()
        except Exception:
            return _err("POST with JSON body required", 400)

        username = (body.get("username") or "").strip()
        password = body.get("password") or ""
        email = (body.get("email") or "").strip()

        if not username or not password or not email:
            return _err("username, password and email are required", 400)
        if not re.match(r"\A[^@\s]+@[^@\s]+\.[^@\s]+\Z", email):
            return _err("Invalid email address", 400)
        if len(password) < 8:
            return _err("Password must be at least 8 characters", 400)

        if get_row(db, "_auth", {"username": username}):
            return _err("Username already taken", 409)
        if get_row(db, "_auth", {"email": email}):
            return _err("Email already registered", 409)

        salt = generate_salt()
        db.execute(
            text("""
                INSERT INTO _auth
                    (username, password_salt, password_hash, access_rules, email, email_verified)
                VALUES (:username, :salt, :hash, '{}', :email, 0)
            """),
            {"username": username, "salt": salt,
             "hash": hash_password(salt, password), "email": email},
        )
        user_id = db.execute(
            text("SELECT id FROM _auth WHERE username = :u"), {"u": username}
        ).scalar()

        vtoken = generate_token()
        db.execute(text("DELETE FROM _email_verifications WHERE user_id = :uid"),
                   {"uid": user_id})
        db.execute(
            text(f"""
                INSERT INTO _email_verifications (user_id, token, expires_at)
                VALUES (:uid, :token, {dialect.from_unixtime(':exp')})
            """),
            {"uid": user_id, "token": vtoken, "exp": int(time.time()) + 86400},
        )

        base_url = (
            app_url
            or request.headers.get("origin")
            or f"http://{request.headers.get('host', 'localhost')}"
        )
        verify_url = f"{base_url}/?verify={vtoken}"

        if email_template:
            try:
                await asyncio.to_thread(
                    mail.send_template, email, email_template,
                    {"username": username, "app_name": app_name, "verify_url": verify_url},
                )
            except Exception as exc:
                print(f"warning: verification email failed: {exc}")

        return JSONResponse(
            {"ok": 1, "message": "Account created. Please check your email to verify your address."},
            status_code=201,
        )

    @r.get("/verify_email/{token}")
    async def verify_email(token: str, db: Connection = Depends(get_db)):
        row = db.execute(
            text(f"""
                SELECT user_id
                FROM   _email_verifications
                WHERE  token = :token
                  AND  expires_at > {dialect.now()}
            """),
            {"token": token},
        ).mappings().first()

        if not row:
            return _err("Invalid or expired verification link", 400)

        db.execute(text("UPDATE _auth SET email_verified = 1 WHERE id = :uid"),
                   {"uid": row["user_id"]})
        db.execute(text("DELETE FROM _email_verifications WHERE token = :token"),
                   {"token": token})
        return {"ok": 1, "message": "Email verified. You can now log in."}

    return r


def get_current_user(get_db):
    """Convenience: returns the auth.py factory. Alias for clarity in app code."""
    return make_get_current_user(get_db)
