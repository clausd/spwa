"""spwa.docs — live JSON documents many people and agents edit at once.

A document is a JSON tree stored by spwa (_docs) under a key the app picks
("board:42"). Edits are JSON Patch batches (add, remove, replace, test). The
server puts them in one order: each batch locks the document, applies, bumps
its version and wakes every open stream. _doc_ops keeps that order with who
made each batch (actor, channel, token, as in spwa.history), so it is also
the document's edit history. Each batch also stores its inverse, so history
runs both ways: at(db, key, version) rebuilds any past state and
restore(db, key, version) brings one back as a new edit.

Concurrent edits, by one rule:

- An edit made against an older version still applies to object keys; the
  last write to a key wins.
- A path that picks an array element by position (/items/3) needs the latest
  version, since positions shift as others insert and delete. Made against an
  older version it is refused (409) and the client redoes it on fresh state.
  Edits since then by the same tab don't count; its view already had them.
  Appending (/items/-) is always fine.

So shape documents as objects keyed by stable ids ({"cards": {"c7": {...}}})
with arrays only where order is the point, and those edited by whole value.
Object key order is not kept (Postgres stores jsonb with its keys sorted):
where order matters, keep it in a field or an array.

Collections: a document can name top-level keys whose items are stored one
record each in _doc_items, instead of inside the document's own JSON:

    docs.create(db, "outline:7", {"title": "Plan", "rows": {}}, collections=["rows"])

Clients still see one tree ({"title": ..., "rows": {"<id>": {...}}}) and send
the same patches; an edit to /rows/<id>/... reads and writes that record only.
Each record knows the version that last changed it, so _doc_ops says who did.
find() searches items across documents by JSON containment and by words, on
GIN indexes. A collection always stays an object: it can be emptied or
replaced, never removed or turned into something else.

In the app:

    from spwa import docs

    def may(db, user, key: str, need: str) -> bool:     # need is "read" or "write"
        board = ...the row the key names...
        return workspaces.can(db, user, board["workspace_id"], "viewer" if need == "read" else "editor")

    app.include_router(docs.router(engine, may))
    docs.create(db, f"board:{board_id}", {"title": "New board", "cards": {}})   # from the app's own route

In the page:

    import { openDoc } from '/docs.js';
    const d = openDoc('board:42', { token, onChange: (doc, version) => render(doc) });
    await d.ready;
    d.apply([{ op: 'replace', path: '/title', value: 'Groceries' }]);
    // onReject(ops, error) is called for an edit the server refused

From an MCP tool or other server code:

    docs.apply(db, "board:42", [{"op": "add", "path": "/cards/c9", "value": {...}}], user=user)

Provides:
    GET  /docs/{key}                 → {key, version, doc}
    POST /docs/{key}/ops             {ops, base?, client_id?, op_id?} → {version}
                                     409 {error, version} when refused
    GET  /docs/{key}/events?since=N  SSE: `snapshot` {version, doc}, then `ops`
                                     {version, ops, client_id, op_id, actor} per batch;
                                     `gone` when access ends
    GET  /docs.js                    the browser client above

authorize(db, user, key, need) decides access; no is a 404. Streams re-check
it every REFRESH seconds. Documents are created and deleted by the app.
"""
from __future__ import annotations

import copy
import json
import re
from contextlib import aclosing
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import bindparam, text
from sqlalchemy.engine import Connection, Engine

from spwa import history, live
from spwa.auth import make_get_current_user
from spwa.db import get_db_dependency
from spwa.live import Hub, follow, sse
from spwa.web import json_body

CHANNEL = "spwa_docs"
REFRESH = 15
OPS = ("add", "remove", "replace", "test")
MAX_OPS = 100                 # per batch
MAX_BATCH = 64 * 1024         # bytes of JSON per batch
MAX_DOC = 1024 * 1024         # bytes of JSON per document
CATCH_UP = 500                # batches a stream replays before sending a snapshot instead
MAX_COLLECTIONS = 8
MAX_ITEM_ID = 128

KEY_RE = re.compile(r"\A[A-Za-z0-9_.:-]{1,128}\Z")
COLL_RE = re.compile(r"\A[a-z][a-z0-9_]{0,31}\Z")
ID_RE = re.compile(r"\A[A-Za-z0-9_-]{8,64}\Z")
INDEX_RE = re.compile(r"\A(0|[1-9][0-9]*)\Z")


class PatchError(ValueError):
    """An op that can't apply to the document as it is."""


class StalePosition(PatchError):
    """An array position from an older version of the document."""


class Conflict(Exception):
    """A batch the document refused; version is the document's current one."""

    def __init__(self, message: str, version: int):
        super().__init__(message)
        self.version = version


class NotFound(LookupError):
    pass


