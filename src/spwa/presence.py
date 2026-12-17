"""spwa.presence — who else has this resource open, live.

A room is any name the app picks for a resource ("list:42", "doc:7"). Each
open tab joins it with a random client_id, sends a heartbeat every HEARTBEAT
seconds and is gone TTL seconds after its last one (or at once, on leave).
A tab can share a small JSON state with the room, e.g. {"editing": "title"}.

    from spwa import presence

    def may_see(db, user, room: str) -> bool:      # the app decides who may join
        kind, _, key = room.partition(":")
        row = kind == "list" and key.isdigit() and spwa.db.get_row(db, "lists", {"id": int(key)})
        return bool(row) and workspaces.can(db, user, row["workspace_id"], "viewer")

    app.include_router(presence.router(engine, may_see))

and in the page:

    import { joinPresence } from '/presence.js';
    const p = joinPresence('list:42', { token, onChange: (here) => render(here) });
    p.setState({ editing: 'title' });   // optional
    p.leave();                          // also done on pagehide

`here` is [{client_id, user_id, username, state}], one entry per tab and
including this one (p.clientId), so the app decides how to group by user.

Provides:
    POST   /presence/{room}              {client_id, state?} → {here, ttl, heartbeat}
    DELETE /presence/{room}/{client_id}  → {ok: 1}
    GET    /presence/{room}/events       Server-Sent Events: `here` with the list on each
                                         change, `gone` when access ends
    GET    /presence.js                  the browser client above

Every route needs get_current_user's bearer token and authorize(db, user, room)
to say yes; a refusal is a 404. EventSource can't send an Authorization header,
so presence.js reads the stream with fetch instead.

How changes travel: a heartbeat that changes something (a new tab, a new
state, a leave) does NOTIFY spwa_presence, '<room>'. Each worker process keeps
one LISTEN connection (Hub) and wakes its streams for that room. A stream also
refreshes every REFRESH seconds, which notices expired tabs and re-checks the
token and authorize, so access that is revoked ends the stream. A stream holds
no pooled connection while it waits. On MySQL there is no NOTIFY: streams only
refresh on that timer.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import AsyncIterator, Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from spwa.auth import make_get_current_user
from spwa.db import SQLDialect, get_db_dependency
from spwa.web import json_body

log = logging.getLogger("spwa.presence")

TTL = 30             # seconds a tab stays present after its last heartbeat
HEARTBEAT = 10       # seconds between heartbeats (presence.js)
REFRESH = 15         # seconds between a stream's own refreshes
COALESCE = 0.2       # seconds a stream waits after a wake-up, so a burst costs one query
MAX_STATE = 2048     # bytes of JSON state per tab
CHANNEL = "spwa_presence"

ROOM_RE = re.compile(r"\A[A-Za-z0-9_.:-]{1,128}\Z")
CLIENT_RE = re.compile(r"\A[A-Za-z0-9_-]{8,64}\Z")


class Taken(Exception):
    """The client_id is in use by another user."""


def _dialect(conn: Connection) -> SQLDialect:
    return SQLDialect("postgres" if conn.dialect.name == "postgresql" else "mysql")


def _encode(state: dict | None) -> str:
    return json.dumps(state or {}, separators=(",", ":"), sort_keys=True)


def notify(conn: Connection, room: str) -> None:
    """Wake every stream on room, in every worker, once this transaction commits."""
    if conn.dialect.name == "postgresql":
        conn.execute(text("SELECT pg_notify(:ch, :room)"), {"ch": CHANNEL, "room": room})


# ── The table ────────────────────────────────────────────────────────────────

def join(conn: Connection, room: str, client_id: str, user_id: int,
         state: dict | None = None) -> bool:
    """Record a heartbeat. Returns True when the room should hear about it (a
    tab arrived, came back, or changed its state). Raises Taken if another
    user holds this client_id."""
    d = _dialect(conn)
    now = int(time.time())
    encoded = _encode(state)
    prev = conn.execute(
        text(f"""
            SELECT user_id, state, seen_at > {d.from_unixtime(':since')} AS fresh
            FROM   _presence WHERE room = :room AND client_id = :cid
        """),
        {"room": room, "cid": client_id, "since": now - TTL},
    ).mappings().first()
    if prev and prev["user_id"] != user_id:
        raise Taken(client_id)
    if prev:
        conn.execute(
            text(f"UPDATE _presence SET state = :state, seen_at = {d.from_unixtime(':now')} "
                 "WHERE room = :room AND client_id = :cid"),
            {"state": encoded, "now": now, "room": room, "cid": client_id},
        )
    else:
        conn.execute(
            text(f"INSERT INTO _presence (room, client_id, user_id, state, seen_at) "
                 f"VALUES (:room, :cid, :uid, :state, {d.from_unixtime(':now')})"),
            {"room": room, "cid": client_id, "uid": user_id, "state": encoded, "now": now},
        )
    # Tidy the room's long-gone tabs while we're here.
    conn.execute(
        text(f"DELETE FROM _presence WHERE room = :room AND seen_at < {d.from_unixtime(':old')}"),
        {"room": room, "old": now - 10 * TTL},
    )
    changed = prev is None or not prev["fresh"] or prev["state"] != encoded
    if changed:
        notify(conn, room)
    return changed


def leave(conn: Connection, room: str, client_id: str, user_id: int) -> bool:
    """Remove a tab at once; False if it wasn't there (or isn't this user's)."""
    gone = conn.execute(
        text("DELETE FROM _presence WHERE room = :room AND client_id = :cid AND user_id = :uid"),
        {"room": room, "cid": client_id, "uid": user_id},
    ).rowcount == 1
    if gone:
        notify(conn, room)
    return gone


