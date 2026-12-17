"""spwa.live — push changes to open Server-Sent Event streams, across workers.

The shared plumbing under spwa.presence and spwa.docs. A change does
NOTIFY <channel>, '<room>' in its transaction; each worker process keeps one
LISTEN connection per channel (Hub) and wakes the streams open on that room.
follow() is the loop each stream runs: wait for a wake-up or a timer, then
ask the caller what to send.

Postgres only. Elsewhere there is no Hub and streams run on their timer alone.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import AsyncIterator, Awaitable, Callable

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

log = logging.getLogger("spwa.live")

COALESCE = 0.2       # seconds a stream waits after a wake-up, so a burst costs one query
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


def notify(conn: Connection, channel: str, room: str) -> None:
    """Wake every stream on room, in every worker, once this transaction commits."""
    if conn.dialect.name == "postgresql":
        conn.execute(text("SELECT pg_notify(:ch, :room)"), {"ch": channel, "room": room})


def sse(event: str, data: str) -> str:
    return f"event: {event}\ndata: {data}\n\n"


class Hub:
    """One LISTEN connection per process, waking the streams open on a room.

    If it can't connect, or loses its connection, streams carry on with their
    timed refreshes and the next subscribe tries again."""

    RETRY_AFTER = 10

    def __init__(self, dsn: str, channel: str):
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
                log.warning("%s: no LISTEN connection (%s); streams fall back to polling", self.channel, e)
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
            log.warning("%s: LISTEN connection lost (%s)", self.channel, e)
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


def hub_for(engine: Engine, channel: str) -> Hub | None:
    """A Hub on engine's database, or None if it isn't Postgres."""
    if engine.dialect.name != "postgresql":
        return None
    return Hub(engine.url.set(drivername="postgresql").render_as_string(hide_password=False), channel)


async def follow(room: str, step: Callable[[], Awaitable[list[str] | None]],
                 hub: Hub | None, *, interval: float) -> AsyncIterator[str]:
    """Run one stream: call step() now, on every wake-up for room and every
    interval seconds; yield the SSE chunks it returns. None from step ends the
    stream after a `gone` event. A quiet interval yields a keepalive comment."""
    ev = await hub.subscribe(room) if hub else asyncio.Event()
    try:
        while True:
            ev.clear()
            chunks = await step()
            if chunks is None:
                yield sse("gone", "{}")
                return
            for chunk in chunks:
                yield chunk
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
