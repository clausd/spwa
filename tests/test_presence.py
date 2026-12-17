"""
spwa.presence — the _presence table, the routes, and NOTIFY reaching a stream.

Like test_mcp.py this needs a local postgres reachable via peer auth.
"""
import asyncio
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR / "src"))

from spwa import auth, db, presence  # noqa: E402

DB_NAME = "spwa_presence_test"
CID = "tab0000001"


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
    yield eng
    eng.dispose()
    subprocess.run(["dropdb", "--if-exists", DB_NAME], check=True)


@pytest.fixture(autouse=True)
def clean(engine):
    with engine.begin() as c:
        c.execute(text("DELETE FROM _presence"))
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


def bearer(t):
    return {"Authorization": f"Bearer {t}"}


# ── The table ────────────────────────────────────────────────────────────────

def test_join_here_leave(engine):
    alice, _ = _user(engine, "alice")
    bob, _ = _user(engine, "bob")
    with engine.begin() as c:
        assert presence.join(c, "list:1", CID, alice, {"editing": "title"}) is True
        assert presence.join(c, "list:1", "tab0000002", bob) is True
        assert presence.join(c, "list:2", "tab0000003", bob) is True
        assert presence.here(c, "list:1") == [
            {"client_id": CID, "user_id": alice, "username": "alice", "state": {"editing": "title"}},
            {"client_id": "tab0000002", "user_id": bob, "username": "bob", "state": {}},
        ]
        assert presence.leave(c, "list:1", CID, bob) is False      # not bob's tab
        assert presence.leave(c, "list:1", CID, alice) is True
        assert [h["user_id"] for h in presence.here(c, "list:1")] == [bob]


def test_only_changes_are_news(engine):
    alice, _ = _user(engine)
    with engine.begin() as c:
        assert presence.join(c, "r", CID, alice, {"a": 1}) is True
        assert presence.join(c, "r", CID, alice, {"a": 1}) is False   # a plain heartbeat
        assert presence.join(c, "r", CID, alice, {"a": 2}) is True
        c.execute(text("UPDATE _presence SET seen_at = seen_at - INTERVAL '1 hour'"))
        assert presence.here(c, "r") == []                           # expired
        assert presence.join(c, "r", CID, alice, {"a": 2}) is True    # back again


def test_client_id_belongs_to_one_user(engine):
    alice, _ = _user(engine, "alice")
    bob, _ = _user(engine, "bob")
    with engine.begin() as c:
        presence.join(c, "r", CID, alice)
        with pytest.raises(presence.Taken):
            presence.join(c, "r", CID, bob)


def test_sweep_and_tidy(engine):
    alice, _ = _user(engine)
    with engine.begin() as c:
        presence.join(c, "r", "tab0000001", alice)
        presence.join(c, "s", "tab0000002", alice)
        c.execute(text("UPDATE _presence SET seen_at = seen_at - INTERVAL '1 day'"))
        presence.join(c, "r", "tab0000003", alice)       # tidies room r only
        assert c.execute(text("SELECT room, client_id FROM _presence ORDER BY room")).all() == [
            ("r", "tab0000003"), ("s", "tab0000002")]
        assert presence.sweep(c) == 1


# ── Routes ───────────────────────────────────────────────────────────────────

@pytest.fixture
def client(engine):
    app = FastAPI()
    app.include_router(presence.router(engine, lambda db, user, room: not room.startswith("secret")))
    return TestClient(app)


def test_heartbeat_route(engine, client):
    alice, a_sess = _user(engine, "alice")
    bob, b_sess = _user(engine, "bob")
    r = client.post("/presence/list:1", json={"client_id": CID, "state": {"x": 1}}, headers=bearer(a_sess))
    assert r.status_code == 200
    assert r.json()["here"][0]["state"] == {"x": 1}
    assert (r.json()["ttl"], r.json()["heartbeat"]) == (presence.TTL, presence.HEARTBEAT)

    assert client.post("/presence/list:1", json={"client_id": CID}).status_code == 401
    assert client.post("/presence/secret:1", json={"client_id": CID}, headers=bearer(a_sess)).status_code == 404
    assert client.post("/presence/bad room", json={"client_id": CID}, headers=bearer(a_sess)).status_code == 404
    assert client.post("/presence/list:1", json={"client_id": "x"}, headers=bearer(a_sess)).status_code == 400
    assert client.post("/presence/list:1", json={"client_id": CID, "state": [1]},
                       headers=bearer(a_sess)).status_code == 400
    assert client.post("/presence/list:1", json={"client_id": CID, "state": {"x": "y" * 3000}},
                       headers=bearer(a_sess)).status_code == 400
    assert client.post("/presence/list:1", json={"client_id": CID}, headers=bearer(b_sess)).status_code == 409

    assert client.delete(f"/presence/list:1/{CID}", headers=bearer(a_sess)).json() == {"ok": 1}
    with engine.connect() as c:
        assert presence.here(c, "list:1") == []


def test_events_refuses_before_streaming(engine, client):
    _, a_sess = _user(engine)
    assert client.get("/presence/list:1/events").status_code == 401
    assert client.get("/presence/secret:1/events", headers=bearer(a_sess)).status_code == 404


def test_client_js_is_served_and_parses(client, tmp_path):
    r = client.get("/presence.js")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/javascript")
    assert "export function joinPresence" in r.text and "__HEARTBEAT__" not in r.text
    node = shutil.which("node")
    if node:
        f = tmp_path / "presence.mjs"
        f.write_text(r.text)
        subprocess.run([node, "--check", str(f)], check=True)


# ── Streams and the hub ──────────────────────────────────────────────────────

def _dsn():
    return f"postgresql:///{DB_NAME}"


def test_notify_wakes_a_stream_long_before_its_refresh(engine):
    alice, _ = _user(engine)
    hub = presence.Hub(_dsn(), presence.CHANNEL)

    async def refresh():
        def q():
            with engine.connect() as c:
                return str([h["client_id"] for h in presence.here(c, "room")])
        return await asyncio.to_thread(q)

    def arrive():
        time.sleep(0.3)
        with engine.begin() as c:
            presence.join(c, "room", CID, alice)

    async def main():
        gen = presence.stream("room", refresh, hub, interval=30)
        assert await gen.__anext__() == "event: here\ndata: []\n\n"
        assert hub.listening
        threading.Thread(target=arrive).start()
        started = time.monotonic()
        got = await asyncio.wait_for(gen.__anext__(), 5)
        assert got == f"event: here\ndata: ['{CID}']\n\n"
        assert time.monotonic() - started < 3
        await gen.aclose()
        assert hub._subs == {}
        hub._drop()

    asyncio.run(main())


def test_stream_ends_when_access_does():
    answers = iter(["[1]", None])

    async def refresh():
        return next(answers)

    async def main():
        out = [chunk async for chunk in presence.stream("r", refresh, None, interval=0.01)]
        assert out == ["event: here\ndata: [1]\n\n", ": keepalive\n\n", "event: gone\ndata: {}\n\n"]

    asyncio.run(main())


def test_hub_without_a_database_falls_back_quietly():
    hub = presence.Hub("postgresql://nobody@127.0.0.1:1/none?connect_timeout=1", presence.CHANNEL)

    async def main():
        await hub.subscribe("r")
        assert not hub.listening

    asyncio.run(main())
