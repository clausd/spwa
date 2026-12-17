"""
Password reset = magic link + POST /password, and changing a password while signed in.

Needs a local postgres reachable via peer auth, like the other runtime tests.
"""
import re
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR / "src"))

from spwa import auth, db, identity  # noqa: E402

DB_NAME = "spwa_password_reset_test"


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
        for t in ("_api_tokens", "_sessions", "_magic_links", "_login_attempts", "_auth"):
            c.execute(text(f"DELETE FROM {t}"))
    yield


@pytest.fixture
def client(engine, tmp_path, monkeypatch):
    mail_log = tmp_path / "mail.log"
    monkeypatch.setenv("SPWA_MAIL_LOG", str(mail_log))
    template = tmp_path / "magic.txt"
    template.write_text("Subject: Sign in\n\n{{magic_url}}\n")
    app = FastAPI()
    app.include_router(identity.router(
        db.get_db_dependency(engine), engine.dialect_helper,
        app_url="https://app.test", magic_template=template, require_verification=False))
    tc = TestClient(app)
    tc.mail_log = mail_log
    return tc


def _register(client, name="alice", password="old-password"):
    r = client.post("/register", json={"username": name, "email": f"{name}@example.com",
                                       "password": password})
    assert r.status_code == 201, r.text


def _login(client, name="alice", password="old-password"):
    return client.post("/login", json={"username": name, "password": password})


def _magic_session(client, email="alice@example.com"):
    """Request a link, read it out of the mail log, redeem it."""
    assert client.post("/magic/request", json={"email": email}).status_code == 202
    token = re.findall(r"\?magic=(\w+)", client.mail_log.read_text())[-1]
    r = client.post("/magic/consume", json={"token": token})
    assert r.status_code == 200, r.text
    assert r.json()["via"] == "magic"
    return r.json()["token"]


def _forget_failures(engine):
    """One wrong attempt starts the login backoff; tests that fail on purpose reset it."""
    with engine.begin() as c:
        c.execute(text("DELETE FROM _login_attempts"))


def _set_password(client, session, **body):
    return client.post("/password", json=body, headers={"Authorization": f"Bearer {session}"})


def test_reset_through_magic_link(client, engine):
    _register(client)
    old_session = _login(client).json()["token"]
    session = _magic_session(client)

    assert _set_password(client, session, password="new-password").json() == {"ok": 1}

    assert _login(client, password="old-password").status_code == 401
    _forget_failures(engine)
    assert _login(client, password="new-password").status_code == 200
    # Everyone else is signed out; the session that did the reset stays.
    assert client.post("/password", json={"password": "x" * 8},
                       headers={"Authorization": f"Bearer {old_session}"}).status_code == 401
    assert _set_password(client, session, password="newer-password").status_code == 200


def test_magic_link_is_single_use(client):
    _register(client)
    client.post("/magic/request", json={"email": "alice@example.com"})
    token = re.findall(r"\?magic=(\w+)", client.mail_log.read_text())[-1]
    assert client.post("/magic/consume", json={"token": token}).status_code == 200
    assert client.post("/magic/consume", json={"token": token}).status_code == 400


def test_password_session_needs_the_current_password(client, engine):
    _register(client)
    session = _login(client).json()["token"]
    assert _set_password(client, session, password="new-password").status_code == 403
    assert _set_password(client, session, password="new-password",
                         current_password="wrong").status_code == 403
    _forget_failures(engine)
    assert _set_password(client, session, password="new-password",
                         current_password="old-password").status_code == 200
    assert _login(client, password="new-password").status_code == 200


def test_old_magic_session_needs_the_current_password(client, engine):
    _register(client)
    session = _magic_session(client)
    with engine.begin() as c:
        c.execute(text("UPDATE _sessions SET created_at = created_at - INTERVAL '1 hour' WHERE token = :t"),
                  {"t": session})
    assert _set_password(client, session, password="new-password").status_code == 403


def test_magic_link_for_new_address_makes_an_account_that_can_set_a_password(client):
    session = _magic_session(client, "bob@example.com")
    assert _set_password(client, session, password="bobs-password").status_code == 200
    assert _login(client, "bob@example.com", "bobs-password").status_code == 200


def test_api_token_cannot_set_a_password(client, engine):
    _register(client)
    with engine.begin() as c:
        uid = c.execute(text("SELECT id FROM _auth")).scalar()
        pat, _ = auth.create_api_token(c, engine.dialect_helper, uid, "agent")
    assert _set_password(client, pat, password="new-password",
                         current_password="old-password").status_code == 403


def test_short_password_is_refused(client):
    _register(client)
    session = _magic_session(client)
    assert _set_password(client, session, password="short").status_code == 400


def test_wrong_current_password_counts_toward_the_login_rate_limit(client):
    _register(client)
    session = _login(client).json()["token"]
    codes = [_set_password(client, session, password="new-password",
                           current_password="wrong").status_code for _ in range(8)]
    assert 429 in codes


# ── Invite-only sign-up: may_join ────────────────────────────────────────────

@pytest.fixture
def invite_only(engine, tmp_path, monkeypatch):
    mail_log = tmp_path / "mail.log"
    monkeypatch.setenv("SPWA_MAIL_LOG", str(mail_log))
    template = tmp_path / "magic.txt"
    template.write_text("Subject: Sign in\n\n{{magic_url}}\n")
    invited = {"bob@example.com"}
    app = FastAPI()
    app.include_router(identity.router(
        db.get_db_dependency(engine), engine.dialect_helper,
        app_url="https://app.test", magic_template=template, require_verification=False,
        may_join=lambda conn, email: email in invited))
    tc = TestClient(app)
    tc.mail_log, tc.invited = mail_log, invited
    return tc


def _links(client):
    return re.findall(r"\?magic=(\w+)", client.mail_log.read_text()) if client.mail_log.exists() else []


def test_strangers_get_no_link_and_no_account(engine, invite_only):
    r = invite_only.post("/magic/request", json={"email": "eve@example.com"})
    assert r.status_code == 202                       # the same answer as for anyone
    assert _links(invite_only) == []
    r = invite_only.post("/register", json={"username": "eve", "email": "eve@example.com",
                                            "password": "long-enough"})
    assert (r.status_code, r.json()["error"]) == (403, "Sign-up is by invitation only")
    with engine.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM _auth")).scalar() == 0


def test_the_invited_join_and_members_always_sign_in(engine, invite_only):
    _magic_session(invite_only, "bob@example.com")    # invited: account made
    invite_only.invited.clear()                       # invitations closed
    _magic_session(invite_only, "bob@example.com")    # still signs in: he has an account


def test_a_withdrawn_invitation_stops_its_link(invite_only):
    invite_only.post("/magic/request", json={"email": "bob@example.com"})
    (token,) = _links(invite_only)
    invite_only.invited.clear()
    r = invite_only.post("/magic/consume", json={"token": token})
    assert r.status_code == 400
