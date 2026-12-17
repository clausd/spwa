"""
spwa.workspaces — roles, token narrowing and the /workspaces router.

Like test_api_tokens.py this needs a local postgres reachable via peer auth.
"""
import subprocess
import sys
import types
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR / "src"))

from spwa import auth, db, mcp, tokens, workspaces  # noqa: E402

DB_NAME = "spwa_workspaces_test"


@pytest.fixture(scope="module")
def engine():
    subprocess.run(["dropdb", "--if-exists", DB_NAME], check=True)
    subprocess.run(["createdb", DB_NAME], check=True)
    subprocess.run(
        ["psql", "-q", "-v", "ON_ERROR_STOP=1", DB_NAME,
         "-f", str(BASE_DIR / "src/spwa/sql/framework-postgres.sql")],
        check=True, stdout=subprocess.DEVNULL,
    )
    eng, dialect = db.make_engine(f"postgresql:///{DB_NAME}")
    eng.dialect_helper = dialect
    with eng.begin() as c:
        c.execute(text("CREATE TABLE lists (id SERIAL PRIMARY KEY, "
                       "workspace_id INT REFERENCES _workspaces(id) ON DELETE CASCADE, name TEXT)"))
    yield eng
    eng.dispose()
    subprocess.run(["dropdb", "--if-exists", DB_NAME], check=True)


@pytest.fixture(autouse=True)
def clean(engine):
    with engine.begin() as c:
        c.execute(text("DELETE FROM lists"))
        c.execute(text("DELETE FROM _workspaces"))
        c.execute(text("DELETE FROM _api_tokens"))
        c.execute(text("DELETE FROM _sessions"))
        c.execute(text("DELETE FROM _auth"))
        c.execute(text("DELETE FROM _history"))
    yield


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


def _token(engine, uid, scope="write", workspace_id=None):
    with engine.begin() as c:
        tok, _ = auth.create_api_token(c, engine.dialect_helper, uid, "agent",
                                       scope=scope, workspace_id=workspace_id)
    return tok


def _ws(engine, uid, name="Team"):
    with engine.begin() as c:
        return workspaces.create(c, uid, name)


def _add(engine, ws, uid, role):
    with engine.begin() as c:
        assert workspaces.add_member(c, ws, uid, role)


def bearer(t):
    return {"Authorization": f"Bearer {t}"}


@pytest.fixture
def client(engine):
    get_db = db.get_db_dependency(engine)
    get_user = auth.make_get_current_user(get_db)
    app = FastAPI()
    app.include_router(workspaces.router(get_db))
    app.include_router(tokens.router(get_db, engine.dialect_helper))

    @app.post("/lists/{list_id}/rename")
    def rename(list_id: int, user=Depends(get_user), conn=Depends(get_db)):
        row = db.get_row(conn, "lists", {"id": list_id})
        workspaces.require(conn, user, row and row["workspace_id"], "editor")
        conn.execute(text("UPDATE lists SET name = 'renamed' WHERE id = :id"), {"id": list_id})
        return {"ok": 1}

    agent = types.ModuleType("fake_agent")

    @mcp.tool(scope="write")
    def rename_list(conn, user, list_id: int) -> dict:
        """Rename a list."""
        row = db.get_row(conn, "lists", {"id": list_id})
        workspaces.require(conn, user, row and row["workspace_id"], "editor")
        return {"ok": 1}

    agent.rename_list = rename_list
    app.include_router(mcp.router(get_db, agent))
    return TestClient(app)


# ── Roles ────────────────────────────────────────────────────────────────────

def test_personal_workspace_is_made_once(engine):
    uid, _ = _user(engine)
    with engine.begin() as c:
        a = workspaces.personal(c, uid)
        b = workspaces.personal(c, uid)
        assert a == b
        assert workspaces.member_role(c, a, uid) == "owner"
        assert workspaces.list_for(c, {"id": uid}) == [
            {"id": a, "name": "Personal", "role": "owner", "personal": True}]


def test_roles_rank(engine):
    alice, _ = _user(engine, "alice")
    bob, _ = _user(engine, "bob")
    carol, _ = _user(engine, "carol")
    ws = _ws(engine, alice)
    _add(engine, ws, bob, "viewer")
    with engine.connect() as c:
        assert workspaces.can(c, {"id": alice}, ws, "owner")
        assert workspaces.can(c, {"id": bob}, ws, "viewer")
        assert not workspaces.can(c, {"id": bob}, ws, "editor")
        assert workspaces.role(c, {"id": carol}, ws) is None
        assert workspaces.role(c, {"id": alice}, None) is None
        assert workspaces.ids(c, {"id": bob}) == [ws]
        assert workspaces.ids(c, {"id": bob}, "editor") == []