# ── JSON Patch (RFC 6902: add, remove, replace, test) ────────────────────────
# Mirrored in CLIENT_JS: both sides must agree exactly.

def _pointer(path) -> list[str]:
    if not isinstance(path, str):
        raise PatchError("path must be a string")
    if path == "":
        return []
    if not path.startswith("/"):
        raise PatchError(f"path must start with /: {path!r}")
    return [t.replace("~1", "/").replace("~0", "~") for t in path[1:].split("/")]


def _index(token: str, length: int, *, append_ok: bool) -> int:
    if token == "-" and append_ok:
        return length
    if not INDEX_RE.match(token):
        raise PatchError(f"{token!r} is not an array index")
    i = int(token)
    if i > length or (i == length and not append_ok):
        raise PatchError(f"index {i} is out of range")
    return i


def _same(a, b) -> bool:
    """JSON equality: 1 equals 1.0, but true does not equal 1."""
    if isinstance(a, list) or isinstance(b, list):
        return isinstance(a, list) and isinstance(b, list) and len(a) == len(b) \
            and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) or isinstance(b, dict):
        return isinstance(a, dict) and isinstance(b, dict) and a.keys() == b.keys() \
            and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    return type(a) is type(b) and a == b


def _child(node, token: str, path: str, positional: bool):
    if isinstance(node, dict):
        if token not in node:
            raise PatchError(f"{path} does not exist")
        return node[token]
    if isinstance(node, list):
        if not positional:
            raise StalePosition(f"{path} picks an array element by position in an older version")
        return node[_index(token, len(node), append_ok=False)]
    raise PatchError(f"{path} goes through a value that is not an object or array")


def _escape(token: str) -> str:
    return token.replace("~", "~0").replace("/", "~1")


def _apply_one(doc, op, positional: bool) -> tuple[Any, list]:
    """(new doc, the ops that undo this one)."""
    if not isinstance(op, dict):
        raise PatchError("each op must be an object")
    kind = op.get("op")
    if kind not in OPS:
        raise PatchError(f"op must be one of {', '.join(OPS)}")
    path = op.get("path")
    tokens = _pointer(path)
    if kind != "remove" and "value" not in op:
        raise PatchError(f"{kind} needs a value")
    value = op.get("value")

    if not tokens:
        if kind == "remove":
            raise PatchError("can't remove the whole document")
        if kind == "test":
            if not _same(doc, value):
                raise PatchError(f"test failed at {path!r}")
            return doc, []
        return copy.deepcopy(value), [{"op": "replace", "path": "", "value": doc}]

    parent = doc
    for t in tokens[:-1]:
        parent = _child(parent, t, path, positional)
    last = tokens[-1]
    undo: list = []

    if isinstance(parent, dict):
        if kind == "add":
            undo = ([{"op": "replace", "path": path, "value": parent[last]}] if last in parent
                    else [{"op": "remove", "path": path}])
            parent[last] = copy.deepcopy(value)
        elif last not in parent:
            raise PatchError(f"{path} does not exist")
        elif kind == "remove":
            undo = [{"op": "add", "path": path, "value": parent.pop(last)}]
        elif kind == "replace":
            undo = [{"op": "replace", "path": path, "value": parent[last]}]
            parent[last] = copy.deepcopy(value)
        elif not _same(parent[last], value):
            raise PatchError(f"test failed at {path}")
    elif isinstance(parent, list):
        if not positional and not (kind == "add" and last == "-"):
            raise StalePosition(f"{path} picks an array element by position in an older version")
        # The undo names the element by its resolved index: it runs against
        # exactly the state this op produced, so positions are safe there.
        at = "/" + "/".join(_escape(t) for t in tokens[:-1]) if len(tokens) > 1 else ""
        if kind == "add":
            i = _index(last, len(parent), append_ok=True)
            parent.insert(i, copy.deepcopy(value))
            undo = [{"op": "remove", "path": f"{at}/{i}"}]
        else:
            i = _index(last, len(parent), append_ok=False)
            if kind == "remove":
                undo = [{"op": "add", "path": f"{at}/{i}", "value": parent.pop(i)}]
            elif kind == "replace":
                undo = [{"op": "replace", "path": f"{at}/{i}", "value": parent[i]}]
                parent[i] = copy.deepcopy(value)
            elif not _same(parent[i], value):
                raise PatchError(f"test failed at {path}")
    else:
        raise PatchError(f"{path} goes through a value that is not an object or array")
    return doc, undo


def apply_patch(doc: Any, ops: list, *, positional: bool = True) -> Any:
    """ops applied to a copy of doc; all or nothing. positional=False refuses
    paths that pick array elements by position (appending with - is fine)."""
    return apply_with_undo(doc, ops, positional=positional)[0]


