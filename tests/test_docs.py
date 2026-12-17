"""
spwa.docs — JSON Patch on both sides, server ordering, history both ways, routes.

Like test_mcp.py this needs a local postgres reachable via peer auth. The
JavaScript side runs under node when it is installed.
"""
import json
import random
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR / "src"))

from spwa import auth, db, docs, mcp  # noqa: E402

DB_NAME = "spwa_docs_test"
NODE = shutil.which("node")

# (doc, ops, expected) with positional=True: the result, or "error". The
# JavaScript comparison below runs every case with positional False as well.
CASES = [
    ({"a": 1}, [{"op": "add", "path": "/b", "value": 2}], {"a": 1, "b": 2}),
    ({"a": 1}, [{"op": "add", "path": "/a", "value": 3}], {"a": 3}),
    ({"a": 1}, [{"op": "replace", "path": "/a", "value": [1]}], {"a": [1]}),
    ({"a": 1}, [{"op": "replace", "path": "/b", "value": 1}], "error"),
    ({"a": 1}, [{"op": "remove", "path": "/a"}], {}),
    ({"a": 1}, [{"op": "remove", "path": "/b"}], "error"),
    ({"a": 1}, [{"op": "remove", "path": ""}], "error"),
    ({"a": 1}, [{"op": "replace", "path": "", "value": [1, 2]}], [1, 2]),
    ({"a": 1}, [{"op": "add", "path": "a", "value": 1}], "error"),
    ({"a": 1}, [{"op": "move", "path": "/a", "from": "/b"}], "error"),
    ({"a": 1}, [{"op": "add", "path": "/b"}], "error"),
    ({"a": 1}, ["nope"], "error"),
    ({"a/b": 1, "m~n": 2}, [{"op": "replace", "path": "/a~1b", "value": 3},
                            {"op": "remove", "path": "/m~0n"}], {"a/b": 3}),
    ({"a": {"b": 1}}, [{"op": "add", "path": "/a/c/d", "value": 1}], "error"),
    ({"a": 5}, [{"op": "add", "path": "/a/b", "value": 1}], "error"),
    ({"l": [1, 2]}, [{"op": "add", "path": "/l/0", "value": 0}], {"l": [0, 1, 2]}),
    ({"l": [1, 2]}, [{"op": "add", "path": "/l/2", "value": 3}], {"l": [1, 2, 3]}),
    ({"l": [1, 2]}, [{"op": "add", "path": "/l/3", "value": 3}], "error"),
    ({"l": [1, 2]}, [{"op": "add", "path": "/l/-", "value": 3}], {"l": [1, 2, 3]}),
    ({"l": [1, 2]}, [{"op": "add", "path": "/l/01", "value": 3}], "error"),
    ({"l": [1, 2]}, [{"op": "remove", "path": "/l/0"}], {"l": [2]}),
    ({"l": [1, 2]}, [{"op": "remove", "path": "/l/2"}], "error"),
    ({"l": [1, 2]}, [{"op": "remove", "path": "/l/-"}], "error"),
    ({"l": [1, 2]}, [{"op": "replace", "path": "/l/1", "value": 9}], {"l": [1, 9]}),
    ({"l": [{"x": 1}]}, [{"op": "replace", "path": "/l/0/x", "value": 2}], {"l": [{"x": 2}]}),
    ({"a": 1}, [{"op": "test", "path": "/a", "value": 1.0}], {"a": 1}),
    ({"a": 1}, [{"op": "test", "path": "/a", "value": True}], "error"),
    ({"a": True}, [{"op": "test", "path": "/a", "value": 1}], "error"),
    ({"a": None}, [{"op": "test", "path": "/a", "value": None}], {"a": None}),
    ({"a": {"x": [1, {"y": "z"}]}}, [{"op": "test", "path": "/a", "value": {"x": [1, {"y": "z"}]}}],
     {"a": {"x": [1, {"y": "z"}]}}),
    ({"a": {"x": 1}}, [{"op": "test", "path": "/a", "value": {"x": 1, "y": 2}}], "error"),
    ({"a": [1]}, [{"op": "test", "path": "/a", "value": {"0": 1}}], "error"),
    ({"a": 1}, [{"op": "replace", "path": "/a", "value": 2}, {"op": "test", "path": "/a", "value": 1}], "error"),
    ({"a": 1}, [{"op": "add", "path": "/__proto__", "value": {"x": 1}}], {"a": 1, "__proto__": {"x": 1}}),
]