def test_tokens_are_never_wider_than_their_user(engine):
    alice, _ = _user(engine)
    a = _ws(engine, alice, "A")
    b = _ws(engine, alice, "B")

    def as_token(scope="write", ws=None):
        return {"id": alice, "_token": {"kind": "api_token", "id": 1, "scope": scope, "workspace_id": ws}}

    with engine.connect() as c:
        assert workspaces.role(c, as_token(), a) == "editor"          # capped below owner
        assert workspaces.role(c, as_token("read"), a) == "viewer"
        assert workspaces.role(c, as_token(ws=a), a) == "editor"
        assert workspaces.role(c, as_token(ws=a), b) is None          # narrowed away
        assert workspaces.ids(c, as_token(ws=a)) == [a]
        assert [w["id"] for w in workspaces.list_for(c, as_token(ws=b))] == [b]


def test_last_owner_stays(engine):
    alice, _ = _user(engine, "alice")
    bob, _ = _user(engine, "bob")
    ws = _ws(engine, alice)
    with engine.begin() as c:
        with pytest.raises(workspaces.LastOwner):
            workspaces.set_role(c, ws, alice, "editor")
        with pytest.raises(workspaces.LastOwner):
            workspaces.remove_member(c, ws, alice)
        workspaces.add_member(c, ws, bob, "owner")
        assert workspaces.remove_member(c, ws, alice)


# ── require, from a route and from an MCP tool ────────────────────────────────

def _list(engine, ws):
    with engine.begin() as c:
        return c.execute(text("INSERT INTO lists (workspace_id, name) VALUES (:ws, 'l') RETURNING id"),
                         {"ws": ws}).scalar()


def test_require_from_a_route(engine, client):
    alice, a_sess = _user(engine, "alice")
    bob, b_sess = _user(engine, "bob")
    carol, c_sess = _user(engine, "carol")
    ws = _ws(engine, alice)
    _add(engine, ws, bob, "viewer")
    lst = _list(engine, ws)

    assert client.post(f"/lists/{lst}/rename", headers=bearer(a_sess)).status_code == 200
    r = client.post(f"/lists/{lst}/rename", headers=bearer(b_sess))
    assert (r.status_code, r.json()["detail"]) == (403, "Needs editor access; you are a viewer")
    assert client.post(f"/lists/{lst}/rename", headers=bearer(c_sess)).status_code == 404
    assert client.post("/lists/999/rename", headers=bearer(a_sess)).status_code == 404

    r = client.post(f"/lists/{lst}/rename", headers=bearer(_token(engine, alice, "write", _ws(engine, alice, "B"))))
    assert r.status_code == 404


def test_require_from_mcp_reaches_the_agent(engine, client):
    alice, _ = _user(engine, "alice")
    bob, _ = _user(engine, "bob")
    ws = _ws(engine, alice)
    _add(engine, ws, bob, "viewer")
    lst = _list(engine, ws)
    r = client.post("/mcp", headers=bearer(_token(engine, bob)), json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "rename_list", "arguments": {"list_id": lst}}})
    result = r.json()["result"]
    assert result["isError"] is True
    assert result["content"][0]["text"] == "Needs editor access; you are a viewer"


# ── Router ───────────────────────────────────────────────────────────────────

