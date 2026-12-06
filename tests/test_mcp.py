"""
spwa.mcp — the /mcp endpoint built from an app's agent.py.

Like test_api_tokens.py this needs a local postgres reachable via peer auth:
auth goes through _api_tokens.
"""
import subprocess
import sys
import types
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR / "src"))

from spwa import auth, db, mcp  # noqa: E402

DB_NAME = "spwa_mcp_test"


@pytest.fixture(scope="module")
def engine():
    subprocess.run(["dropdb", "--if-exists", DB_NAME], check=True)
    subprocess.run(["createdb", DB_NAME], check=True)
    subprocess.run(
        ["psql", "-q", DB_NAME, "-f", str(BASE_DIR / "src/spwa/sql/framework-postgres.sql")],
        check=True, stdout=subprocess.DEVNULL,
    )
    eng, dialect = db.make_engine(f"postgresql:///{DB_NAME}")
    eng.dialect_helper = dialect
    with eng.begin() as c:
        c.execute(text("CREATE TABLE notes (id SERIAL PRIMARY KEY, user_id INT, body TEXT)"))
    yield eng
    eng.dispose()
    subprocess.run(["dropdb", "--if-exists", DB_NAME], check=True)


@pytest.fixture(autouse=True)
def clean(engine):
    with engine.begin() as c:
        c.execute(text("DELETE FROM notes"))
        c.execute(text("DELETE FROM _api_tokens"))
        c.execute(text("DELETE FROM _sessions"))
        c.execute(text("DELETE FROM _auth"))
    yield


def _agent_module():
    """Stands in for an app's agent.py."""
    m = types.ModuleType("fake_agent")
    m.__doc__ = "Notes app. Keep notes short."

    @mcp.tool(scope="read")
    def list_notes(db, user, limit: int = 10) -> list[dict]:
        """The user's notes, newest first."""
        rows = db.execute(text("SELECT id, body FROM notes WHERE user_id = :u ORDER BY id DESC LIMIT :n"),
                          {"u": user["id"], "n": limit}).mappings().all()
        return [dict(r) for r in rows]

    @mcp.tool(scope="read")
    def whoami(db, user) -> dict:
        """Who the token belongs to."""
        return {"username": user["username"], "at": datetime(2026, 1, 1)}

    @mcp.tool(scope="write")
    def add_note(db, user, body: str) -> dict:
        """Add a note."""
        if not body.strip():
            raise mcp.ToolError("A note needs some text")
        db.execute(text("INSERT INTO notes (user_id, body) VALUES (:u, :b)"),
                   {"u": user["id"], "b": body})
        if body == "boom":
            raise RuntimeError("kaboom")
        return {"ok": 1}

    def helper():  # not a tool
        pass

    m.list_notes, m.whoami, m.add_note, m.helper = list_notes, whoami, add_note, helper
    return m


def _user(engine, name="alice"):
    with engine.begin() as c:
        c.execute(text("""
            INSERT INTO _auth (username, password_salt, password_hash, access_rules, email, email_verified)
            VALUES (:u, 's', 'h', '{}', :e, 1)
        """), {"u": name, "e": f"{name}@example.com"})
        uid = c.execute(text("SELECT id FROM _auth WHERE username = :u"), {"u": name}).scalar()
        session = auth.generate_token()
        c.execute(text("""
            INSERT INTO _sessions (token, user_id, expires_at)
            VALUES (:t, :uid, CURRENT_TIMESTAMP + INTERVAL '1 day')
        """), {"t": session, "uid": uid})
    return uid, session


def _token(engine, uid, scope="write"):
    with engine.begin() as c:
        tok, _ = auth.create_api_token(c, engine.dialect_helper, uid, "agent", scope=scope)
    return tok


@pytest.fixture
def client(engine):
    app = FastAPI()
    app.include_router(mcp.router(db.get_db_dependency(engine), _agent_module(), name="notes"))
    return TestClient(app)


def _rpc(client, token, method, params=None, msg_id=1):
    msg = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        msg["params"] = params
    return client.post("/mcp", json=msg, headers={"Authorization": f"Bearer {token}"})


def _call(client, token, name, arguments=None):
    return _rpc(client, token, "tools/call", {"name": name, "arguments": arguments or {}}).json()


# ── auth ─────────────────────────────────────────────────────────────────────

def test_no_token_is_401_with_challenge(client):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401
    assert r.headers["www-authenticate"].startswith("Bearer")


def test_session_token_is_refused(client, engine):
    _, session = _user(engine)
    assert _rpc(client, session, "ping").status_code == 401


def test_unknown_api_token_is_refused(client, engine):
    _user(engine)
    assert _rpc(client, "spwa_pat_" + "0" * 64, "ping").status_code == 401


# ── protocol ─────────────────────────────────────────────────────────────────

def test_initialize(client, engine):
    uid, _ = _user(engine)
    r = _rpc(client, _token(engine, uid), "initialize",
             {"protocolVersion": "2025-06-18", "capabilities": {},
              "clientInfo": {"name": "t", "version": "1"}})
    res = r.json()["result"]
    assert res["protocolVersion"] == "2025-06-18"
    assert res["serverInfo"]["name"] == "notes"
    assert res["capabilities"] == {"tools": {"listChanged": False}}
    assert res["instructions"] == "Notes app. Keep notes short."


def test_initialize_with_unknown_version_gets_newest(client, engine):
    uid, _ = _user(engine)
    res = _rpc(client, _token(engine, uid), "initialize", {"protocolVersion": "1999-01-01"}).json()
    assert res["result"]["protocolVersion"] == mcp.PROTOCOL_VERSIONS[0]