def _py(doc, ops, positional):
    try:
        return docs.apply_patch(doc, ops, positional=positional)
    except docs.StalePosition:
        return "stale"
    except docs.PatchError:
        return "error"


def test_python_patch_cases():
    for doc, ops, expected in CASES:
        assert _py(doc, ops, True) == expected, (doc, ops)


def test_positions_from_an_older_version():
    doc = {"l": [{"x": 1}, 2], "o": {"k": 1}}
    for path in ("/l/0", "/l/1", "/l/0/x"):
        assert _py(doc, [{"op": "replace", "path": path, "value": 0}], False) == "stale"
    assert _py(doc, [{"op": "add", "path": "/l/0", "value": 0}], False) == "stale"
    assert _py(doc, [{"op": "remove", "path": "/l/1"}], False) == "stale"
    assert _py(doc, [{"op": "add", "path": "/l/-", "value": 3}], False) == {"l": [{"x": 1}, 2, 3], "o": {"k": 1}}
    assert _py(doc, [{"op": "replace", "path": "/o/k", "value": 2}], False) == {"l": [{"x": 1}, 2], "o": {"k": 2}}


def test_failed_batch_changes_nothing():
    doc = {"a": 1}
    with pytest.raises(docs.PatchError, match="op 1"):
        docs.apply_patch(doc, [{"op": "add", "path": "/b", "value": 2}, {"op": "remove", "path": "/zz"}])
    assert doc == {"a": 1}


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_javascript_agrees_with_python(tmp_path):
    (tmp_path / "docs.mjs").write_text(docs.CLIENT_JS)
    cases = [{"doc": d, "ops": o, "positional": p} for d, o, _ in CASES for p in (True, False)]
    (tmp_path / "cases.json").write_text(json.dumps(cases))
    (tmp_path / "run.mjs").write_text("""
import { applyPatch, PatchError } from './docs.mjs';
import { readFileSync } from 'node:fs';
const cases = JSON.parse(readFileSync(new URL('./cases.json', import.meta.url)));
const out = cases.map(({ doc, ops, positional }) => {
    try { return applyPatch(doc, ops, { positional }); }
    catch (e) {
        if (!(e instanceof PatchError)) throw e;
        return e.message.includes('older version') ? 'stale' : 'error';
    }
});
process.stdout.write(JSON.stringify(out));
""")
    got = json.loads(subprocess.run([NODE, str(tmp_path / "run.mjs")], check=True,
                                    capture_output=True, text=True).stdout)
    want = [_py(c["doc"], c["ops"], c["positional"]) for c in cases]
    assert got == want


def _random_ops(doc, rng):
    """A batch of valid ops for doc, built by walking it."""
    ops = []
    for _ in range(rng.randint(1, 5)):
        paths = []

        def walk(node, path):
            paths.append((path, node))
            if isinstance(node, dict):
                for k, v in node.items():
                    walk(v, f"{path}/{k}")
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    walk(v, f"{path}/{i}")
        walk(doc, "")
        path, node = rng.choice(paths)
        value = rng.choice([1, "s", None, True, [1, 2], {"k": 1}])
        if isinstance(node, dict):
            op = {"op": "add", "path": f"{path}/{rng.choice('abcd')}", "value": value}
        elif isinstance(node, list):
            op = rng.choice([{"op": "add", "path": f"{path}/-", "value": value},
                             {"op": "add", "path": f"{path}/{rng.randint(0, len(node))}", "value": value}])
        elif path:
            op = rng.choice([{"op": "remove", "path": path}, {"op": "replace", "path": path, "value": value}])
        else:
            continue
        doc = docs.apply_patch(doc, [op])
        ops.append(op)
    return ops


def test_undo_takes_every_batch_back():
    rng = random.Random(7)
    for _ in range(300):
        doc = {"l": [1, {"x": [2]}], "o": {"p": None}}
        for _ in range(4):
            ops = _random_ops(doc, rng)
            if not ops:
                continue
            new, undo = docs.apply_with_undo(doc, ops)
            assert docs.apply_patch(new, undo) == doc, ops
            doc = new


