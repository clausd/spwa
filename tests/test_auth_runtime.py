"""
Runtime tests for auth.py — magic links and password algorithm dispatch.

Unlike the other tests in this directory (which mock out ssh_run and exercise
the deploy CLI), these need a real database: the magic-link single-use
guarantee lives in a WHERE clause, so mocking it would test nothing.

Requires a local postgres reachable via peer auth.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from sqlalchemy import text

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR / "src"))

from spwa import auth, db  # noqa: E402

DB_NAME = "spwa_auth_test"

try:
    import argon2  # noqa: F401
    HAS_ARGON2 = True
except ImportError:
    HAS_ARGON2 = False


@pytest.fixture(scope="module")
def conn():
    subprocess.run(["dropdb", "--if-exists", DB_NAME], check=True)
    subprocess.run(["createdb", DB_NAME], check=True)
    subprocess.run(
        ["psql", "-q", DB_NAME, "-f", str(BASE_DIR / "src/spwa/sql/framework-postgres.sql")],
        check=True, stdout=subprocess.DEVNULL,
    )

    engine, dialect = db.make_engine(f"postgresql:///{DB_NAME}")
    with engine.connect() as c:
        c.dialect_helper = dialect
        yield c
    engine.dispose()
    subprocess.run(["dropdb", "--if-exists", DB_NAME], check=True)


@pytest.fixture(autouse=True)
def clean(conn):
    conn.execute(text("DELETE FROM _magic_links"))
    conn.execute(text("DELETE FROM _sessions"))
    conn.execute(text("DELETE FROM _auth"))
    conn.commit()
    yield


@pytest.fixture(autouse=True)
def default_algo(monkeypatch):
    monkeypatch.delenv("SPWA_IDENTITY_PASSWORD_ALGO", raising=False)


# ── Magic links ──────────────────────────────────────────────────────────────

def test_provisions_account_for_unknown_email(conn):
    d = conn.dialect_helper
    token = auth.create_magic_link(conn, d, "New.Person@Example.com")

    user = auth.consume_magic_link(conn, d, token)

    assert user is not None
    # Normalized on the way in, so the mixed-case address resolves to one account.
    assert user["email"] == "new.person@example.com"
    # Clicking the link is proof of control over the mailbox.
    assert user["email_verified"] == 1


def test_provisioned_account_cannot_password_login(conn):
    """The placeholder hash must be unusable, not merely unknown."""
    d = conn.dialect_helper
    token = auth.create_magic_link(conn, d, "nopw@example.com")
    user = auth.consume_magic_link(conn, d, token)

    row = dict(conn.execute(
        text("SELECT * FROM _auth WHERE id = :i"), {"i": user["id"]}
    ).mappings().first())

    assert not auth.verify_password("", row)
    assert not auth.verify_password(row["password_salt"], row)


def test_binds_to_existing_account(conn):
    d = conn.dialect_helper
    salt = auth.generate_salt()
    conn.execute(
        text("""INSERT INTO _auth (username, password_salt, password_hash, email)
                VALUES ('existing', :s, :h, 'existing@example.com')"""),
        {"s": salt, "h": auth.hash_password(salt, "hunter2222")},
    )
    existing_id = conn.execute(
        text("SELECT id FROM _auth WHERE email = 'existing@example.com'")
    ).scalar()

    token = auth.create_magic_link(conn, d, "existing@example.com")
    user = auth.consume_magic_link(conn, d, token)

    assert user["id"] == existing_id
    assert conn.execute(text("SELECT COUNT(*) FROM _auth")).scalar() == 1


def test_single_use(conn):
    d = conn.dialect_helper
    token = auth.create_magic_link(conn, d, "once@example.com")

    assert auth.consume_magic_link(conn, d, token) is not None
    assert auth.consume_magic_link(conn, d, token) is None


def test_expired_link_refused(conn):
    d = conn.dialect_helper
    token = auth.create_magic_link(conn, d, "stale@example.com", ttl=-10)

    assert auth.consume_magic_link(conn, d, token) is None


def test_unknown_token_refused(conn):
    d = conn.dialect_helper
    assert auth.consume_magic_link(conn, d, "not-a-real-token") is None


def test_purpose_is_scoped(conn):
    """A token minted for one purpose must not be redeemable for another."""
    d = conn.dialect_helper
    token = auth.create_magic_link(conn, d, "scoped@example.com", purpose="invite")

    assert auth.consume_magic_link(conn, d, token, purpose="login") is None
    assert auth.consume_magic_link(conn, d, token, purpose="invite") is not None


def test_malformed_email_rejected(conn):
    d = conn.dialect_helper
    with pytest.raises(ValueError):
        auth.create_magic_link(conn, d, "not-an-email")


# ── Password algorithms ──────────────────────────────────────────────────────

def test_sha256_is_the_default_and_perl_compatible():
    import hashlib
    salt = "abc"
    expected = hashlib.sha256((salt + "secret").encode()).hexdigest()

    assert auth.hash_password(salt, "secret") == expected
    assert auth.configured_password_algo() == "sha256"


def test_verify_dispatches_on_the_rows_algo():
    salt = auth.generate_salt()
    row = {"password_salt": salt,
           "password_hash": auth.hash_password(salt, "correct-horse"),
           "password_algo": "sha256"}

    assert auth.verify_password("correct-horse", row)
    assert not auth.verify_password("wrong", row)


def test_row_predating_the_column_reads_as_sha256():
    """Rows from before password_algo existed have no key at all."""
    salt = auth.generate_salt()
    row = {"password_salt": salt,
           "password_hash": auth.hash_password(salt, "legacy")}

    assert auth.verify_password("legacy", row)

    row_with_null = dict(row, password_algo=None)
    assert auth.verify_password("legacy", row_with_null)


def test_unsupported_algo_fails_loudly(monkeypatch):
    monkeypatch.setenv("SPWA_IDENTITY_PASSWORD_ALGO", "rot13")
    with pytest.raises(RuntimeError, match="not supported"):
        auth.configured_password_algo()


@pytest.mark.skipif(HAS_ARGON2, reason="argon2 is installed")
def test_argon2_without_the_extra_fails_loudly(monkeypatch):
    """Must raise, never silently fall back to the weaker scheme."""
    monkeypatch.setenv("SPWA_IDENTITY_PASSWORD_ALGO", "argon2id")
    with pytest.raises(RuntimeError, match="argon2 extra"):
        auth.configured_password_algo()


@pytest.mark.skipif(not HAS_ARGON2, reason="requires spwa[argon2]")
def test_argon2_roundtrip_and_lazy_upgrade(conn, monkeypatch):
    salt = auth.generate_salt()
    conn.execute(
        text("""INSERT INTO _auth (username, password_salt, password_hash,
                                   password_algo, email)
                VALUES ('drifter', :s, :h, 'sha256', 'drift@example.com')"""),
        {"s": salt, "h": auth.hash_password(salt, "old-password")},
    )
    user = dict(conn.execute(
        text("SELECT * FROM _auth WHERE username = 'drifter'")
    ).mappings().first())

    monkeypatch.setenv("SPWA_IDENTITY_PASSWORD_ALGO", "argon2id")
    auth.upgrade_password_hash(conn, user, "old-password")

    after = dict(conn.execute(
        text("SELECT * FROM _auth WHERE username = 'drifter'")
    ).mappings().first())

    assert after["password_algo"] == "argon2id"
    assert after["password_hash"].startswith("$argon2id$")
    # The whole point: the same password still works after migration.
    assert auth.verify_password("old-password", after)
    assert not auth.verify_password("something-else", after)


def test_upgrade_is_a_noop_when_already_current(conn):
    salt = auth.generate_salt()
    conn.execute(
        text("""INSERT INTO _auth (username, password_salt, password_hash,
                                   password_algo, email)
                VALUES ('stable', :s, :h, 'sha256', 'stable@example.com')"""),
        {"s": salt, "h": auth.hash_password(salt, "unchanged")},
    )
    user = dict(conn.execute(
        text("SELECT * FROM _auth WHERE username = 'stable'")
    ).mappings().first())

    auth.upgrade_password_hash(conn, user, "unchanged")

    after = dict(conn.execute(
        text("SELECT * FROM _auth WHERE username = 'stable'")
    ).mappings().first())
    assert after["password_hash"] == user["password_hash"]