def here(conn: Connection, room: str) -> list[dict]:
    """The tabs present in room: [{client_id, user_id, username, state}]."""
    d = _dialect(conn)
    rows = conn.execute(
        text(f"""
            SELECT p.client_id, p.user_id, u.username, p.state
            FROM   _presence p
            JOIN   _auth u ON u.id = p.user_id
            WHERE  p.room = :room AND p.seen_at > {d.from_unixtime(':since')}
            ORDER  BY p.user_id, p.client_id
        """),
        {"room": room, "since": int(time.time()) - TTL},
    ).mappings().all()
    return [{**r, "state": json.loads(r["state"])} for r in rows]


def sweep(conn: Connection) -> int:
    """Delete every expired row, in all rooms; for a cron task if rooms come and go."""
    d = _dialect(conn)
    return conn.execute(
        text(f"DELETE FROM _presence WHERE seen_at < {d.from_unixtime(':since')}"),
        {"since": int(time.time()) - TTL},
    ).rowcount


# ── Fan-out within one worker ────────────────────────────────────────────────

class Hub:
    """One LISTEN connection per process, waking the streams open on a room.

    If it can't connect, or loses its connection, streams carry on with their
    timed refreshes and the next subscribe tries again."""

    RETRY_AFTER = 10

    def __init__(self, dsn: str, channel: str = CHANNEL):
        self.dsn, self.channel = dsn, channel
        self._subs: dict[str, set[asyncio.Event]] = {}
        self._conn = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock: asyncio.Lock | None = None
        self._failed_at = 0.0

    @property
    def listening(self) -> bool:
        return self._conn is not None

    async def subscribe(self, room: str) -> asyncio.Event:
        ev = asyncio.Event()
        self._subs.setdefault(room, set()).add(ev)
        await self.ensure()
        return ev

    def unsubscribe(self, room: str, ev: asyncio.Event) -> None:
        subs = self._subs.get(room)
        if subs:
            subs.discard(ev)
            if not subs:
                del self._subs[room]

    async def ensure(self) -> None:
        loop = asyncio.get_running_loop()
        if self._conn is not None and self._loop is loop:
            return
        if self._lock is None or self._loop is not loop:
            self._drop()
            self._lock, self._loop = asyncio.Lock(), loop
        async with self._lock:
            if self._conn is not None or time.monotonic() - self._failed_at < self.RETRY_AFTER:
                return
            try:
                conn = await asyncio.to_thread(self._connect)
            except Exception as e:  # noqa: BLE001
                self._failed_at = time.monotonic()
                log.warning("presence: no LISTEN connection (%s); streams fall back to polling", e)
                return
            loop.add_reader(conn.fileno(), self._readable)
            self._conn = conn

    def _connect(self):
        import psycopg2
        from psycopg2.extensions import ISOLATION_LEVEL_AUTOCOMMIT
        conn = psycopg2.connect(self.dsn)
        conn.set_isolation_level(ISOLATION_LEVEL_AUTOCOMMIT)
        with conn.cursor() as cur:
            cur.execute(f"LISTEN {self.channel}")
        return conn

    def _readable(self) -> None:
        try:
            self._conn.poll()
        except Exception as e:  # noqa: BLE001
            log.warning("presence: LISTEN connection lost (%s)", e)
            self._drop()
            self._failed_at = time.monotonic()
            for subs in self._subs.values():
                for ev in subs:
                    ev.set()
            return
        while self._conn.notifies:
            n = self._conn.notifies.pop(0)
            for ev in self._subs.get(n.payload, ()):
                ev.set()

    def _drop(self) -> None:
        if self._conn is None:
            return
        try:
            if self._loop is not None and not self._loop.is_closed():
                self._loop.remove_reader(self._conn.fileno())
        except Exception:  # noqa: BLE001
            pass
        try:
            self._conn.close()
        except Exception:  # noqa: BLE001
            pass
        self._conn = None