# ── Storage and ordering ─────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def engine():
    subprocess.run(["dropdb", "--if-exists", DB_NAME], check=True)
    subprocess.run(["createdb", DB_NAME], check=True)
    subprocess.run(["psql", "-q", "-v", "ON_ERROR_STOP=1", DB_NAME,
                    "-f", str(BASE_DIR / "src/spwa/sql/framework-postgres.sql")],
                   check=True, stdout=subprocess.DEVNULL)
    eng, _ = db.make_engine(f"postgresql:///{DB_NAME}")
    yield eng
    eng.dispose()
    subprocess.run(["dropdb", "--if-exists", DB_NAME], check=True)


@pytest.fixture(autouse=True)
def clean(request):
    if "engine" not in request.fixturenames:
        yield
        return
    engine = request.getfixturevalue("engine")
    with engine.begin() as c:
        c.execute(text("DELETE FROM _docs"))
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


def _doc(engine, doc, key="board:1"):
    with engine.begin() as c:
        docs.create(c, key, doc)


def _apply(engine, ops, **kw):
    with engine.begin() as c:
        return docs.apply(c, "board:1", ops, **kw)


def test_create_get_apply(engine):
    _doc(engine, {"title": "t", "cards": {}})
    with engine.begin() as c:
        with pytest.raises(ValueError, match="exists"):
            docs.create(c, "board:1", {})
        with pytest.raises(ValueError):
            docs.create(c, "bad key", {})
    assert _apply(engine, [{"op": "replace", "path": "/title", "value": "u"}]) == 1
    assert _apply(engine, [{"op": "add", "path": "/cards/c1", "value": {"x": 1}}]) == 2
    with engine.connect() as c:
        assert docs.get(c, "board:1") == {"key": "board:1", "version": 2,
                                           "doc": {"title": "u", "cards": {"c1": {"x": 1}}}}
        assert docs.get(c, "board:2") is None
        assert [b["version"] for b in docs.ops_since(c, "board:1", 0)] == [1, 2]
    with engine.begin() as c, pytest.raises(docs.NotFound):
        docs.apply(c, "board:2", [{"op": "add", "path": "/x", "value": 1}])


def test_a_refused_batch_changes_nothing(engine):
    _doc(engine, {"a": 1})
    with pytest.raises(docs.Conflict) as e:
        _apply(engine, [{"op": "replace", "path": "/a", "value": 2}, {"op": "remove", "path": "/nope"}])
    assert e.value.version == 0
    with engine.connect() as c:
        assert docs.get(c, "board:1")["doc"] == {"a": 1}
    with pytest.raises(docs.PatchError):
        _apply(engine, [])


def test_stale_edits_follow_the_rule(engine):
    _doc(engine, {"title": "t", "l": [1, 2]})
    _apply(engine, [{"op": "add", "path": "/l/0", "value": 0}], client_id="bobtab001")      # v1, someone else
    # A key: last writer wins, even from an older version.
    assert _apply(engine, [{"op": "replace", "path": "/title", "value": "x"}], base=0) == 2
    # A position from an older version: refused.
    with pytest.raises(docs.Conflict, match="older version"):
        _apply(engine, [{"op": "remove", "path": "/l/1"}], base=0, client_id="alicetab1")
    # Appending is always fine.
    assert _apply(engine, [{"op": "add", "path": "/l/-", "value": 3}], base=0) == 3
    # The latest version, or no base at all, may use positions.
    assert _apply(engine, [{"op": "remove", "path": "/l/0"}], base=3) == 4
    assert _apply(engine, [{"op": "remove", "path": "/l/0"}]) == 5
    with pytest.raises(docs.Conflict, match="not a version"):
        _apply(engine, [{"op": "add", "path": "/z", "value": 1}], base=99)


def test_own_edits_dont_make_a_tab_stale(engine):
    _doc(engine, {"l": [1, 2, 3]})
    _apply(engine, [{"op": "remove", "path": "/l/0"}], base=0, client_id="alicetab1")
    # alice's next edit was made on her view (which had her first one): fine
    assert _apply(engine, [{"op": "remove", "path": "/l/0"}], base=0, client_id="alicetab1") == 2
    _apply(engine, [{"op": "add", "path": "/x", "value": 1}], client_id="bobtab001")
    with pytest.raises(docs.Conflict):
        _apply(engine, [{"op": "remove", "path": "/l/0"}], base=0, client_id="alicetab1")


