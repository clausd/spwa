"""spwa.mcp — a remote MCP endpoint exposing the tasks an app chooses to give agents.

Not the full API: only functions the app lists in its interface definition,
`<pkg>/agent.py`, marked with @mcp.tool. The function name is the tool name,
the docstring its description, and the type hints its input schema.

    # myapp/agent.py
    \"\"\"Today: a daily todo list. Instructions shown to the agent on connect.\"\"\"
    from spwa import mcp

    @mcp.tool(scope="read")
    def list_todos(db, user, day: str | None = None) -> list[dict]:
        \"\"\"The user's todos for one day (YYYY-MM-DD, default today).\"\"\"
        ...

    @mcp.tool(scope="write")
    def add_todo(db, user, text: str) -> dict:
        \"\"\"Add a todo for today.\"\"\"
        ...

    # myapp/main.py
    from spwa import mcp
    from myapp import agent
    app.include_router(mcp.router(get_db, agent, name="myapp"))

Provides:
    POST /mcp   MCP Streamable HTTP, stateless, JSON responses (no SSE stream)
    GET  /mcp   405 — there is no server-initiated stream

Auth is a personal API token (spwa.tokens) as `Authorization: Bearer spwa_pat_…`;
session tokens are refused. Every MCP call is a POST, so the read-only rule in
get_current_user (GET/HEAD/OPTIONS only) cannot apply here. Instead scope is
checked per tool: a read token does not see write tools and cannot call them.

A tool gets the request's db connection and the user row (with "_token", as
from get_current_user). Raise mcp.ToolError("…") to tell the agent what went
wrong; the message is shown to it, and the transaction is rolled back. So is
an HTTPException's detail, such as spwa.workspaces.require's refusal. Any
other exception is rolled back too, logged, and reported as an internal error.
Writes to tables the app tracks (spwa.history) are attributed to the user with
channel "mcp" and the token that made them.
"""
from __future__ import annotations

import inspect
import json
import logging
import typing
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from pydantic import ConfigDict, ValidationError, create_model
from sqlalchemy.engine import Connection

from spwa import history
from spwa.auth import (
    API_TOKEN_PREFIX, API_TOKEN_SCOPES, extract_bearer_token, resolve_api_token, token_info,
)

log = logging.getLogger("spwa.mcp")

# Newest first; a client asking for one of these gets it back, anything else gets the newest.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")

# JSON-RPC error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602

_TOOL_ATTR = "__spwa_mcp_tool__"


class ToolError(Exception):
    """Raise from a tool to report a failure the agent should see and can act on."""


class Tool:
    def __init__(self, fn: Callable, scope: str, name: str | None, description: str | None):
        self.fn = fn
        self.scope = scope
        self.name = name or fn.__name__
        self.description = description or inspect.cleandoc(fn.__doc__ or "")
        self.args_model = _args_model(fn, self.name)

    def describe(self) -> dict:
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": schema,
            "annotations": {"readOnlyHint": self.scope == "read"},
        }


def tool(fn: Callable | None = None, *, scope: str = "write",
         name: str | None = None, description: str | None = None):
    """Mark a function in agent.py as an MCP tool. scope is "read" or "write";
    it defaults to "write" so a tool that changes data can't be marked read by omission."""
    if scope not in API_TOKEN_SCOPES:
        raise ValueError(f"scope must be one of {', '.join(API_TOKEN_SCOPES)}")

    def mark(f: Callable) -> Callable:
        setattr(f, _TOOL_ATTR, Tool(f, scope, name, description))
        return f

    return mark(fn) if fn is not None else mark


def _args_model(fn: Callable, tool_name: str):
    """A pydantic model of fn's parameters after (db, user)."""
    params = list(inspect.signature(fn).parameters.values())
    if len(params) < 2:
        raise TypeError(f"MCP tool {tool_name} must take (db, user, ...)")
    hints = typing.get_type_hints(fn)
    fields = {}
    for p in params[2:]:
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            raise TypeError(f"MCP tool {tool_name} may not take *args or **kwargs")
        default = ... if p.default is p.empty else p.default
        fields[p.name] = (hints.get(p.name, Any), default)
    return create_model(f"{tool_name}_args", __config__=ConfigDict(extra="forbid"), **fields)


def collect_tools(module) -> dict[str, Tool]:
    """Every @tool-marked function in module, by tool name."""
    tools: dict[str, Tool] = {}
    for obj in vars(module).values():
        t = getattr(obj, _TOOL_ATTR, None)
        if isinstance(t, Tool):
            if t.name in tools:
                raise ValueError(f"Two MCP tools are named {t.name}")
            tools[t.name] = t
    return tools


