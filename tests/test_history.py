"""
spwa.history — the _history trigger, and who gets recorded as the actor.

Like test_mcp.py this needs a local postgres reachable via peer auth.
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

from spwa import auth, db, history, mcp  # noqa: E402

DB_NAME = "spwa_history_test"
FRAMEWORK_SQL = BASE_DIR / "src/spwa/sql/framework-postgres.sql"


@pytest.fixture(scope="module")
def engine():
    subprocess.run(["dropdb", "--if-exists", DB_NAME], check=True)
    subprocess.run(["createdb", DB_NAME], check=True)
    # Twice, as every deploy reapplies it: the functions must be replaceable.
    for _ in range(2):
        subprocess.run(["psql", "-q", "-v", "ON_ERROR_STOP=1", DB_NAME, "-f", str(FRAMEWORK_SQL)],
                       check=True, stdout=subprocess.DEVNULL)
    eng, dialect = db.make_engine(f"postgresql:///{DB_NAME}")
    eng.dialect_helper = dialect
    with eng.begin() as c:
        c.execute(text("CREATE TABLE notes (id SERIAL PRIMARY KEY, user_id INT, body TEXT, secret TEXT)"))
        c.execute(text("CREATE TABLE tags (name TEXT PRIMARY KEY)"))
        c.execute(text("CREATE TABLE untracked (id SERIAL PRIMARY KEY, body TEXT)"))
        c.execute(text("SELECT spwa_track('notes', ignore => ARRAY['secret'])"))
        c.execute(text("SELECT spwa_track('tags')"))
    yield eng
    eng.dispose()
    subprocess.run(["dropdb", "--if-exists", DB_NAME], check=True)


@pytest.fixture(autouse=True)
def clean(engine):
    with engine.begin() as c:
        c.execute(text("TRUNCATE notes, tags, untracked, _history RESTART IDENTITY"))
        c.execute(text("DELETE FROM _api_tokens"))
        c.execute(text("DELETE FROM _sessions"))
        c.execute(text("DELETE FROM _auth"))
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


def _token(engine, uid, name="laptop agent"):
    with engine.begin() as c:
        tok, tok_id = auth.create_api_token(c, engine.dialect_helper, uid, name)
    return tok, tok_id


def _entries(engine):
    with engine.connect() as c:
        return [dict(r) for r in c.execute(text("SELECT * FROM _history ORDER BY id")).mappings()]


# ── The trigger ──────────────────────────────────────────────────────────────

def test_insert_update_delete_are_recorded(engine):
    with engine.begin() as c:
        c.execute(text("INSERT INTO notes (user_id, body) VALUES (1, 'hi')"))
        c.execute(text("UPDATE notes SET body = 'hello' WHERE id = 1"))
        c.execute(text("DELETE FROM notes WHERE id = 1"))
    ins, upd, dele = _entries(engine)
    assert (ins["op"], ins["row_id"], ins["old"]) == ("insert", "1", None)
    assert ins["new"] == {"id": 1, "user_id": 1, "body": "hi"}
    assert (upd["op"], upd["old"], upd["new"]) == ("update", {"body": "hi"}, {"body": "hello"})
    assert (dele["op"], dele["new"]) == ("delete", None)
    assert dele["old"] == {"id": 1, "user_id": 1, "body": "hello"}
    assert ins["txid"] == upd["txid"] == dele["txid"]


def test_ignored_columns_are_never_stored(engine):
    with engine.begin() as c:
        c.execute(text("INSERT INTO notes (user_id, body, secret) VALUES (1, 'hi', 's1')"))
        c.execute(text("UPDATE notes SET secret = 's2'"))  # only an ignored column changed
        c.execute(text("UPDATE notes SET secret = 's3', body = 'yo'"))
    entries = _entries(engine)
    assert [e["op"] for e in entries] == ["insert", "update"]
    assert "secret" not in entries[0]["new"]
    assert entries[1]["new"] == {"body": "yo"}


def test_untracked_tables_and_no_op_updates_leave_nothing(engine):
    with engine.begin() as c:
        c.execute(text("INSERT INTO untracked (body) VALUES ('x')"))
        c.execute(text("INSERT INTO notes (user_id, body) VALUES (1, 'hi')"))
        c.execute(text("UPDATE notes SET body = 'hi'"))
    assert [e["op"] for e in _entries(engine)] == ["insert"]


def test_table_without_id_column(engine):
    with engine.begin() as c:
        c.execute(text("INSERT INTO tags (name) VALUES ('x')"))
    (e,) = _entries(engine)
    assert e["row_id"] is None and e["new"] == {"name": "x"}


def test_untrack(engine):
    with engine.begin() as c:
        c.execute(text("SELECT spwa_untrack('tags')"))
        c.execute(text("INSERT INTO tags (name) VALUES ('x')"))
        c.execute(text("SELECT spwa_track('tags')"))
    assert _entries(engine) == []


# ── Actors ───────────────────────────────────────────────────────────────────

def test_no_actor_is_null(engine):
    with engine.begin() as c:
        c.execute(text("INSERT INTO notes (body) VALUES ('hi')"))
    (e,) = _entries(engine)
    assert (e["actor_id"], e["channel"], e["token_id"]) == (None, None, None)


def test_set_actor_is_transaction_local(engine):
    uid, _ = _user(engine)
    with engine.connect() as c:
        history.set_actor(c, {"id": uid, "_token": {"kind": "session"}})
        c.execute(text("INSERT INTO notes (body) VALUES ('a')"))
        c.commit()
        c.execute(text("INSERT INTO notes (body) VALUES ('b')"))  # new transaction
        c.commit()
    a, b = _entries(engine)
    assert (a["actor_id"], a["channel"]) == (uid, "web")
    assert (b["actor_id"], b["channel"]) == (None, None)


def test_set_actor_rejects_unknown_channel(engine):
    with engine.connect() as c, pytest.raises(ValueError):
        history.set_actor(c, None, channel="carrier-pigeon")


def _app(engine):
    get_db = db.get_db_dependency(engine)
    get_user = auth.make_get_current_user(get_db)
    app = FastAPI()

    @app.post("/notes")
    def add(user: dict = Depends(get_user), conn=Depends(get_db)):
        conn.execute(text("INSERT INTO notes (user_id, body) VALUES (:u, 'n')"), {"u": user["id"]})
        return {"ok": 1}

    agent = types.ModuleType("fake_agent")

    @mcp.tool(scope="write")
    def add_note(conn, user, body: str) -> dict:
        """Add a note."""
        conn.execute(text("INSERT INTO notes (user_id, body) VALUES (:u, :b)"),
                     {"u": user["id"], "b": body})
        return {"ok": 1}

    agent.add_note = add_note
    app.include_router(mcp.router(get_db, agent))
    return TestClient(app)


def test_session_request_is_web(engine):
    uid, session = _user(engine)
    r = _app(engine).post("/notes", headers={"Authorization": f"Bearer {session}"})
    assert r.status_code == 200
    (e,) = _entries(engine)
    assert (e["actor_id"], e["channel"], e["token_id"]) == (uid, "web", None)


def test_api_token_request_is_api_with_token(engine):
    uid, _ = _user(engine)
    tok, tok_id = _token(engine, uid)
    r = _app(engine).post("/notes", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 200
    (e,) = _entries(engine)
    assert (e["actor_id"], e["channel"], e["token_id"]) == (uid, "api", tok_id)


def test_mcp_call_is_mcp(engine):
    uid, _ = _user(engine)
    tok, tok_id = _token(engine, uid)
    r = _app(engine).post("/mcp", headers={"Authorization": f"Bearer {tok}"}, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "add_note", "arguments": {"body": "from claude"}}})
    assert r.json()["result"]["isError"] is False
    (e,) = _entries(engine)
    assert (e["actor_id"], e["channel"], e["token_id"]) == (uid, "mcp", tok_id)


def test_cron_channel_from_env(engine, monkeypatch):
    monkeypatch.setenv("SPWA_HISTORY_CHANNEL", "cron")
    eng, _ = db.make_engine(f"postgresql:///{DB_NAME}")
    try:
        with eng.begin() as c:
            c.execute(text("INSERT INTO notes (body) VALUES ('nightly')"))
    finally:
        eng.dispose()
    (e,) = _entries(engine)
    assert (e["actor_id"], e["channel"]) == (None, "cron")


def test_history_channel_env_must_be_a_word(monkeypatch):
    monkeypatch.setenv("SPWA_HISTORY_CHANNEL", "cron'; DROP TABLE x; --")
    with pytest.raises(RuntimeError):
        db.make_engine(f"postgresql:///{DB_NAME}")


# ── Reading ──────────────────────────────────────────────────────────────────

def test_readers_join_username_and_token_name(engine):
    uid, _ = _user(engine)
    tok, tok_id = _token(engine, uid, name="claude code")
    client = _app(engine)
    client.post("/notes", headers={"Authorization": f"Bearer {tok}"})
    with engine.connect() as c:
        last = history.last_edit(c, "notes", 1)
        assert (last["actor"], last["token_name"], last["channel"]) == ("alice", "claude code", "api")
        assert [e["op"] for e in history.by_actor(c, uid)] == ["insert"]
        assert history.by_actor(c, uid, table="tags") == []
        assert history.last_edit(c, "notes", 99) is None


def test_forget(engine):
    uid, session = _user(engine)
    client = _app(engine)
    client.post("/notes", headers={"Authorization": f"Bearer {session}"})
    client.post("/notes", headers={"Authorization": f"Bearer {session}"})
    with engine.begin() as c:
        assert history.forget_rows(c, "notes", [1]) == 1
        assert history.forget_actor(c, uid) == 1
        assert history.prune(c, older_than_days=1) == 0
    assert _entries(engine) == []
