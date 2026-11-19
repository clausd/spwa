"""spwa.tokens — FastAPI router for personal API tokens.

A signed-in user creates a token here and hands it to an agent, script or MCP
client, which then sends it as `Authorization: Bearer spwa_pat_…`. Every route
guarded by get_current_user accepts it with no further changes.

Usage:
    from spwa import tokens
    app.include_router(tokens.router(get_db, dialect))

Provides:
    GET    /api-tokens          → [{id, name, prefix, scope, created_at, last_used_at, expires_at}]
    POST   /api-tokens          → {id, token, name, prefix, scope, expires_at}  (201; token shown once)
    DELETE /api-tokens/{id}     → {ok: 1}

Managing tokens requires a *session* — an API token cannot mint or revoke
tokens, so a leaked one can't entrench itself.
"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.engine import Connection

from spwa.auth import (
    API_TOKEN_SCOPES,
    api_token_prefix,
    create_api_token,
    list_api_tokens,
    make_get_current_user,
    revoke_api_token,
)
from spwa.db import SQLDialect

MAX_TOKENS_PER_USER = 50


def router(get_db, dialect: SQLDialect, *, max_ttl_days: int | None = None) -> APIRouter:
    """Build the /api-tokens router. max_ttl_days, when set, caps how long a
    token may live and makes an expiry mandatory."""
    r = APIRouter(tags=["api-tokens"])
    get_current_user = make_get_current_user(get_db)

    def _err(msg: str, status: int = 400) -> JSONResponse:
        return JSONResponse({"error": msg}, status_code=status)

    def session_user(user: dict = Depends(get_current_user)) -> dict:
        if user["_token"]["kind"] != "session":
            raise HTTPException(status_code=403, detail="Sign in to manage API tokens")
        return user

    @r.get("/api-tokens")
    async def list_tokens(user: dict = Depends(session_user),
                          db: Connection = Depends(get_db)):
        return list_api_tokens(db, user["id"])

    @r.post("/api-tokens", status_code=201)
    async def create_token(request: Request,
                           user: dict = Depends(session_user),
                           db: Connection = Depends(get_db)):
        try:
            body = await request.json()
        except Exception:
            return _err("POST with JSON body required", 400)

        name = (body.get("name") or "").strip()
        scope = body.get("scope") or "write"
        days = body.get("expires_in_days")

        if not name:
            return _err("name is required", 400)
        if scope not in API_TOKEN_SCOPES:
            return _err(f"scope must be one of {', '.join(API_TOKEN_SCOPES)}", 400)
        if days is not None and (not isinstance(days, int) or days < 1):
            return _err("expires_in_days must be a positive whole number", 400)
        if max_ttl_days:
            if days is None:
                return _err(f"expires_in_days is required (at most {max_ttl_days})", 400)
            if days > max_ttl_days:
                return _err(f"expires_in_days may be at most {max_ttl_days}", 400)
        if len(list_api_tokens(db, user["id"])) >= MAX_TOKENS_PER_USER:
            return _err(f"Too many tokens — revoke one first (limit {MAX_TOKENS_PER_USER})", 409)

        ttl = days * 86400 if days else None
        token, token_id = create_api_token(db, dialect, user["id"], name, scope=scope, ttl=ttl)
        return JSONResponse(
            {"id": token_id, "token": token, "name": name, "prefix": api_token_prefix(token),
             "scope": scope, "expires_at": int(time.time()) + ttl if ttl else None},
            status_code=201,
        )

    @r.delete("/api-tokens/{token_id}")
    async def delete_token(token_id: int,
                           user: dict = Depends(session_user),
                           db: Connection = Depends(get_db)):
        if not revoke_api_token(db, user["id"], token_id):
            return _err("No such token", 404)
        return {"ok": 1}

    return r