def test_retries_apply_once(engine):
    _doc(engine, {"l": []})
    op = [{"op": "add", "path": "/l/-", "value": 1}]
    assert _apply(engine, op, op_id="op0000001") == 1
    assert _apply(engine, op, op_id="op0000001") == 1
    with engine.connect() as c:
        assert docs.get(c, "board:1")["doc"] == {"l": [1]}


def test_size_limits(engine, monkeypatch):
    _doc(engine, {})
    monkeypatch.setattr(docs, "MAX_DOC", 50)
    with pytest.raises(docs.Conflict, match="exceed"):
        _apply(engine, [{"op": "add", "path": "/x", "value": "y" * 60}])
    with pytest.raises(docs.PatchError, match="at most"):
        _apply(engine, [{"op": "add", "path": "/x", "value": 1}] * (docs.MAX_OPS + 1))


def test_history_runs_both_ways(engine):
    _doc(engine, {"title": "a", "l": []})
    _apply(engine, [{"op": "replace", "path": "/title", "value": "b"}])
    _apply(engine, [{"op": "add", "path": "/l/-", "value": 1}, {"op": "remove", "path": "/title"}])
    _apply(engine, [{"op": "replace", "path": "", "value": {"fresh": True}}])
    with engine.begin() as c:
        assert docs.at(c, "board:1", 0) == {"title": "a", "l": []}
        assert docs.at(c, "board:1", 1) == {"title": "b", "l": []}
        assert docs.at(c, "board:1", 2) == {"l": [1]}
        assert docs.at(c, "board:1", 3) == {"fresh": True}
        with pytest.raises(LookupError):
            docs.at(c, "board:1", 4)
        assert docs.restore(c, "board:1", 1) == 4
        assert docs.get(c, "board:1")["doc"] == {"title": "b", "l": []}
        assert docs.at(c, "board:1", 3) == {"fresh": True}           # the restore is undoable too
        assert docs.trim(c, "board:1", keep=2) == 2
        assert docs.at(c, "board:1", 2) == {"l": [1]}
        with pytest.raises(LookupError, match="trimmed"):
            docs.at(c, "board:1", 1)


def test_delete(engine):
    _doc(engine, {"a": 1})
    _apply(engine, [{"op": "add", "path": "/b", "value": 1}])
    with engine.begin() as c:
        assert docs.delete(c, "board:1")
        assert c.execute(text("SELECT COUNT(*) FROM _doc_ops")).scalar() == 0


def test_catch_up_replays_or_snapshots(engine):
    _doc(engine, {"n": 0})
    for i in range(3):
        _apply(engine, [{"op": "replace", "path": "/n", "value": i + 1}], client_id="tab000001")
    with engine.begin() as c:
        version, chunks = docs._catch_up(c, "board:1", 1)
        assert version == 3 and [ch.split("\n")[0] for ch in chunks] == ["event: ops", "event: ops"]
        assert json.loads(chunks[0].split("data: ")[1])["version"] == 2
        assert docs._catch_up(c, "board:1", 3) == (3, [])
        version, chunks = docs._catch_up(c, "board:1", None)
        assert chunks[0].startswith("event: snapshot") and '"n":3' in chunks[0]
        docs.trim(c, "board:1", keep=1)
        assert docs._catch_up(c, "board:1", 1)[1][0].startswith("event: snapshot")
        assert docs._catch_up(c, "board:1", 7)[1][0].startswith("event: snapshot")
        assert docs._catch_up(c, "board:2", None) is None


# ── Routes ───────────────────────────────────────────────────────────────────

def _may(db_, user, key, need):
    if key.startswith("secret"):
        return False
    return need == "read" or user["username"] != "viewer"


@pytest.fixture
def client(engine):
    app = FastAPI()
    app.include_router(docs.router(engine, _may))
    agent = types.ModuleType("fake_agent")

    @mcp.tool(scope="write")
    def retitle(conn, user, title: str) -> dict:
        """Rename the board."""
        return {"version": docs.apply(conn, "board:1", [{"op": "replace", "path": "/title", "value": title}],
                                      user=user)}

    agent.retitle = retitle
    app.include_router(mcp.router(db.get_db_dependency(engine), agent))
    return TestClient(app)


