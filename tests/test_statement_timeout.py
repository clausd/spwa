"""
spwa.db statement timeout: on for web engines by default, off in cron.

Needs a local postgres reachable via peer auth, like the other runtime tests.
"""
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR / "src"))

from spwa import cron, db  # noqa: E402
from spwa.cli import deploy, project as project_mod  # noqa: E402

DB_NAME = "spwa_timeout_test"
URL = f"postgresql:///{DB_NAME}"


@pytest.fixture(scope="module", autouse=True)
def database():
    subprocess.run(["dropdb", "--if-exists", DB_NAME], check=True)
    subprocess.run(["createdb", DB_NAME], check=True)
    yield
    # Each test builds its own engine and pool; --force closes what they leave open.
    subprocess.run(["dropdb", "--if-exists", "--force", DB_NAME], check=True)


@pytest.fixture(autouse=True)
def no_env(monkeypatch):
    monkeypatch.delenv("SPWA_DB_STATEMENT_TIMEOUT_MS", raising=False)


def _timeout(engine) -> str:
    with engine.connect() as c:
        return c.execute(text("SHOW statement_timeout")).scalar()


def test_default_is_ten_seconds():
    engine, _ = db.make_engine(URL)
    assert _timeout(engine) == "10s"


def test_env_sets_it(monkeypatch):
    monkeypatch.setenv("SPWA_DB_STATEMENT_TIMEOUT_MS", "2500")
    engine, _ = db.make_engine(URL)
    assert _timeout(engine) == "2500ms"


def test_zero_turns_it_off(monkeypatch):
    monkeypatch.setenv("SPWA_DB_STATEMENT_TIMEOUT_MS", "0")
    engine, _ = db.make_engine(URL)
    assert _timeout(engine) == "0"


def test_argument_beats_env(monkeypatch):
    monkeypatch.setenv("SPWA_DB_STATEMENT_TIMEOUT_MS", "0")
    engine, _ = db.make_engine(URL, statement_timeout_ms=1234)
    assert _timeout(engine) == "1234ms"


def test_bad_env_fails_loudly(monkeypatch):
    monkeypatch.setenv("SPWA_DB_STATEMENT_TIMEOUT_MS", "10s")
    with pytest.raises(RuntimeError):
        db.make_engine(URL)


def test_runaway_query_is_cancelled():
    engine, _ = db.make_engine(URL, statement_timeout_ms=100)
    with pytest.raises(OperationalError, match="statement timeout"):
        with engine.connect() as c:
            c.execute(text("SELECT pg_sleep(2)"))


def test_survives_rollback_on_return():
    """The pool rolls back when a connection is returned; the SET must stick."""
    engine, _ = db.make_engine(URL, statement_timeout_ms=1500)
    for _ in range(3):
        with engine.connect() as c:
            c.execute(text("SELECT 1"))
            c.rollback()
    assert _timeout(engine) == "1500ms"


def test_cron_runs_tasks_with_it_off(monkeypatch):
    monkeypatch.setenv("SPWA_DB_STATEMENT_TIMEOUT_MS", "5000")
    seen = {}
    pkg = types.ModuleType("fakeapp")
    tasks = types.ModuleType("fakeapp.tasks")

    def job():
        engine, _ = db.make_engine(URL)
        seen["timeout"] = _timeout(engine)

    tasks.job = job
    monkeypatch.setitem(sys.modules, "fakeapp", pkg)
    monkeypatch.setitem(sys.modules, "fakeapp.tasks", tasks)
    assert cron._run_task("fakeapp", "job") == 0
    assert seen["timeout"] == "0"


def test_deploy_passes_stack_setting(tmp_path):
    (tmp_path / "spwa.toml").write_text('[app]\nname = "x"\n[capabilities]\ndb = true\n')
    proj = project_mod._load(tmp_path / "spwa.toml")
    stack = {"capabilities": {"db": {"engine": "postgres", "statement_timeout_ms": 30000}},
             "apps": {"x": {}}}
    env = deploy._service_env(proj, stack, "x")
    assert env["SPWA_DB_STATEMENT_TIMEOUT_MS"] == "30000"
    del stack["capabilities"]["db"]["statement_timeout_ms"]
    assert "SPWA_DB_STATEMENT_TIMEOUT_MS" not in deploy._service_env(proj, stack, "x")


def test_a_bare_postgres_url_uses_psycopg2():
    """SQLAlchemy 2.1 reads postgresql:// as psycopg 3, which spwa doesn't install."""
    for url in ("postgres:///x", "postgresql:///x", "postgresql+psycopg2:///x"):
        engine, _ = db.make_engine(url, statement_timeout_ms=0)
        assert engine.url.drivername == "postgresql+psycopg2"
        engine.dispose()