def apply_with_undo(doc: Any, ops: list, *, positional: bool = True) -> tuple[Any, list]:
    """(new doc, ops that take it back to doc)."""
    doc = copy.deepcopy(doc)
    undo: list = []
    for n, op in enumerate(ops):
        try:
            doc, back = _apply_one(doc, op, positional)
        except PatchError as e:
            raise type(e)(f"op {n}: {e}") from None
        undo[:0] = copy.deepcopy(back)
    return doc, undo


# ── Storage ──────────────────────────────────────────────────────────────────

def _dump(value) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _load(value):
    return json.loads(value) if isinstance(value, str) else value


def _is_pg(conn: Connection) -> bool:
    return conn.dialect.name == "postgresql"


def _json(conn: Connection, param: str) -> str:
    return f"CAST(:{param} AS JSONB)" if _is_pg(conn) else f":{param}"


def check_key(key: str) -> str:
    if not isinstance(key, str) or not KEY_RE.match(key):
        raise ValueError("a document key is 1-128 letters, digits, _ . : or -")
    return key


def _check_collections(collections) -> list[str]:
    names = list(collections)
    if len(names) > MAX_COLLECTIONS or len(set(names)) != len(names) \
            or not all(isinstance(c, str) and COLL_RE.match(c) for c in names):
        raise ValueError(f"collections: up to {MAX_COLLECTIONS} distinct names like 'rows'")
    return names


def _split(doc: Any, colls: list[str], *, creating: bool = False) -> tuple[Any, dict[str, dict]]:
    """(head, {coll: items}). Raises ValueError for a shape collections can't
    hold. Only a new document may leave a collection out (it starts empty)."""
    if not colls:
        return doc, {}
    if not isinstance(doc, dict):
        raise ValueError("a document with collections must stay an object")
    items = {}
    for c in colls:
        if c not in doc and not creating:
            raise ValueError(f"/{c} is a collection and can't be removed; empty it instead")
        value = doc.get(c, {})
        if not isinstance(value, dict):
            raise ValueError(f"/{c} is a collection: it must stay an object of items by id")
        for item_id in value:
            if not 1 <= len(item_id) <= MAX_ITEM_ID:
                raise ValueError(f"an item id in /{c} must be 1-{MAX_ITEM_ID} characters")
        items[c] = value
    return {k: v for k, v in doc.items() if k not in colls}, items


def _check_size(value, what: str) -> str:
    encoded = _dump(value)
    if len(encoded.encode()) > MAX_DOC:
        raise ValueError(f"{what} would exceed {MAX_DOC} bytes of JSON")
    return encoded


def _needed(ops: list, colls: list[str]) -> dict[str, set | None]:
    """Which items a batch can touch: {coll: {ids}}, or None for all of them."""
    need: dict[str, set | None] = {}
    for op in ops:
        try:
            tokens = _pointer(op.get("path") if isinstance(op, dict) else None)
        except PatchError:
            continue   # apply_patch will refuse it
        if not tokens:
            return {c: None for c in colls}
        c = tokens[0]
        if c not in colls or need.get(c, set()) is None:
            continue
        if len(tokens) == 1:
            need[c] = None
        else:
            need.setdefault(c, set()).add(tokens[1])
    return need


def _items(conn: Connection, key: str, coll: str, ids: set | None = None) -> dict:
    sql = "SELECT item_id, data FROM _doc_items WHERE doc_key = :k AND coll = :c"
    params: dict = {"k": key, "c": coll}
    if ids is not None:
        if not ids:
            return {}
        sql += " AND item_id IN :ids"
        params["ids"] = list(ids)
    stmt = text(sql + " ORDER BY item_id")
    if ids is not None:
        stmt = stmt.bindparams(bindparam("ids", expanding=True))
    return {r["item_id"]: _load(r["data"]) for r in conn.execute(stmt, params).mappings()}


def _write_items(conn: Connection, key: str, coll: str, before: dict, after: dict, version: int) -> None:
    for item_id, data in after.items():
        if item_id in before and _same(before[item_id], data):
            continue
        encoded = _check_size(data, f"/{coll}/{item_id}")
        params = {"k": key, "c": coll, "i": item_id, "data": encoded, "v": version}
        if item_id in before:
            conn.execute(text(f"UPDATE _doc_items SET data = {_json(conn, 'data')}, version = :v "
                              "WHERE doc_key = :k AND coll = :c AND item_id = :i"), params)
        else:
            conn.execute(text(f"INSERT INTO _doc_items (doc_key, coll, item_id, data, version) "
                              f"VALUES (:k, :c, :i, {_json(conn, 'data')}, :v)"), params)
    gone = [i for i in before if i not in after]
    if gone:
        conn.execute(text("DELETE FROM _doc_items WHERE doc_key = :k AND coll = :c AND item_id IN :ids")
                     .bindparams(bindparam("ids", expanding=True)), {"k": key, "c": coll, "ids": gone})