def bearer(t):
    return {"Authorization": f"Bearer {t}"}


def test_routes(engine, client):
    _doc(engine, {"title": "t", "l": [1]})
    alice, a_sess = _user(engine, "alice")
    _, v_sess = _user(engine, "viewer")

    assert client.get("/docs/board:1", headers=bearer(a_sess)).json() == {
        "key": "board:1", "version": 0, "doc": {"title": "t", "l": [1]}}
    assert client.get("/docs/board:1").status_code == 401
    assert client.get("/docs/board:9", headers=bearer(a_sess)).status_code == 404
    assert client.get("/docs/secret:1", headers=bearer(a_sess)).status_code == 404

    r = client.post("/docs/board:1/ops", headers=bearer(a_sess), json={
        "ops": [{"op": "replace", "path": "/title", "value": "u"}], "base": 0,
        "client_id": "alicetab1", "op_id": "op0000001"})
    assert r.json() == {"version": 1}
    r = client.post("/docs/board:1/ops", headers=bearer(a_sess), json={
        "ops": [{"op": "remove", "path": "/nope"}]})
    assert r.status_code == 409 and r.json()["version"] == 1
    assert client.post("/docs/board:1/ops", headers=bearer(a_sess), json={"ops": "x"}).status_code == 400
    assert client.post("/docs/board:1/ops", headers=bearer(a_sess),
                       json={"ops": [{"op": "add", "path": "/x", "value": 1}], "base": "1"}).status_code == 400
    assert client.post("/docs/board:1/ops", headers=bearer(a_sess),
                       json={"ops": [{"op": "add", "path": "/x", "value": 1}], "op_id": "x"}).status_code == 400
    assert client.post("/docs/board:1/ops", headers=bearer(v_sess),
                       json={"ops": [{"op": "add", "path": "/x", "value": 1}]}).status_code == 404

    with engine.connect() as c:
        (b,) = docs.ops_since(c, "board:1", 0)
    assert (b["actor"], b["channel"], b["client_id"], b["op_id"]) == ("alice", "web", "alicetab1", "op0000001")


def test_an_agent_edit_is_marked_mcp(engine, client):
    _doc(engine, {"title": "t"})
    alice, _ = _user(engine)
    with engine.begin() as c:
        tok, tok_id = auth.create_api_token(c, db.SQLDialect("postgres"), alice, "claude")
    r = client.post("/mcp", headers=bearer(tok), json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "retitle", "arguments": {"title": "by agent"}}})
    assert r.json()["result"]["structuredContent"] == {"version": 1}
    with engine.connect() as c:
        (b,) = docs.ops_since(c, "board:1", 0)
    assert (b["actor"], b["channel"]) == ("alice", "mcp")


def test_events_refuse_before_streaming(engine, client):
    _doc(engine, {})
    _, a_sess = _user(engine)
    assert client.get("/docs/board:1/events").status_code == 401
    assert client.get("/docs/board:9/events", headers=bearer(a_sess)).status_code == 404
    assert client.get("/docs/secret:1/events", headers=bearer(a_sess)).status_code == 404


def test_client_js_is_served(client):
    r = client.get("/docs.js")
    assert r.status_code == 200 and "export function openDoc" in r.text


# ── Collections: items stored one record each ────────────────────────────────

def _items_table(engine, key="outline:1"):
    with engine.connect() as c:
        return {r["item_id"]: (r["data"], r["version"]) for r in c.execute(
            text("SELECT item_id, data, version FROM _doc_items WHERE doc_key = :k"), {"k": key}).mappings()}


def _outline(engine):
    with engine.begin() as c:
        docs.create(c, "outline:1", {"title": "Plan", "columns": {"c1": {"name": "Status"}},
                                     "rows": {"r1": {"pos": "a0", "text": "one"},
                                              "r2": {"pos": "a1", "text": "two"}}},
                    collections=["rows"])


def _apply_o(engine, ops, **kw):
    with engine.begin() as c:
        return docs.apply(c, "outline:1", ops, **kw)


