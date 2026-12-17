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
    POST   /magic/request         → {ok, message}  (202; always, sends sign-in link)
    POST   /magic/consume         → {token, expires, via: "magic"}
    POST   /password              → {ok}  {password, current_password?}

Sign-up can be invite-only: pass may_join(db, email) and only addresses it
accepts can make an account; everyone who has one still signs in.

Password reset is a magic link followed by POST /password: a session that
came from a magic link less than PASSWORD_RESET_WINDOW ago may set a new
password without the old one. Otherwise current_password is required. Either
way the user's other sessions are signed out, and API tokens can't do it.

Depends on framework tables (_auth, _sessions, _email_verifications,
_magic_links, _login_attempts) — applied by `spwa deploy` before app migrations.

Routes are plain `def`: the db work and password hashing run in FastAPI's
thread pool, not on the event loop.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Annotated, Callable

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.engine import Connection

from spwa import mail
from spwa.auth import (
    check_rate_limit,
    clear_login_failures,
    configured_password_algo,
    consume_magic_link,
    create_magic_link,
    create_session,
    end_other_sessions,
    extract_bearer_token,
    generate_salt,
    generate_token,
    hash_password,
    is_recent_magic_session,
    make_get_current_user,
    make_require_session,
    normalize_email,
    record_login_failure,
    set_password,
    upgrade_password_hash,
    verify_password,
)
from spwa.db import SQLDialect, get_row
from spwa.web import json_body

PASSWORD_RESET_WINDOW = 900   # seconds a magic-link session may set a password without the old one
MIN_PASSWORD_LENGTH = 8