_UNPARSEABLE = object()


async def _message(request: Request):
    """The raw JSON-RPC message; async so the route itself can stay a plain def."""
    try:
        return json.loads(await request.body())
    except ValueError:
        return _UNPARSEABLE


def router(get_db, module, *, name: str = "spwa-app", version: str = "0.1.0",
           instructions: str | None = None, path: str = "/mcp") -> APIRouter:
    """Build the /mcp router from the @tool functions in module (the app's agent.py).
    instructions default to the module's docstring."""
    tools = collect_tools(module)
    if instructions is None:
        instructions = inspect.cleandoc(module.__doc__ or "") or None
    r = APIRouter(tags=["mcp"])

    def _rpc_result(msg_id, result) -> dict:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _rpc_error(msg_id, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}

    def _unauthorized(message: str) -> JSONResponse:
        return JSONResponse({"error": message}, status_code=401,
                            headers={"WWW-Authenticate": 'Bearer realm="mcp"'})

    def _visible(scope: str) -> list[Tool]:
        return [t for t in tools.values() if scope == "write" or t.scope == "read"]

    def _call_tool(db: Connection, user: dict, msg_id, params: dict) -> dict:
        t = tools.get(params.get("name"))
        if t is None:
            return _rpc_error(msg_id, INVALID_PARAMS, f"Unknown tool: {params.get('name')}")
        if t.scope == "write" and user["_token"]["scope"] != "write":
            return _rpc_error(msg_id, INVALID_PARAMS,
                              f"{t.name} needs a write token; this API token is read-only")

        def failed(text: str) -> dict:
            return _rpc_result(msg_id, {"content": [{"type": "text", "text": text}], "isError": True})

        try:
            args = t.args_model.model_validate(params.get("arguments") or {})
        except ValidationError as e:
            return failed(f"Invalid arguments: {e}")

        try:
            value = t.fn(db, user, **{k: getattr(args, k) for k in type(args).model_fields})
        except ToolError as e:
            db.rollback()
            return failed(str(e))
        except HTTPException as e:  # e.g. workspaces.require refusing access
            db.rollback()
            return failed(str(e.detail))
        except Exception:
            db.rollback()
            log.exception("MCP tool %s failed", t.name)
            return failed("Internal error")

        value = jsonable_encoder(value)
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        result: dict = {"content": [{"type": "text", "text": text}], "isError": False}
        if isinstance(value, dict):
            result["structuredContent"] = value
        return _rpc_result(msg_id, result)

    def _handle(db: Connection, authorization: str | None, msg: dict):
        token = extract_bearer_token(authorization)
        if not token or not token.startswith(API_TOKEN_PREFIX):
            return _unauthorized("An API token (spwa_pat_…) is required")
        found = resolve_api_token(db, token)
        if not found:
            return _unauthorized("Unknown or expired API token")
        user, tok = found
        user["_token"] = token_info(tok)
        history.set_actor(db, user, channel="mcp")

        method, msg_id = msg.get("method"), msg.get("id")
        params = msg.get("params") or {}
        if "id" not in msg:
            return Response(status_code=202)  # notification, e.g. notifications/initialized
        if not isinstance(params, dict):
            return _rpc_error(msg_id, INVALID_PARAMS, "params must be an object")

        if method == "initialize":
            asked = params.get("protocolVersion")
            result = {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": name, "version": version},
            }
            if instructions:
                result["instructions"] = instructions
            return _rpc_result(msg_id, result)
        if method == "ping":
            return _rpc_result(msg_id, {})
        if method == "tools/list":
            return _rpc_result(msg_id, {"tools": [t.describe() for t in _visible(tok["scope"])]})
        if method == "tools/call":
            return _call_tool(db, user, msg_id, params)
        return _rpc_error(msg_id, METHOD_NOT_FOUND, f"Method not found: {method}")

    # A plain def, so FastAPI runs the synchronous db work in its thread pool.
    @r.post(path)
    def mcp_post(request: Request, msg=Depends(_message), db: Connection = Depends(get_db)):
        if msg is _UNPARSEABLE:
            return JSONResponse(_rpc_error(None, PARSE_ERROR, "Parse error"), status_code=400)
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return JSONResponse(_rpc_error(None, INVALID_REQUEST,
                                           "Expected one JSON-RPC 2.0 message (no batches)"),
                                status_code=400)
        out = _handle(db, request.headers.get("authorization"), msg)
        return out if isinstance(out, Response) else JSONResponse(out)

    @r.get(path)
    async def mcp_get():
        return Response(status_code=405, headers={"Allow": "POST"})

    return r