def test_collection_items_are_records(engine):
    _outline(engine)
    with engine.connect() as c:
        head = c.execute(text("SELECT doc FROM _docs WHERE doc_key = 'outline:1'")).scalar()
        assert head == {"title": "Plan", "columns": {"c1": {"name": "Status"}}}
        assert docs.get(c, "outline:1")["doc"]["rows"] == {"r1": {"pos": "a0", "text": "one"},
                                                             "r2": {"pos": "a1", "text": "two"}}
    assert _items_table(engine) == {"r1": ({"pos": "a0", "text": "one"}, 0),
                                    "r2": ({"pos": "a1", "text": "two"}, 0)}


def test_an_edit_touches_only_its_items(engine):
    _outline(engine)
    assert _apply_o(engine, [{"op": "replace", "path": "/rows/r1/text", "value": "ONE"}]) == 1
    assert _apply_o(engine, [{"op": "add", "path": "/rows/r3", "value": {"pos": "a2", "text": "three"}},
                             {"op": "add", "path": "/rows/r2/props", "value": {"c1": "done"}}]) == 2
    assert _apply_o(engine, [{"op": "replace", "path": "/title", "value": "Plan B"}]) == 3
    items = _items_table(engine)
    assert {i: v for i, (_, v) in items.items()} == {"r1": 1, "r2": 2, "r3": 2}
    assert _apply_o(engine, [{"op": "remove", "path": "/rows/r1"}]) == 4
    assert set(_items_table(engine)) == {"r2", "r3"}
    with engine.connect() as c:
        assert docs.get(c, "outline:1")["doc"] == {
            "title": "Plan B", "columns": {"c1": {"name": "Status"}},
            "rows": {"r2": {"pos": "a1", "text": "two", "props": {"c1": "done"}},
                     "r3": {"pos": "a2", "text": "three"}}}


def test_collections_keep_their_shape(engine):
    _outline(engine)
    for ops in ([{"op": "remove", "path": "/rows"}],
                [{"op": "replace", "path": "/rows", "value": [1]}],
                [{"op": "replace", "path": "", "value": {"title": "x"}}],
                [{"op": "replace", "path": "", "value": [1]}],
                [{"op": "add", "path": "/rows/" + "x" * 200, "value": {}}]):
        with pytest.raises(docs.Conflict):
            _apply_o(engine, ops)
    # a whole collection may be emptied or replaced, though
    _apply_o(engine, [{"op": "replace", "path": "/rows", "value": {"z": {"text": "only"}}}])
    assert set(_items_table(engine)) == {"z"}


def test_tests_and_missing_items(engine):
    _outline(engine)
    with pytest.raises(docs.Conflict):
        _apply_o(engine, [{"op": "remove", "path": "/rows/nope"}])
    with pytest.raises(docs.Conflict, match="test failed"):
        _apply_o(engine, [{"op": "test", "path": "/rows", "value": {}}])
    _apply_o(engine, [{"op": "test", "path": "/rows/r1/text", "value": "one"},
                      {"op": "replace", "path": "/rows/r1/text", "value": "uno"}])


def test_collection_history_and_restore(engine):
    _outline(engine)
    _apply_o(engine, [{"op": "remove", "path": "/rows/r2"}])
    _apply_o(engine, [{"op": "replace", "path": "/rows/r1/text", "value": "changed"}])
    with engine.begin() as c:
        assert docs.at(c, "outline:1", 0)["rows"]["r2"] == {"pos": "a1", "text": "two"}
        docs.restore(c, "outline:1", 0)
    assert {i: d for i, (d, _) in _items_table(engine).items()} == {
        "r1": {"pos": "a0", "text": "one"}, "r2": {"pos": "a1", "text": "two"}}


def test_create_checks_collections(engine):
    with engine.begin() as c:
        with pytest.raises(ValueError):
            docs.create(c, "o:2", {}, collections=["Rows"])
        with pytest.raises(ValueError):
            docs.create(c, "o:2", {"rows": []}, collections=["rows"])
        docs.create(c, "o:2", {"title": "t"}, collections=["rows"])
        assert docs.get(c, "o:2")["doc"] == {"title": "t", "rows": {}}