async def stream(room: str, refresh: Callable[[], Awaitable[str | None]],
                 hub: Hub | None, *, interval: float = REFRESH) -> AsyncIterator[str]:
    """SSE text for one open stream. refresh() returns the room's JSON, or None
    when the viewer may no longer see it."""
    ev = await hub.subscribe(room) if hub else asyncio.Event()
    last = None
    try:
        while True:
            ev.clear()
            payload = await refresh()
            if payload is None:
                yield "event: gone\ndata: {}\n\n"
                return
            if payload != last:
                yield f"event: here\ndata: {payload}\n\n"
                last = payload
            try:
                await asyncio.wait_for(ev.wait(), interval)
                await asyncio.sleep(COALESCE)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
                if hub:
                    await hub.ensure()
    finally:
        if hub:
            hub.unsubscribe(room, ev)


# ── Router ───────────────────────────────────────────────────────────────────

CLIENT_JS = """\
// Served by spwa.presence: see its docstring.
const HEARTBEAT_MS = __HEARTBEAT__ * 1000;

export function joinPresence(room, { token, state = {}, onChange = () => {}, base = '' } = {}) {
    const clientId = crypto.randomUUID().replaceAll('-', '');
    const url = `${base}/presence/${encodeURIComponent(room)}`;
    const headers = () => ({
        'Authorization': `Bearer ${typeof token === 'function' ? token() : token}`,
        'Content-Type': 'application/json',
    });
    let current = state, stopped = false, abort = null;

    async function beat() {
        if (stopped) return;
        try {
            const r = await fetch(url, { method: 'POST', headers: headers(),
                                         body: JSON.stringify({ client_id: clientId, state: current }) });
            if (r.ok) onChange((await r.json()).here);
            else if (r.status === 401 || r.status === 404) stop();
        } catch { /* offline: the next beat tries again */ }
    }

    async function listen() {
        let wait = 1000;
        while (!stopped) {
            abort = new AbortController();
            try {
                const r = await fetch(`${url}/events`, { headers: headers(), signal: abort.signal });
                if (r.status === 401 || r.status === 404) return stop();
                if (!r.ok) throw new Error(`HTTP ${r.status}`);
                wait = 1000;
                const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
                let buf = '';
                for (;;) {
                    const { value, done } = await reader.read();
                    if (done) break;
                    buf += value;
                    let i;
                    while ((i = buf.indexOf('\\n\\n')) >= 0) {
                        const chunk = buf.slice(0, i);
                        buf = buf.slice(i + 2);
                        const event = /^event: (.*)$/m.exec(chunk)?.[1];
                        const data = /^data: (.*)$/m.exec(chunk)?.[1];
                        if (event === 'here') onChange(JSON.parse(data).here);
                        if (event === 'gone') { onChange([]); return stop(); }
                    }
                }
            } catch { if (stopped) return; }
            await new Promise((res) => setTimeout(res, wait));
            wait = Math.min(wait * 2, 30000);
        }
    }

    const timer = setInterval(beat, HEARTBEAT_MS);
    function stop() {
        stopped = true;
        clearInterval(timer);
        removeEventListener('pagehide', leave);
        abort?.abort();
    }
    function leave() {
        if (stopped) return;
        stop();
        fetch(`${url}/${clientId}`, { method: 'DELETE', headers: headers(), keepalive: true }).catch(() => {});
    }
    addEventListener('pagehide', leave);
    beat();
    listen();
    return { clientId, setState(s) { current = s; beat(); }, leave };
}
"""