def create(conn: Connection, key: str, doc: Any = None, *, collections=()) -> None:
    """Start a document at version 0. Raises ValueError if the key is taken.

    collections names top-level keys whose items are stored one record each
    (see _doc_items): create(db, "doc:1", {"title": "t", "rows": {}}, collections=["rows"])."""
    check_key(key)
    colls = _check_collections(collections)
    head, items = _split({} if doc is None else doc, colls, creating=True)
    encoded = _check_size(head, "the document")
    if conn.execute(text("SELECT 1 FROM _docs WHERE doc_key = :k"), {"k": key}).first():
        raise ValueError(f"document {key} exists")
    conn.execute(text(f"INSERT INTO _docs (doc_key, version, doc, collections) "
                      f"VALUES (:k, 0, {_json(conn, 'doc')}, {_json(conn, 'colls')})"),
                 {"k": key, "doc": encoded, "colls": _dump(colls)})
    for c, value in items.items():
        _write_items(conn, key, c, {}, value, 0)


def get(conn: Connection, key: str) -> dict | None:
    """{key, version, doc} with every collection filled in, or None."""
    row = conn.execute(text("SELECT version, doc, collections FROM _docs WHERE doc_key = :k"),
                       {"k": key}).mappings().first()
    if not row:
        return None
    doc = _load(row["doc"])
    for c in _load(row["collections"]) or []:
        doc[c] = _items(conn, key, c)
    return {"key": key, "version": row["version"], "doc": doc}


def delete(conn: Connection, key: str) -> bool:
    """Delete a document and its history."""
    gone = conn.execute(text("DELETE FROM _docs WHERE doc_key = :k"), {"k": key}).rowcount == 1
    if gone:
        live.notify(conn, CHANNEL, key)
    return gone


def check_ops(ops) -> list:
    if not isinstance(ops, list) or not ops:
        raise PatchError("ops must be a non-empty list")
    if len(ops) > MAX_OPS:
        raise PatchError(f"at most {MAX_OPS} ops per batch")
    if len(_dump(ops).encode()) > MAX_BATCH:
        raise PatchError(f"a batch may be at most {MAX_BATCH} bytes of JSON")
    return ops


def apply(conn: Connection, key: str, ops: list, *, base: int | None = None,
          client_id: str | None = None, op_id: str | None = None,
          user: dict | None = None) -> int:
    """Apply one batch and return the document's new version.

    base is the version the edit was made against; None means "the latest"
    (fine for an agent that just read the document). op_id makes a retry
    harmless: a batch already applied returns its version again. Raises
    NotFound, PatchError for a malformed batch, Conflict when it can't apply."""
    check_ops(ops)
    if op_id is not None:
        done = conn.execute(text("SELECT version FROM _doc_ops WHERE doc_key = :k AND op_id = :o"),
                            {"k": key, "o": op_id}).scalar()
        if done is not None:
            return done

    row = conn.execute(text("SELECT version, doc, collections FROM _docs WHERE doc_key = :k FOR UPDATE"),
                       {"k": key}).mappings().first()
    if row is None:
        raise NotFound(key)
    version, head = row["version"], _load(row["doc"])
    colls = _load(row["collections"]) or []
    if base is not None and not 0 <= base <= version:
        raise Conflict(f"base {base} is not a version of this document", version)

    # Only the items this batch can reach are read; the rest stay put.
    loaded = {c: _items(conn, key, c, ids) for c, ids in _needed(ops, colls).items()}
    doc = {**head, **{c: loaded.get(c, {}) for c in colls}} if colls else head

    positional = base is None or base == version or (client_id is not None and not conn.execute(
        text("""SELECT 1 FROM _doc_ops WHERE doc_key = :k AND version > :base
                AND (client_id IS NULL OR client_id <> :cid) LIMIT 1"""),
        {"k": key, "base": base, "cid": client_id}).first())
    try:
        doc, undo = apply_with_undo(doc, ops, positional=positional)
        new_head, new_items = _split(doc, colls)
        encoded = _check_size(new_head, "the document")
    except (PatchError, ValueError) as e:
        raise Conflict(str(e), version) from None

    version += 1
    try:
        for c, before in loaded.items():
            _write_items(conn, key, c, before, new_items[c], version)
    except ValueError as e:
        raise Conflict(str(e), version - 1) from None
    conn.execute(text(f"UPDATE _docs SET version = :v, doc = {_json(conn, 'doc')}, "
                      "updated_at = CURRENT_TIMESTAMP WHERE doc_key = :k"),
                 {"v": version, "doc": encoded, "k": key})
    actor_id, channel, token_id = history.actor_fields(user)
    if _is_pg(conn):
        # As the history trigger does: who the request said it is (set_actor),
        # so an MCP call reads as "mcp", falling back to the user passed in.
        who = ("COALESCE(nullif(current_setting('spwa.actor_id', true), '')::integer, :actor), "
               "COALESCE(nullif(current_setting('spwa.channel', true), ''), :channel), "
               "COALESCE(nullif(current_setting('spwa.token_id', true), '')::integer, :token)")
    else:
        who = ":actor, :channel, :token"
    conn.execute(
        text(f"""INSERT INTO _doc_ops (doc_key, version, ops, undo, client_id, op_id,
                                       actor_id, channel, token_id)
                 VALUES (:k, :v, {_json(conn, 'ops')}, {_json(conn, 'undo')}, :cid, :oid, {who})"""),
        {"k": key, "v": version, "ops": _dump(ops), "undo": _dump(undo), "cid": client_id, "oid": op_id,
         "actor": actor_id, "channel": channel, "token": token_id},
    )
    live.notify(conn, CHANNEL, key)
    return version


