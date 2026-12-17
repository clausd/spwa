"""
Personal API tokens — auth helpers and the /api-tokens router.

Like test_auth_runtime.py this needs a local postgres reachable via peer auth:
expiry, scoping and ownership all live in SQL.
"""
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR / "src"))

from spwa import auth, db, identity, tokens  # noqa: E402

DB_NAME = "spwa_api_tokens_test"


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
    yield eng
    eng.dispose()
    subprocess.run(["dropdb", "--if-exists", DB_NAME], check=True)


@pytest.fixture(autouse=True)
def clean(engine):
    with engine.begin() as c:
        c.execute(text("DELETE FROM _api_tokens"))
        c.execute(text("DELETE FROM _sessions"))
        c.execute(text("DELETE FROM _auth"))
    yield


def _user(engine, name="alice"):
    """Create a user plus a session; return (user_id, session_token)."""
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


@pytest.fixture
def client(engine):
    get_db = db.get_db_dependency(engine)
    get_current_user = identity.get_current_user(get_db)
    app = FastAPI()
    app.include_router(tokens.router(get_db, engine.dialect_helper))

    @app.get("/whoami")
    def whoami(user=Depends(get_current_user)):
        return {"username": user["username"], "via": user["_token"]}

    @app.post("/things")
    def make_thing(user=Depends(get_current_user)):
        return {"ok": 1}

    @app.delete("/account")
    def delete_account(user=Depends(auth.make_require_session(get_current_user))):
        return {"ok": 1}

    return TestClient(app)


def bearer(t):
    return {"Authorization": f"Bearer {t}"}


# ── Helpers ──────────────────────────────────────────────────────────────────

def test_only_the_hash_is_stored(engine):
    uid, _ = _user(engine)
    with engine.begin() as c:
        token, tid = auth.create_api_token(c, engine.dialect_helper, uid, "agent")
        stored = c.execute(text("SELECT token_hash, prefix FROM _api_tokens WHERE id = :id"),
                           {"id": tid}).mappings().first()
    assert token.startswith("spwa_pat_")
    assert stored["token_hash"] == auth.hash_api_token(token)
    assert token not in stored.values()
    assert token.startswith(stored["prefix"])


def test_expired_token_does_not_resolve(engine):
    uid, _ = _user(engine)
    with engine.begin() as c:
        token, tid = auth.create_api_token(c, engine.dialect_helper, uid, "agent", ttl=60)
        assert auth.resolve_api_token(c, token) is not None
        c.execute(text("UPDATE _api_tokens SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 second' WHERE id = :id"),
                  {"id": tid})
        assert auth.resolve_api_token(c, token) is None


def test_revoke_only_own_tokens(engine):
    alice, _ = _user(engine, "alice")
    bob, _ = _user(engine, "bob")
    with engine.begin() as c:
        _, tid = auth.create_api_token(c, engine.dialect_helper, alice, "agent")
        assert auth.revoke_api_token(c, bob, tid) is False
        assert auth.revoke_api_token(c, alice, tid) is True
        assert auth.list_api_tokens(c, alice) == []


def test_bad_scope_rejected(engine):
    uid, _ = _user(engine)
    with engine.begin() as c, pytest.raises(ValueError):
        auth.create_api_token(c, engine.dialect_helper, uid, "agent", scope="admin")


# ── Through FastAPI ──────────────────────────────────────────────────────────

def test_create_use_list_revoke(engine, client):
    _, session = _user(engine)

    r = client.post("/api-tokens", json={"name": "claude"}, headers=bearer(session))
    assert r.status_code == 201
    created = r.json()
    pat = created["token"]

    r = client.get("/whoami", headers=bearer(pat))
    assert r.status_code == 200
    assert r.json() == {"username": "alice",
                        "via": {"kind": "api_token", "id": created["id"], "scope": "write",
                                "workspace_id": None}}

    listed = client.get("/api-tokens", headers=bearer(session)).json()
    assert [t["name"] for t in listed] == ["claude"]
    assert "token" not in listed[0] and "token_hash" not in listed[0]
    assert listed[0]["last_used_at"] is not None

    assert client.delete(f"/api-tokens/{created['id']}", headers=bearer(session)).json() == {"ok": 1}
    assert client.get("/whoami", headers=bearer(pat)).status_code == 401


def test_session_still_works_and_is_labelled(engine, client):
    _, session = _user(engine)
    assert client.get("/whoami", headers=bearer(session)).json()["via"] == {"kind": "session"}


def test_read_token_blocked_on_writes(engine, client):
    _, session = _user(engine)
    pat = client.post("/api-tokens", json={"name": "ro", "scope": "read"},
                      headers=bearer(session)).json()["token"]
    assert client.get("/whoami", headers=bearer(pat)).status_code == 200
    r = client.post("/things", headers=bearer(pat))
    assert r.status_code == 403


def test_api_token_cannot_manage_tokens(engine, client):
    _, session = _user(engine)
    pat = client.post("/api-tokens", json={"name": "a"}, headers=bearer(session)).json()["token"]
    assert client.get("/api-tokens", headers=bearer(pat)).status_code == 403
    assert client.post("/api-tokens", json={"name": "b"}, headers=bearer(pat)).status_code == 403


def test_write_token_still_cannot_delete(engine, client):
    """Deletion is done by a signed-in person, whatever the token's scope."""
    _, session = _user(engine)
    pat = client.post("/api-tokens", json={"name": "rw"}, headers=bearer(session)).json()["token"]
    assert client.delete("/account", headers=bearer(pat)).status_code == 403
    assert client.delete("/account", headers=bearer(session)).status_code == 200


def test_unknown_pat_is_401(client):
    assert client.get("/whoami", headers=bearer("spwa_pat_" + "0" * 64)).status_code == 401


def test_expiry_validation_and_cap(engine):
    get_db = db.get_db_dependency(engine)
    app = FastAPI()
    app.include_router(tokens.router(get_db, engine.dialect_helper, max_ttl_days=30))
    c = TestClient(app)
    _, session = _user(engine)

    assert c.post("/api-tokens", json={"name": "x"}, headers=bearer(session)).status_code == 400
    assert c.post("/api-tokens", json={"name": "x", "expires_in_days": 31},
                  headers=bearer(session)).status_code == 400
    assert c.post("/api-tokens", json={"name": "x", "expires_in_days": 0},
                  headers=bearer(session)).status_code == 400
    r = c.post("/api-tokens", json={"name": "x", "expires_in_days": 30}, headers=bearer(session))
    assert r.status_code == 201
    assert abs(r.json()["expires_at"] - (time.time() + 30 * 86400)) < 60
