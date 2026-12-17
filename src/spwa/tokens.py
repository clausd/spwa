"""spwa.tokens — FastAPI router for personal API tokens.

A signed-in user creates a token here and hands it to an agent, script or MCP
client, which then sends it as `Authorization: Bearer spwa_pat_…`. Every route
guarded by get_current_user accepts it with no further changes.

Usage:
    from spwa import tokens
    app.include_router(tokens.router(get_db, dialect))

Provides:
    GET    /api-tokens          → [{id, name, prefix, scope, workspace_id, created_at, last_used_at, expires_at}]
    POST   /api-tokens          → {id, token, name, prefix, scope, workspace_id, expires_at}  (201; token shown once)
                                  {name, scope?, expires_in_days?, workspace_id?}
    DELETE /api-tokens/{id}     → {ok: 1}

workspace_id narrows the token to one workspace the user belongs to (see
spwa.workspaces); without it the token reaches every workspace the user does.

Managing tokens requires a *session* — an API token cannot mint or revoke
tokens, so a leaked one can't entrench itself.
"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy.engine import Connection

from spwa.auth import (
    API_TOKEN_SCOPES,
    api_token_prefix,
    create_api_token,
    list_api_tokens,
    make_get_current_user,
    make_require_session,
    revoke_api_token,
)
from spwa.db import SQLDialect
from spwa.web import json_body
from spwa.workspaces import member_role

MAX_TOKENS_PER_USER = 50


def router(get_db, dialect: SQLDialect, *, max_ttl_days: int | None = None) -> APIRouter:
    """Build the /api-tokens router. max_ttl_days, when set, caps how long a
    token may live and makes an expiry mandatory."""
    r = APIRouter(tags=["api-tokens"])
    session_user = make_require_session(make_get_current_user(get_db))

    def _err(msg: str, status: int = 400) -> JSONResponse:
        return JSONResponse({"error": msg}, status_code=status)

    @r.get("/api-tokens")
    def list_tokens(user: dict = Depends(session_user),
                    db: Connection = Depends(get_db)):
        return list_api_tokens(db, user["id"])

    @r.post("/api-tokens", status_code=201)
    def create_token(body: dict | None = Depends(json_body),
                     user: dict = Depends(session_user),
                     db: Connection = Depends(get_db)):
        if body is None:
            return _err("POST with JSON body required", 400)

        name = (body.get("name") or "").strip()
        scope = body.get("scope") or "write"
        days = body.get("expires_in_days")
        workspace_id = body.get("workspace_id")

        if not name:
            return _err("name is required", 400)
        if scope not in API_TOKEN_SCOPES:
            return _err(f"scope must be one of {', '.join(API_TOKEN_SCOPES)}", 400)
        if days is not None and (not isinstance(days, int) or days < 1):
            return _err("expires_in_days must be a positive whole number", 400)
        if workspace_id is not None and (
                not isinstance(workspace_id, int) or isinstance(workspace_id, bool)
                or member_role(db, workspace_id, user["id"]) is None):
            return _err("workspace_id must be a workspace you belong to", 400)
        if max_ttl_days:
            if days is None:
                return _err(f"expires_in_days is required (at most {max_ttl_days})", 400)
            if days > max_ttl_days:
                return _err(f"expires_in_days may be at most {max_ttl_days}", 400)
        if len(list_api_tokens(db, user["id"])) >= MAX_TOKENS_PER_USER:
            return _err(f"Too many tokens — revoke one first (limit {MAX_TOKENS_PER_USER})", 409)

        ttl = days * 86400 if days else None
        token, token_id = create_api_token(db, dialect, user["id"], name, scope=scope, ttl=ttl,
                                           workspace_id=workspace_id)
        return JSONResponse(
            {"id": token_id, "token": token, "name": name, "prefix": api_token_prefix(token),
             "scope": scope, "workspace_id": workspace_id, "expires_at": int(time.time()) + ttl if ttl else None},
            status_code=201,
        )

    @r.delete("/api-tokens/{token_id}")
    def delete_token(token_id: int,
                     user: dict = Depends(session_user),
                     db: Connection = Depends(get_db)):
        if not revoke_api_token(db, user["id"], token_id):
            return _err("No such token", 404)
        return {"ok": 1}

    return r