def ops_since(conn: Connection, key: str, version: int, *, limit: int = CATCH_UP) -> list[dict]:
    """Batches after version, oldest first, with the actor's username."""
    rows = conn.execute(
        text("""
            SELECT o.version, o.ops, o.client_id, o.op_id, o.actor_id, u.username AS actor, o.channel, o.at
            FROM   _doc_ops o LEFT JOIN _auth u ON u.id = o.actor_id
            WHERE  o.doc_key = :k AND o.version > :v
            ORDER  BY o.version
            LIMIT  :lim
        """),
        {"k": key, "v": version, "lim": limit},
    ).mappings().all()
    return [{**r, "ops": _load(r["ops"])} for r in rows]


def at(conn: Connection, key: str, version: int) -> Any:
    """The document as it was at version, rebuilt by undoing later batches.
    Raises NotFound, or LookupError when trim() has forgotten that far back."""
    current = get(conn, key)
    if current is None:
        raise NotFound(key)
    if not 0 <= version <= current["version"]:
        raise LookupError(f"{key} has no version {version}")
    rows = conn.execute(
        text("SELECT version, undo FROM _doc_ops WHERE doc_key = :k AND version > :v ORDER BY version DESC"),
        {"k": key, "v": version},
    ).mappings().all()
    if [r["version"] for r in rows] != list(range(current["version"], version, -1)):
        raise LookupError(f"history of {key} before version {current['version'] - len(rows)} was trimmed")
    doc = current["doc"]
    for r in rows:
        doc = apply_patch(doc, _load(r["undo"]))
    return doc


def restore(conn: Connection, key: str, version: int, *, user: dict | None = None) -> int:
    """Make the document what it was at version, as one new batch: the restore
    is itself an edit, with an author, and can be undone the same way."""
    return apply(conn, key, [{"op": "replace", "path": "", "value": at(conn, key, version)}], user=user)


def trim(conn: Connection, key: str, *, keep: int = 1000) -> int:
    """Forget all but the newest `keep` batches of a document's history.
    Streams further behind than that get a snapshot instead."""
    newest = conn.execute(text("SELECT version FROM _docs WHERE doc_key = :k"), {"k": key}).scalar()
    if newest is None:
        return 0
    return conn.execute(text("DELETE FROM _doc_ops WHERE doc_key = :k AND version <= :v"),
                        {"k": key, "v": newest - keep}).rowcount


def find(conn: Connection, keys: list[str], coll: str, *, contains: dict | None = None,
         words: str | None = None, limit: int = 50) -> list[dict]:
    """Items of coll across the documents in keys (the caller says which the
    user may read), newest change first. contains is JSON containment
    ({"props": {"status": "done"}}); words matches any string inside the item.
    Each result has doc_key, item_id, data, version and who last edited it
    (edited_by, channel, edited_at; None for an item untouched since create).
    PostgreSQL only: both filters use _doc_items' GIN indexes."""
    if not _is_pg(conn):
        raise RuntimeError("docs.find needs PostgreSQL")
    sql = """
        SELECT i.doc_key, i.item_id, i.data, i.version,
               u.username AS edited_by, o.channel, o.at AS edited_at
        FROM   _doc_items i
        LEFT   JOIN _doc_ops o ON o.doc_key = i.doc_key AND o.version = i.version
        LEFT   JOIN _auth u    ON u.id = o.actor_id
        WHERE  i.doc_key = ANY(:keys) AND i.coll = :c
    """
    params: dict = {"keys": list(keys), "c": coll, "lim": limit}
    if contains is not None:
        sql += " AND i.data @> CAST(:contains AS JSONB)"
        params["contains"] = _dump(contains)
    if words:
        sql += """ AND jsonb_to_tsvector('simple', i.data, '["string"]')
                       @@ plainto_tsquery('simple', :words)"""
        params["words"] = words
    sql += " ORDER BY i.version DESC, i.doc_key, i.item_id LIMIT :lim"
    return [{**r, "data": _load(r["data"])} for r in conn.execute(text(sql), params).mappings()]


