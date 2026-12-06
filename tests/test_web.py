"""spwa.web: json_body, and the startup check for async routes that use the db."""
import logging
import sys
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from spwa import auth, identity, mcp, tokens, web  # noqa: E402
from spwa.db import SQLDialect  # noqa: E402


def get_db():
    yield None


def _app():
    get_current_user = auth.make_get_current_user(get_db)
    app = FastAPI()

    @app.get("/sync")
    def sync_route(db=Depends(get_db)):
        return {}

    @app.get("/async-direct")
    async def async_direct(db=Depends(get_db)):
        return {}

    @app.get("/async-nodb")
    async def async_nodb():
        return {}

    sub = APIRouter()

    @sub.get("/async-via-user")
    async def async_via_user(user=Depends(get_current_user)):
        return {}

    app.include_router(sub, prefix="/sub")
    return app


def test_finds_async_routes_that_use_the_db(caplog):
    with caplog.at_level(logging.WARNING, logger="spwa.web"):
        found = web.warn_async_db_routes(_app(), get_db)
    assert sorted(r.endpoint.__name__ for r in found) == ["async_direct", "async_via_user"]
    assert "async_direct" in caplog.text and "Make it a plain def" in caplog.text


def test_spwa_routers_pass_their_own_check():
    app = FastAPI()
    dialect = SQLDialect("postgres")
    app.include_router(identity.router(get_db, dialect, magic_template="x.txt"))
    app.include_router(tokens.router(get_db, dialect))
    app.include_router(mcp.router(get_db, type(sys)("agent")))
    assert web.async_db_routes(app, get_db) == []


def test_json_body():
    app = FastAPI()

    @app.post("/echo")
    def echo(body=Depends(web.json_body)):
        return {"body": body}

    c = TestClient(app)
    assert c.post("/echo", json={"a": 1}).json() == {"body": {"a": 1}}
    assert c.post("/echo", json=[1]).json() == {"body": None}
    assert c.post("/echo", content=b"{nope").json() == {"body": None}
    assert c.post("/echo").json() == {"body": None}