def _hub_for(engine: Engine) -> Hub | None:
    if engine.dialect.name != "postgresql":
        return None
    return Hub(engine.url.set(drivername="postgresql").render_as_string(hide_password=False))


def router(engine: Engine, authorize: Callable[[Connection, dict, str], bool], *,
           hub: Hub | None = None) -> APIRouter:
    """Build the presence routes. authorize(db, user, room) says who may join a room."""
    r = APIRouter(tags=["presence"])
    get_db = get_db_dependency(engine)
    get_user = make_get_current_user(get_db)
    hub = hub or _hub_for(engine)
    client_js = CLIENT_JS.replace("__HEARTBEAT__", str(HEARTBEAT))

    def _room(room: str) -> str:
        if not ROOM_RE.match(room):
            raise HTTPException(status_code=404, detail="Not found")
        return room

    def _allowed(db: Connection, user: dict, room: str) -> None:
        if not authorize(db, user, room):
            raise HTTPException(status_code=404, detail="Not found")

    def _err(msg: str, status: int = 400) -> JSONResponse:
        return JSONResponse({"error": msg}, status_code=status)

    @r.get("/presence.js")
    def presence_js():
        return Response(client_js, media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})

    @r.post("/presence/{room}")
    def heartbeat(room: str, body: dict | None = Depends(json_body),
                  user: dict = Depends(get_user), db: Connection = Depends(get_db)):
        _room(room)
        _allowed(db, user, room)
        body = body or {}
        client_id = body.get("client_id")
        state = body.get("state") or {}
        if not isinstance(client_id, str) or not CLIENT_RE.match(client_id):
            return _err("client_id must be 8-64 letters, digits, - or _")
        if not isinstance(state, dict):
            return _err("state must be a JSON object")
        if len(_encode(state)) > MAX_STATE:
            return _err(f"state may be at most {MAX_STATE} bytes of JSON")
        try:
            join(db, room, client_id, user["id"], state)
        except Taken:
            return _err("That client_id belongs to someone else; make a new one", 409)
        return {"here": here(db, room), "ttl": TTL, "heartbeat": HEARTBEAT}

    @r.delete("/presence/{room}/{client_id}")
    def leave_room(room: str, client_id: str,
                   user: dict = Depends(get_user), db: Connection = Depends(get_db)):
        _room(room)
        leave(db, room, client_id, user["id"])
        return {"ok": 1}

    @r.get("/presence/{room}/events")
    async def events(room: str, request: Request):
        _room(room)
        authorization = request.headers.get("authorization")

        def check() -> str | int:
            # A connection per check, not one held for the stream's lifetime.
            with engine.connect() as conn:
                try:
                    user = get_user(request, authorization, conn)
                    allowed = authorize(conn, user, room)
                except HTTPException as e:
                    return e.status_code
                if not allowed:
                    return 404
                payload = json.dumps({"room": room, "here": here(conn, room)},
                                     separators=(",", ":"), default=str)
                conn.commit()   # get_user records an API token's last use
                return payload

        first = await run_in_threadpool(check)
        if isinstance(first, int):
            raise HTTPException(status_code=first,
                                detail="Unauthorized" if first == 401 else "Not found")

        async def refresh() -> str | None:
            result = await run_in_threadpool(check)
            return None if isinstance(result, int) else result

        return StreamingResponse(
            stream(room, refresh, hub),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return r