# ── Router ───────────────────────────────────────────────────────────────────

def _catch_up(conn: Connection, key: str, since: int | None) -> tuple[int, list[str]] | None:
    """SSE chunks taking a stream from `since` to now: the batches after it if
    they are all still there, else a snapshot. None if the document is gone."""
    if since is not None:
        batches = ops_since(conn, key, since)
        contiguous = all(b["version"] == since + 1 + i for i, b in enumerate(batches))
        if contiguous and len(batches) < CATCH_UP:
            current = conn.execute(text("SELECT version FROM _docs WHERE doc_key = :k"), {"k": key}).scalar()
            if current is None:
                return None
            if current == since + len(batches):
                return current, [sse("ops", _dump(_batch_event(b))) for b in batches]
    snap = get(conn, key)
    if snap is None:
        return None
    return snap["version"], [sse("snapshot", _dump({"version": snap["version"], "doc": snap["doc"]}))]


def _batch_event(b: dict) -> dict:
    return {"version": b["version"], "ops": b["ops"], "client_id": b["client_id"],
            "op_id": b["op_id"], "actor": b["actor"], "actor_id": b["actor_id"]}


def router(engine: Engine, authorize: Callable[[Connection, dict, str, str], bool], *,
           hub: Hub | None = None) -> APIRouter:
    """Build the /docs routes. authorize(db, user, key, need) with need "read" or "write"."""
    r = APIRouter(tags=["docs"])
    get_db = get_db_dependency(engine)
    get_user = make_get_current_user(get_db)
    hub = hub or live.hub_for(engine, CHANNEL)

    def _key(key: str) -> str:
        if not KEY_RE.match(key):
            raise HTTPException(status_code=404, detail="Not found")
        return key

    def _allowed(db: Connection, user: dict, key: str, need: str) -> None:
        if not authorize(db, user, key, need):
            raise HTTPException(status_code=404, detail="Not found")

    def _err(msg: str, status: int = 400, **extra) -> JSONResponse:
        return JSONResponse({"error": msg, **extra}, status_code=status)

    @r.get("/docs.js")
    def docs_js():
        return Response(CLIENT_JS, media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    @r.get("/docs/{key}")
    def read(key: str, user: dict = Depends(get_user), db: Connection = Depends(get_db)):
        _allowed(db, user, _key(key), "read")
        found = get(db, key)
        if found is None:
            raise HTTPException(status_code=404, detail="Not found")
        return found

    @r.post("/docs/{key}/ops")
    def post_ops(key: str, body: dict | None = Depends(json_body),
                 user: dict = Depends(get_user), db: Connection = Depends(get_db)):
        _allowed(db, user, _key(key), "write")
        body = body or {}
        base, client_id, op_id = body.get("base"), body.get("client_id"), body.get("op_id")
        if base is not None and (not isinstance(base, int) or isinstance(base, bool)):
            return _err("base must be a version number")
        for name, value in (("client_id", client_id), ("op_id", op_id)):
            if value is not None and (not isinstance(value, str) or not ID_RE.match(value)):
                return _err(f"{name} must be 8-64 letters, digits, - or _")
        try:
            version = apply(db, key, body.get("ops"), base=base, client_id=client_id,
                            op_id=op_id, user=user)
        except NotFound:
            raise HTTPException(status_code=404, detail="Not found")
        except Conflict as e:
            db.rollback()
            return _err(str(e), 409, version=e.version)
        except PatchError as e:
            return _err(str(e))
        return {"version": version}

    @r.get("/docs/{key}/events")
    async def events(key: str, request: Request, since: int | None = None):
        _key(key)
        authorization = request.headers.get("authorization")
        last: int | None = since

        def check() -> list[str] | int:
            nonlocal last
            with engine.connect() as conn:
                try:
                    user = get_user(request, authorization, conn)
                    allowed = authorize(conn, user, key, "read")
                except HTTPException as e:
                    return e.status_code
                if not allowed:
                    return 404
                caught = _catch_up(conn, key, last)
                conn.commit()
                if caught is None:
                    return 404
                last, chunks = caught
                return chunks

        first = await run_in_threadpool(check)
        if isinstance(first, int):
            raise HTTPException(status_code=first,
                                detail="Unauthorized" if first == 401 else "Not found")
        pending = [first]

        async def step() -> list[str] | None:
            if pending:
                return pending.pop()
            result = await run_in_threadpool(check)
            return None if isinstance(result, int) else result

        async def body():
            async with aclosing(follow(key, step, hub, interval=REFRESH)) as chunks:
                async for chunk in chunks:
                    yield chunk

        return StreamingResponse(body(), media_type="text/event-stream", headers=live.SSE_HEADERS)

    return r


CLIENT_JS = r"""// Served by spwa.docs: see its docstring.
// applyPatch mirrors the server's JSON Patch exactly.
const OPS = ['add', 'remove', 'replace', 'test'];

export class PatchError extends Error {}

const isObj = (v) => v !== null && typeof v === 'object' && !Array.isArray(v);
const own = (o, k) => Object.prototype.hasOwnProperty.call(o, k);
const clone = (v) => (v === undefined ? v : JSON.parse(JSON.stringify(v)));
const put = (o, k, v) => Object.defineProperty(o, k, { value: v, writable: true, enumerable: true, configurable: true });

function pointer(path) {
    if (typeof path !== 'string') throw new PatchError('path must be a string');
    if (path === '') return [];
    if (!path.startsWith('/')) throw new PatchError(`path must start with /: ${path}`);
    return path.slice(1).split('/').map((t) => t.replaceAll('~1', '/').replaceAll('~0', '~'));
}

function index(token, length, appendOk) {
    if (token === '-' && appendOk) return length;
    if (!/^(0|[1-9][0-9]*)$/.test(token)) throw new PatchError(`${token} is not an array index`);
    const i = Number(token);
    if (i > length || (i === length && !appendOk)) throw new PatchError(`index ${i} is out of range`);
    return i;
}

function same(a, b) {
    if (Array.isArray(a) || Array.isArray(b)) {
        return Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((x, i) => same(x, b[i]));
    }
    if (isObj(a) || isObj(b)) {
        if (!isObj(a) || !isObj(b)) return false;
        const ka = Object.keys(a);
        return ka.length === Object.keys(b).length && ka.every((k) => own(b, k) && same(a[k], b[k]));
    }
    return a === b;
}

function child(node, token, path, positional) {
    if (Array.isArray(node)) {
        if (!positional) throw new PatchError(`${path} picks an array element by position in an older version`);
        return node[index(token, node.length, false)];
    }
    if (isObj(node)) {
        if (!own(node, token)) throw new PatchError(`${path} does not exist`);
        return node[token];
    }
    throw new PatchError(`${path} goes through a value that is not an object or array`);
}

function applyOne(doc, op, positional) {
    if (!isObj(op)) throw new PatchError('each op must be an object');
    const kind = op.op;
    if (!OPS.includes(kind)) throw new PatchError(`op must be one of ${OPS.join(', ')}`);
    const path = op.path;
    const tokens = pointer(path);
    if (kind !== 'remove' && !own(op, 'value')) throw new PatchError(`${kind} needs a value`);
    const value = op.value;

    if (!tokens.length) {
        if (kind === 'remove') throw new PatchError("can't remove the whole document");
        if (kind === 'test') {
            if (!same(doc, value)) throw new PatchError(`test failed at '${path}'`);
            return doc;
        }
        return clone(value);
    }
    let parent = doc;
    for (const t of tokens.slice(0, -1)) parent = child(parent, t, path, positional);
    const last = tokens[tokens.length - 1];

    if (isObj(parent)) {
        if (kind === 'add') put(parent, last, clone(value));
        else if (!own(parent, last)) throw new PatchError(`${path} does not exist`);
        else if (kind === 'remove') delete parent[last];
        else if (kind === 'replace') put(parent, last, clone(value));
        else if (!same(parent[last], value)) throw new PatchError(`test failed at ${path}`);
    } else if (Array.isArray(parent)) {
        if (!positional && !(kind === 'add' && last === '-')) {
            throw new PatchError(`${path} picks an array element by position in an older version`);
        }
        if (kind === 'add') parent.splice(index(last, parent.length, true), 0, clone(value));
        else {
            const i = index(last, parent.length, false);
            if (kind === 'remove') parent.splice(i, 1);
            else if (kind === 'replace') parent[i] = clone(value);
            else if (!same(parent[i], value)) throw new PatchError(`test failed at ${path}`);
        }
    } else {
        throw new PatchError(`${path} goes through a value that is not an object or array`);
    }
    return doc;
}

export function applyPatch(doc, ops, { positional = true } = {}) {
    let out = clone(doc);
    ops.forEach((op, n) => {
        try { out = applyOne(out, op, positional); }
        catch (e) { throw e instanceof PatchError ? new PatchError(`op ${n}: ${e.message}`) : e; }
    });
    return out;
}

const newId = () => crypto.randomUUID().replaceAll('-', '');

export function openDoc(key, { token, onChange = () => {}, onReject = () => {}, base = '' } = {}) {
    const clientId = newId();
    const url = `${base}/docs/${encodeURIComponent(key)}`;
    const headers = () => ({
        'Authorization': `Bearer ${typeof token === 'function' ? token() : token}`,
        'Content-Type': 'application/json',
    });
    let confirmed = null;   // {version, doc}: the server's state, in its order
    let pending = [];       // this tab's edits not yet seen coming back: {opId, ops, base, ackedAt}
    let view;               // confirmed + pending: what the user sees
    let sending = false, stopped = false, abort = null, resolveReady;
    const ready = new Promise((res) => { resolveReady = res; });

    function recompute() {
        let doc = confirmed.doc;
        for (const p of pending) {
            try { doc = applyPatch(doc, p.ops); } catch { /* the server will refuse it too */ }
        }
        view = doc;
        onChange(view, confirmed.version);
    }

    function settle() {
        // Edits the server applied at or before the confirmed version are in it.
        pending = pending.filter((p) => !(p.ackedAt && p.ackedAt <= confirmed.version));
    }

    async function flush() {
        if (sending || stopped || !confirmed) return;
        const next = pending.find((p) => !p.ackedAt);
        if (!next) return;
        sending = true;
        try {
            const r = await fetch(`${url}/ops`, {
                method: 'POST', headers: headers(),
                body: JSON.stringify({ ops: next.ops, base: next.base, client_id: clientId, op_id: next.opId }),
            });
            if (r.ok) {
                next.ackedAt = (await r.json()).version;
                settle();
            } else if (r.status === 409 || r.status === 400) {
                const err = await r.json();
                pending = pending.filter((p) => p !== next);
                recompute();
                onReject(next.ops, err.error);
            } else if (r.status === 401 || r.status === 404) {
                return close();
            } else {
                throw new Error(`HTTP ${r.status}`);
            }
        } catch {
            sending = false;
            setTimeout(flush, 2000);   // same op_id, so a retry can't apply twice
            return;
        }
        sending = false;
        flush();
    }

    function onEvent(event, data) {
        if (event === 'snapshot') {
            confirmed = { version: data.version, doc: data.doc };
            settle();
            recompute();
            resolveReady();
            flush();
        } else if (event === 'ops') {
            if (!confirmed || data.version !== confirmed.version + 1) return false;   // a gap: reconnect
            confirmed = { version: data.version, doc: applyPatch(confirmed.doc, data.ops) };
            pending = pending.filter((p) => p.opId !== data.op_id);
            settle();
            recompute();
        } else if (event === 'gone') {
            close();
        }
        return true;
    }

    async function listen() {
        let wait = 1000;
        while (!stopped) {
            abort = new AbortController();
            try {
                const since = confirmed ? `?since=${confirmed.version}` : '';
                const r = await fetch(`${url}/events${since}`, { headers: headers(), signal: abort.signal });
                if (r.status === 401 || r.status === 404) return close();
                if (!r.ok) throw new Error(`HTTP ${r.status}`);
                wait = 1000;
                const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
                let buf = '', gap = false;
                read: for (;;) {
                    const { value, done } = await reader.read();
                    if (done) break;
                    buf += value;
                    let i;
                    while ((i = buf.indexOf('\n\n')) >= 0) {
                        const chunk = buf.slice(0, i);
                        buf = buf.slice(i + 2);
                        const event = /^event: (.*)$/m.exec(chunk)?.[1];
                        const data = /^data: (.*)$/m.exec(chunk)?.[1];
                        if (!event || data === undefined) continue;
                        if (onEvent(event, JSON.parse(data)) === false) { gap = true; abort.abort(); break read; }
                        if (stopped) return;
                    }
                }
                if (gap) continue;   // missed a batch: reconnect at once, from confirmed.version
            } catch { if (stopped) return; }
            await new Promise((res) => setTimeout(res, wait));
            wait = Math.min(wait * 2, 30000);
        }
    }

    function close() {
        stopped = true;
        abort?.abort();
    }

    listen();
    return {
        clientId,
        ready,
        get doc() { return view; },
        get version() { return confirmed?.version; },
        get pending() { return pending.length; },
        apply(ops) {
            if (!confirmed) throw new Error('the document has not loaded yet: await ready');
            applyPatch(view, ops);   // throws PatchError now rather than at the server
            pending.push({ opId: newId(), ops, base: confirmed.version, ackedAt: null });
            recompute();
            flush();
        },
        close,
    };
}
"""
