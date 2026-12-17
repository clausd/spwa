"""spwa.history — who edited what, and through which door (PostgreSQL).

A table opts in from one of the app's migrations:

    -- migrations/004_track_todos.sql
    SELECT spwa_track('todos');
    SELECT spwa_track('notes', ignore => ARRAY['search_vector']);   -- never stored

From then on a database trigger records every insert, update and delete on it
in `_history`, PaperTrail-style but below the ORM, so raw SQL is caught too.
Each entry carries the actor (an _auth id), the channel and, for agents, the
API token:

    web   a signed-in session          (get_current_user)
    api   a personal API token         (get_current_user)
    mcp   a token through /mcp         (spwa.mcp)
    cron  a scheduled task             (spwa.cron; no actor)

get_current_user and the MCP endpoint call set_actor for you. The settings are
transaction-local: a route that commits part-way and then writes again should
call set_actor(db, user) after its commit, or the later writes go unattributed.
Writes made with no actor set (a migration, a psql session) get NULL for all three.

Reading it back:

    from spwa import history
    history.for_row(db, "todos", todo_id)     # newest first, with username and token name
    history.by_actor(db, user["id"])          # what this user (or their agents) changed

History keeps old values after the row itself is gone. When a user deletes
their content or account, delete its history too (forget_rows / forget_actor).

On MySQL there is no _history: set_actor does nothing and the readers raise.
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Connection

CHANNELS = ("web", "api", "mcp", "cron")

_ENTRY_SQL = """
    SELECT h.id, h.table_name, h.row_id, h.op, h.old, h.new, h.at, h.txid,
           h.channel, h.actor_id, u.username AS actor, h.token_id, t.name AS token_name
    FROM   _history h
    LEFT   JOIN _auth u       ON u.id = h.actor_id
    LEFT   JOIN _api_tokens t ON t.id = h.token_id
"""


def _is_postgres(conn: Connection) -> bool:
    return conn.dialect.name == "postgresql"


def _require_postgres(conn: Connection) -> None:
    if not _is_postgres(conn):
        raise RuntimeError("spwa.history needs PostgreSQL; MySQL apps have no _history")


def actor_fields(user: dict | None, channel: str | None = None) -> tuple[int | None, str | None, int | None]:
    """(actor_id, channel, token_id) for a user row from get_current_user, or
    all None. channel overrides the one derived from the token."""
    tok = (user or {}).get("_token") or {}
    if channel is None:
        channel = {"session": "web", "api_token": "api"}.get(tok.get("kind"))
    if channel is not None and channel not in CHANNELS:
        raise ValueError(f"channel must be one of {', '.join(CHANNELS)}")
    token_id = tok.get("id") if tok.get("kind") == "api_token" else None
    return (user["id"] if user else None), channel, token_id


def set_actor(conn: Connection, user: dict | None, *, channel: str | None = None) -> None:
    """Attribute the rest of this transaction's writes to user.

    user is a row from get_current_user (its "_token" decides the channel and
    token) or None for an unattributed actor such as a cron task. channel
    overrides the one derived from the token."""
    _, channel, token_id = actor_fields(user, channel)
    if not _is_postgres(conn):
        return
    conn.execute(
        text("""
            SELECT set_config('spwa.actor_id', :a, true),
                   set_config('spwa.channel',  :c, true),
                   set_config('spwa.token_id', :t, true)
        """),
        {"a": str(user["id"]) if user else "", "c": channel or "",
         "t": str(token_id) if token_id is not None else ""},
    )


def for_row(conn: Connection, table: str, row_id, *, limit: int = 50) -> list[dict]:
    """A row's history, newest first."""
    _require_postgres(conn)
    rows = conn.execute(
        text(_ENTRY_SQL + """
            WHERE  h.table_name = :tbl AND h.row_id = :rid
            ORDER  BY h.id DESC
            LIMIT  :lim
        """),
        {"tbl": table, "rid": str(row_id), "lim": limit},
    ).mappings().all()
    return [dict(r) for r in rows]


def last_edit(conn: Connection, table: str, row_id) -> dict | None:
    """The newest entry for a row: enough for an "edited by … via …" line."""
    found = for_row(conn, table, row_id, limit=1)
    return found[0] if found else None


def by_actor(conn: Connection, user_id: int, *, table: str | None = None,
             limit: int = 50) -> list[dict]:
    """What one user changed, newest first, optionally in one table only."""
    _require_postgres(conn)
    rows = conn.execute(
        text(_ENTRY_SQL + """
            WHERE  h.actor_id = :uid AND (CAST(:tbl AS TEXT) IS NULL OR h.table_name = :tbl)
            ORDER  BY h.id DESC
            LIMIT  :lim
        """),
        {"uid": user_id, "tbl": table, "lim": limit},
    ).mappings().all()
    return [dict(r) for r in rows]


def forget_rows(conn: Connection, table: str, row_ids) -> int:
    """Delete the history of these rows; returns how many entries went."""
    _require_postgres(conn)
    return conn.execute(
        text("DELETE FROM _history WHERE table_name = :tbl AND row_id = ANY(:rids)"),
        {"tbl": table, "rids": [str(r) for r in row_ids]},
    ).rowcount


def forget_actor(conn: Connection, user_id: int) -> int:
    """Delete every entry this user made, as when their account is deleted.
    Entries others made to rows the user owned are the app's to find (forget_rows)."""
    _require_postgres(conn)
    return conn.execute(
        text("DELETE FROM _history WHERE actor_id = :uid"), {"uid": user_id}
    ).rowcount


def prune(conn: Connection, *, older_than_days: int) -> int:
    """Delete entries older than this; for a cron task if history should not grow forever."""
    _require_postgres(conn)
    return conn.execute(
        text("DELETE FROM _history WHERE at < now() - make_interval(days => :d)"),
        {"d": older_than_days},
    ).rowcount