def test_find_items(engine):
    alice, _ = _user(engine)
    _outline(engine)
    with engine.begin() as c:
        docs.create(c, "outline:2", {"rows": {"q": {"text": ["Fix ", {"t": "login", "m": ["strong"]}],
                                                    "props": {"c1": "done"}}}}, collections=["rows"])
        docs.create(c, "outline:3", {"rows": {"s": {"text": "login secret", "props": {"c1": "done"}}}},
                    collections=["rows"])
    _apply_o(engine, [{"op": "add", "path": "/rows/r1/props", "value": {"c1": "done"}}],
             user={"id": alice, "_token": {"kind": "session"}})
    with engine.connect() as c:
        done = docs.find(c, ["outline:1", "outline:2"], "rows", contains={"props": {"c1": "done"}})
        assert [(r["doc_key"], r["item_id"]) for r in done] == [("outline:1", "r1"), ("outline:2", "q")]
        assert (done[0]["edited_by"], done[0]["channel"]) == ("alice", "web")
        assert done[1]["edited_by"] is None                       # untouched since create
        hits = docs.find(c, ["outline:1", "outline:2"], "rows", words="login")
        assert [r["item_id"] for r in hits] == ["q"]              # outline:3 not in keys
        assert docs.find(c, ["outline:1"], "rows", words="two")[0]["item_id"] == "r2"


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_docs_js_against_a_collection_doc(engine, tmp_path):
    """The browser client over a live server, with rows as records."""
    import socket
    import time as _time
    _outline(engine)
    _, a_sess = _user(engine, "alice")
    _, b_sess = _user(engine, "bob")
    app_py = tmp_path / "liveapp.py"
    app_py.write_text(f"""
from fastapi import FastAPI
from spwa import db, docs
engine, _ = db.make_engine("postgresql:///{DB_NAME}")
app = FastAPI()
app.include_router(docs.router(engine, lambda db, user, key, need: True))
""")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = subprocess.Popen([sys.executable, "-m", "uvicorn", "liveapp:app", "--port", str(port),
                               "--workers", "2", "--app-dir", str(tmp_path)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              env={**__import__("os").environ, "PYTHONPATH": str(BASE_DIR / "src")})
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), 0.1).close()
                break
            except OSError:
                _time.sleep(0.1)
        (tmp_path / "drive.mjs").write_text(f"""
const B = 'http://127.0.0.1:{port}';
const src = await (await fetch(`${{B}}/docs.js`)).text();
const {{ openDoc }} = await import('data:text/javascript,' + encodeURIComponent(src));
const open = (tok) => openDoc('outline:1', {{ token: tok, base: B }});
const a = open('{a_sess}'), b = open('{b_sess}');
await Promise.all([a.ready, b.ready]);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
for (let i = 0; i < 25; i++) {{
  a.apply([{{ op: 'add', path: `/rows/a${{i}}`, value: {{ pos: `b${{i}}`, text: `a${{i}}` }} }}]);
  b.apply([{{ op: 'add', path: `/rows/b${{i}}`, value: {{ pos: `c${{i}}`, text: `b${{i}}` }} }}]);
  if (i % 4 === 0) {{ a.apply([{{ op: 'replace', path: '/rows/r1/text', value: `a${{i}}` }}]);
                      b.apply([{{ op: 'replace', path: '/rows/r1/text', value: `b${{i}}` }}]); }}
  await sleep(Math.random() * 15);
}}
for (let t = 0; t < 100 && (a.pending || b.pending || a.version !== b.version); t++) await sleep(100);
await sleep(400);
const canon = (v) => Array.isArray(v) ? v.map(canon) : (v && typeof v === 'object')
  ? Object.fromEntries(Object.keys(v).sort().map((k) => [k, canon(v[k])])) : v;
process.stdout.write(JSON.stringify({{ a: canon(a.doc), b: canon(b.doc), version: a.version }}));
a.close(); b.close(); process.exit(0);
""")
        out = json.loads(subprocess.run([NODE, str(tmp_path / "drive.mjs")], check=True,
                                        capture_output=True, text=True, timeout=60).stdout)
    finally:
        server.terminate()
        server.wait(10)
    with engine.connect() as c:
        server_doc = docs.get(c, "outline:1")
    assert out["a"] == out["b"] == server_doc["doc"]
    assert out["version"] == server_doc["version"] == 64
    assert len(server_doc["doc"]["rows"]) == 52