def test_share_a_workspace(engine, client):
    alice, a_sess = _user(engine, "alice")
    bob, b_sess = _user(engine, "bob")
    r = client.post("/workspaces", json={"name": "Family"}, headers=bearer(a_sess))
    assert r.status_code == 201
    ws = r.json()["id"]

    r = client.post(f"/workspaces/{ws}/members", json={"email": "BOB@example.com ", "role": "editor"},
                    headers=bearer(a_sess))
    assert r.status_code == 201
    assert client.post(f"/workspaces/{ws}/members", json={"email": "bob@example.com", "role": "editor"},
                       headers=bearer(a_sess)).status_code == 409
    assert client.post(f"/workspaces/{ws}/members", json={"email": "nobody@example.com", "role": "editor"},
                       headers=bearer(a_sess)).status_code == 404
    assert client.post(f"/workspaces/{ws}/members", json={"email": "bob@example.com", "role": "god"},
                       headers=bearer(a_sess)).status_code == 400

    assert [w["name"] for w in client.get("/workspaces", headers=bearer(b_sess)).json()] == ["Family"]
    roles = {m["username"]: m["role"] for m in
             client.get(f"/workspaces/{ws}/members", headers=bearer(b_sess)).json()}
    assert roles == {"alice": "owner", "bob": "editor"}

    # bob isn't an owner: can't change roles or rename, can leave
    assert client.patch(f"/workspaces/{ws}/members/{bob}", json={"role": "owner"},
                        headers=bearer(b_sess)).status_code == 403
    assert client.patch(f"/workspaces/{ws}", json={"name": "x"}, headers=bearer(b_sess)).status_code == 403
    assert client.delete(f"/workspaces/{ws}/members/{bob}", headers=bearer(b_sess)).status_code == 200
    assert client.get(f"/workspaces/{ws}/members", headers=bearer(b_sess)).status_code == 404

    # alice can't leave or demote herself as the only owner
    assert client.delete(f"/workspaces/{ws}/members/{alice}", headers=bearer(a_sess)).status_code == 409
    assert client.patch(f"/workspaces/{ws}/members/{alice}", json={"role": "viewer"},
                        headers=bearer(a_sess)).status_code == 409


def test_tokens_cannot_change_access(engine, client):
    alice, _ = _user(engine, "alice")
    bob, _ = _user(engine, "bob")
    ws = _ws(engine, alice)
    tok = _token(engine, alice)
    assert client.get("/workspaces", headers=bearer(tok)).status_code == 200
    assert client.post("/workspaces", json={"name": "x"}, headers=bearer(tok)).status_code == 403
    assert client.post(f"/workspaces/{ws}/members", json={"email": "bob@example.com", "role": "owner"},
                       headers=bearer(tok)).status_code == 403
    assert client.delete(f"/workspaces/{ws}", headers=bearer(tok)).status_code == 403


def test_personal_workspace_is_not_shared_or_deleted(engine, client):
    alice, a_sess = _user(engine, "alice")
    _user(engine, "bob")
    with engine.begin() as c:
        ws = workspaces.personal(c, alice)
    assert client.post(f"/workspaces/{ws}/members", json={"email": "bob@example.com", "role": "viewer"},
                       headers=bearer(a_sess)).status_code == 409
    assert client.delete(f"/workspaces/{ws}", headers=bearer(a_sess)).status_code == 409


def test_delete_workspace_cascades(engine, client):
    alice, a_sess = _user(engine, "alice")
    ws = _ws(engine, alice)
    _list(engine, ws)
    assert client.delete(f"/workspaces/{ws}", headers=bearer(a_sess)).status_code == 200
    with engine.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM lists")).scalar() == 0
        assert c.execute(text("SELECT COUNT(*) FROM _workspace_members")).scalar() == 0


def test_narrowed_token_via_api_tokens(engine, client):
    alice, a_sess = _user(engine, "alice")
    bob, _ = _user(engine, "bob")
    mine = _ws(engine, alice, "Mine")
    theirs = _ws(engine, bob, "Theirs")
    assert client.post("/api-tokens", json={"name": "t", "workspace_id": theirs},
                       headers=bearer(a_sess)).status_code == 400
    assert client.post("/api-tokens", json={"name": "t", "workspace_id": "1"},
                       headers=bearer(a_sess)).status_code == 400
    r = client.post("/api-tokens", json={"name": "t", "workspace_id": mine}, headers=bearer(a_sess))
    assert (r.status_code, r.json()["workspace_id"]) == (201, mine)
    assert client.get("/api-tokens", headers=bearer(a_sess)).json()[0]["workspace_id"] == mine
    assert [w["id"] for w in client.get("/workspaces", headers=bearer(r.json()["token"])).json()] == [mine]


def test_access_changes_are_in_history(engine, client):
    alice, a_sess = _user(engine, "alice")
    bob, _ = _user(engine, "bob")
    ws = client.post("/workspaces", json={"name": "Family"}, headers=bearer(a_sess)).json()["id"]
    client.post(f"/workspaces/{ws}/members", json={"email": "bob@example.com", "role": "viewer"},
                headers=bearer(a_sess))
    with engine.connect() as c:
        rows = c.execute(text("SELECT op, new, actor_id, channel FROM _history "
                              "WHERE table_name = '_workspace_members' ORDER BY id")).mappings().all()
    assert [(r["new"]["user_id"], r["new"]["role"], r["actor_id"], r["channel"]) for r in rows] == [
        (alice, "owner", alice, "web"), (bob, "viewer", alice, "web")]