def router(get_db, dialect: SQLDialect, *,
           app_name: str = "spwa app",
           app_url: str = "",
           email_template: str | Path | None = None,
           magic_template: str | Path | None = None,
           magic_link_ttl: int = 900,
           require_verification: bool = True,
           may_join: Callable[[Connection, str], bool] | None = None) -> APIRouter:
    """Build a router with /login, /logout, /register, /verify_email/{token},
    and — when magic_template is supplied — /magic/request and /magic/consume.

    may_join(db, email) decides who may make a new account (invite-only
    sign-up, say); without it anyone may. People who have an account always
    sign in. /register refuses with 403; /magic/request quietly sends nothing
    (its answer stays the same, so it reveals nothing); /magic/consume refuses
    a link whose new account is no longer welcome."""
    r = APIRouter(tags=["identity"])

    def _err(msg: str, status: int = 400) -> JSONResponse:
        return JSONResponse({"error": msg}, status_code=status)

    def _known(db: Connection, email: str) -> bool:
        return db.execute(text("SELECT 1 FROM _auth WHERE email = :e"), {"e": email}).first() is not None

    @r.post("/login")
    def login(request: Request, body: dict | None = Depends(json_body),
              db: Connection = Depends(get_db)):
        if body is None:
            return _err("Missing credentials", 400)

        username = (body.get("username") or "").strip()
        password = body.get("password") or ""
        if not username or not password:
            return _err("Missing credentials", 400)

        rate_msg = check_rate_limit(db, username)
        if rate_msg:
            return _err(rate_msg, 429)

        user = get_row(db, "_auth", {"username": username})
        ok = user is not None and verify_password(password, user)

        if not ok:
            record_login_failure(db, username)
            return _err("Invalid credentials", 401)

        clear_login_failures(db, username)

        if require_verification and not user.get("email_verified"):
            return _err("Please verify your email before logging in", 403)

        # Only moment the plaintext exists — migrate the hash if the row is
        # behind the configured algorithm. Invisible to the user, no reset.
        upgrade_password_hash(db, user, password)

        token, expires = create_session(db, dialect, user["id"])
        return {"token": token, "expires": expires}

    @r.post("/logout")
    def logout(request: Request, db: Connection = Depends(get_db)):
        token = extract_bearer_token(request.headers.get("authorization"))
        if token:
            db.execute(text("DELETE FROM _sessions WHERE token = :t"), {"t": token})
        return {"ok": 1}

    @r.post("/register", status_code=201)
    def register(request: Request, body: dict | None = Depends(json_body),
                 db: Connection = Depends(get_db)):
        if body is None:
            return _err("POST with JSON body required", 400)

        username = (body.get("username") or "").strip()
        password = body.get("password") or ""
        email = (body.get("email") or "").strip()

        if not username or not password or not email:
            return _err("username, password and email are required", 400)
        if not re.match(r"\A[^@\s]+@[^@\s]+\.[^@\s]+\Z", email):
            return _err("Invalid email address", 400)
        if len(password) < MIN_PASSWORD_LENGTH:
            return _err(f"Password must be at least {MIN_PASSWORD_LENGTH} characters", 400)

        if may_join and not may_join(db, normalize_email(email)):
            return _err("Sign-up is by invitation only", 403)
        if get_row(db, "_auth", {"username": username}):
            return _err("Username already taken", 409)
        if get_row(db, "_auth", {"email": email}):
            return _err("Email already registered", 409)

        salt = generate_salt()
        algo = configured_password_algo()
        db.execute(
            text("""
                INSERT INTO _auth
                    (username, password_salt, password_hash, password_algo,
                     access_rules, email, email_verified)
                VALUES (:username, :salt, :hash, :algo, '{}', :email, 0)
            """),
            {"username": username, "salt": salt,
             "hash": hash_password(salt, password, algo), "algo": algo,
             "email": email},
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
                mail.send_template(
                    email, email_template,
                    {"username": username, "app_name": app_name, "verify_url": verify_url},
                )
            except Exception as exc:
                print(f"warning: verification email failed: {exc}")

        return JSONResponse(
            {"ok": 1, "message": "Account created. Please check your email to verify your address."},
            status_code=201,
        )

    @r.get("/verify_email/{token}")
    def verify_email(token: str, db: Connection = Depends(get_db)):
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

    # ── Magic links ──────────────────────────────────────────────────────────
    # Only mounted when the app supplies a template; without one there would be
    # no way to deliver the link, and a silently-dead endpoint is worse than none.

    if magic_template:

        @r.post("/magic/request", status_code=202)
        def magic_request(request: Request, body: dict | None = Depends(json_body),
                          db: Connection = Depends(get_db)):
            if body is None:
                return _err("POST with JSON body required", 400)

            email = normalize_email(body.get("email") or "")

            # Rate-limit on the email address, reusing the same backoff table
            # as /login. Keyed with a prefix so a magic-link flood can't lock
            # someone out of password login, and vice versa.
            rate_key = f"magic:{email}"
            rate_msg = check_rate_limit(db, rate_key)
            if rate_msg:
                return _err(rate_msg, 429)

            # Always answer 202 with the same body, whether or not the address
            # is known — otherwise this endpoint becomes an account oracle.
            accepted = JSONResponse(
                {"ok": 1, "message": "If that address exists, a sign-in link is on its way."},
                status_code=202,
            )

            if may_join and not _known(db, email) and not may_join(db, email):
                return accepted   # not invited: same answer, nothing sent

            try:
                token = create_magic_link(db, dialect, email, ttl=magic_link_ttl)
            except ValueError:
                return accepted   # malformed address: still no signal to the caller

            record_login_failure(db, rate_key)

            base_url = (
                app_url
                or request.headers.get("origin")
                or f"http://{request.headers.get('host', 'localhost')}"
            )
            magic_url = f"{base_url}/?magic={token}"

            try:
                mail.send_template(
                    email, magic_template,
                    {"email": email, "app_name": app_name, "magic_url": magic_url,
                     "minutes": str(magic_link_ttl // 60)},
                )
            except Exception as exc:
                print(f"warning: magic link email failed: {exc}")

            return accepted

        @r.post("/magic/consume")
        def magic_consume(request: Request, body: dict | None = Depends(json_body),
                          db: Connection = Depends(get_db)):
            if body is None:
                return _err("POST with JSON body required", 400)

            token = (body.get("token") or "").strip()
            if not token:
                return _err("token is required", 400)

            if may_join:
                link = db.execute(text("SELECT email FROM _magic_links WHERE token = :t"),
                                  {"t": token}).mappings().first()
                if link and not _known(db, link["email"]) and not may_join(db, link["email"]):
                    return _err("Invalid or expired sign-in link", 400)

            user = consume_magic_link(db, dialect, token)
            if not user:
                return _err("Invalid or expired sign-in link", 400)

            clear_login_failures(db, f"magic:{user['email']}")

            session, expires = create_session(db, dialect, user["id"], via="magic")
            return {"token": session, "expires": expires, "via": "magic"}

    # ── Password change / reset ──────────────────────────────────────────────

    session_user = make_require_session(make_get_current_user(get_db))

    @r.post("/password")
    def change_password(request: Request, body: dict | None = Depends(json_body),
                        user: dict = Depends(session_user),
                        db: Connection = Depends(get_db)):
        if body is None:
            return _err("POST with JSON body required", 400)
        password = body.get("password") or ""
        current = body.get("current_password") or ""
        if len(password) < MIN_PASSWORD_LENGTH:
            return _err(f"Password must be at least {MIN_PASSWORD_LENGTH} characters", 400)

        token = extract_bearer_token(request.headers.get("authorization"))
        if current:
            rate_msg = check_rate_limit(db, user["username"])
            if rate_msg:
                return _err(rate_msg, 429)
            if not verify_password(current, user):
                record_login_failure(db, user["username"])
                return _err("Current password is wrong", 403)
            clear_login_failures(db, user["username"])
        elif not is_recent_magic_session(db, dialect, token, PASSWORD_RESET_WINDOW):
            return _err("current_password is required — or sign in with an email link to reset it", 403)

        set_password(db, user["id"], password)
        end_other_sessions(db, user["id"], token)
        return {"ok": 1}

    return r


def get_current_user(get_db):
    """Convenience: returns the auth.py factory. Alias for clarity in app code."""
    return make_get_current_user(get_db)