def test_notification_is_accepted_with_202(client, engine):
    uid, _ = _user(engine)
    r = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    headers={"Authorization": f"Bearer {_token(engine, uid)}"})
    assert r.status_code == 202


def test_ping_and_unknown_method(client, engine):
    uid, _ = _user(engine)
    tok = _token(engine, uid)
    assert _rpc(client, tok, "ping").json()["result"] == {}
    assert _rpc(client, tok, "resources/list").json()["error"]["code"] == mcp.METHOD_NOT_FOUND


def test_bad_json_and_batches_are_rejected(client):
    assert client.post("/mcp", content=b"{nope").json()["error"]["code"] == mcp.PARSE_ERROR
    r = client.post("/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    assert r.json()["error"]["code"] == mcp.INVALID_REQUEST


def test_get_is_405(client):
    assert client.get("/mcp").status_code == 405


# ── tools ────────────────────────────────────────────────────────────────────

def test_tools_list_for_write_token(client, engine):
    uid, _ = _user(engine)
    tools = {t["name"]: t for t in _rpc(client, _token(engine, uid), "tools/list").json()["result"]["tools"]}
    assert set(tools) == {"list_notes", "whoami", "add_note"}
    assert tools["add_note"]["description"] == "Add a note."
    assert tools["add_note"]["inputSchema"]["required"] == ["body"]
    assert tools["add_note"]["inputSchema"]["properties"]["body"]["type"] == "string"
    assert tools["list_notes"]["inputSchema"]["properties"]["limit"]["default"] == 10
    assert tools["list_notes"]["annotations"]["readOnlyHint"] is True
    assert tools["add_note"]["annotations"]["readOnlyHint"] is False


def test_read_token_sees_and_calls_only_read_tools(client, engine):
    uid, _ = _user(engine)
    tok = _token(engine, uid, scope="read")
    names = {t["name"] for t in _rpc(client, tok, "tools/list").json()["result"]["tools"]}
    assert names == {"list_notes", "whoami"}
    res = _call(client, tok, "add_note", {"body": "hi"})
    assert res["error"]["code"] == mcp.INVALID_PARAMS
    assert "read-only" in res["error"]["message"]
    assert _call(client, tok, "list_notes")["result"]["isError"] is False


def test_write_then_read(client, engine):
    uid, _ = _user(engine)
    tok = _token(engine, uid)
    res = _call(client, tok, "add_note", {"body": "buy milk"})["result"]
    assert res["isError"] is False
    assert res["structuredContent"] == {"ok": 1}
    res = _call(client, tok, "list_notes")["result"]
    assert '"buy milk"' in res["content"][0]["text"]
    assert "structuredContent" not in res  # a list is not an object


def test_tools_see_only_their_users_data(client, engine):
    a, _ = _user(engine, "alice")
    b, _ = _user(engine, "bob")
    _call(client, _token(engine, a), "add_note", {"body": "alice's"})
    assert _call(client, _token(engine, b), "list_notes")["result"]["content"][0]["text"] == "[]"


def test_results_are_json_encoded(client, engine):
    uid, _ = _user(engine)
    res = _call(client, _token(engine, uid), "whoami")["result"]
    assert res["structuredContent"] == {"username": "alice", "at": "2026-01-01T00:00:00"}


def test_invalid_arguments_are_a_tool_error(client, engine):
    uid, _ = _user(engine)
    tok = _token(engine, uid)
    res = _call(client, tok, "add_note", {})["result"]
    assert res["isError"] is True and "body" in res["content"][0]["text"]
    assert _call(client, tok, "list_notes", {"limit": "lots"})["result"]["isError"] is True
    assert _call(client, tok, "list_notes", {"extra": 1})["result"]["isError"] is True


def test_unknown_tool(client, engine):
    uid, _ = _user(engine)
    assert _call(client, _token(engine, uid), "nope")["error"]["code"] == mcp.INVALID_PARAMS


def test_tool_error_is_shown_and_nothing_is_written(client, engine):
    uid, _ = _user(engine)
    res = _call(client, _token(engine, uid), "add_note", {"body": "  "})["result"]
    assert res == {"content": [{"type": "text", "text": "A note needs some text"}], "isError": True}


def test_crash_is_rolled_back_and_hidden(client, engine):
    uid, _ = _user(engine)
    res = _call(client, _token(engine, uid), "add_note", {"body": "boom"})["result"]
    assert res["isError"] is True
    assert res["content"][0]["text"] == "Internal error"
    with engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM notes")).scalar() == 0


# ── definition errors ────────────────────────────────────────────────────────

def test_tool_scope_defaults_to_write():
    @mcp.tool
    def f(db, user):
        pass
    assert f.__spwa_mcp_tool__.scope == "write"


def test_bad_definitions_fail_at_import():
    with pytest.raises(ValueError):
        mcp.tool(scope="admin")
    with pytest.raises(TypeError):
        @mcp.tool
        def no_user(db):
            pass
    with pytest.raises(TypeError):
        @mcp.tool
        def kw(db, user, **rest):
            pass


def test_duplicate_tool_names_fail():
    m = types.ModuleType("dup")
    m.a = mcp.tool(name="same")(lambda db, user: None)
    m.b = mcp.tool(name="same")(lambda db, user: None)
    with pytest.raises(ValueError):
        mcp.collect_tools(m)
