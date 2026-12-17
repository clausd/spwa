"""spwa.db — SQLAlchemy engine, dialect helpers, and raw SQL utilities.

Runtime API for apps:
    from spwa import db
    engine, dialect = db.make_engine()   # reads DATABASE_URL from env
    get_db = db.get_db_dependency(engine)

Every engine has a statement timeout (default 10 s, SPWA_DB_STATEMENT_TIMEOUT_MS,
0 = off): a runaway query otherwise holds a pool connection and a worker thread
until it finishes. Cron tasks run with it off — spwa.cron sets the variable to 0.

SPWA_HISTORY_CHANNEL, when set, is the session-wide default channel for edit
history (spwa.history); spwa.cron sets it to "cron". A request's own set_actor
overrides it for that transaction.
"""
from __future__ import annotations

import os
from typing import Any, Generator
from urllib.parse import urlparse

from sqlalchemy import create_engine, event, text, Engine, Connection

DEFAULT_STATEMENT_TIMEOUT_MS = 10_000


class SQLDialect:
    """Portable SQL fragment helpers — one instance per engine type."""

    def __init__(self, db_type: str):
        if db_type not in ("postgres", "mysql"):
            raise ValueError(f"DB type '{db_type}' not supported (use: postgres, mysql)")
        self.db_type = db_type

    def now(self) -> str:
        return "NOW()"

    def from_unixtime(self, param: str) -> str:
        if self.db_type == "postgres":
            return f"to_timestamp({param})"
        return f"FROM_UNIXTIME({param})"


def _dialect_from_url(url: str) -> str:
    scheme = urlparse(url).scheme
    if scheme.startswith("postgres"):
        return "postgres"
    if scheme.startswith("mysql"):
        return "mysql"
    raise ValueError(f"unrecognized DATABASE_URL scheme: {scheme!r}")


def configured_statement_timeout_ms() -> int:
    """The configured timeout: SPWA_DB_STATEMENT_TIMEOUT_MS, else the default."""
    raw = os.environ.get("SPWA_DB_STATEMENT_TIMEOUT_MS", "").strip()
    if not raw:
        return DEFAULT_STATEMENT_TIMEOUT_MS
    try:
        return max(0, int(raw))
    except ValueError:
        raise RuntimeError(f"SPWA_DB_STATEMENT_TIMEOUT_MS must be whole milliseconds, got {raw!r}")


def make_engine(url: str | None = None, *,
                statement_timeout_ms: int | None = None) -> tuple[Engine, SQLDialect]:
    """Create a SQLAlchemy engine + dialect. Reads DATABASE_URL from env if url unset.

    statement_timeout_ms caps how long one statement may run; None reads
    SPWA_DB_STATEMENT_TIMEOUT_MS (default 10 s), 0 turns it off. On MySQL it
    is max_execution_time, which only applies to SELECTs."""
    url = url or os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "DATABASE_URL is not set. spwa deploys set this via systemd; "
            "for local dev, export it manually."
        )
    # SQLAlchemy 2 uses 'postgresql://' but many tools produce 'postgres://'.
    # Name the driver too: spwa installs psycopg2, and SQLAlchemy 2.1 made a
    # bare postgresql:// mean psycopg 3, which a fresh install doesn't have.
    for bare in ("postgres://", "postgresql://"):
        if url.startswith(bare):
            url = "postgresql+psycopg2://" + url[len(bare):]
    dialect = SQLDialect(_dialect_from_url(url))
    engine = create_engine(url)
    statements = []
    timeout = _resolve_timeout(statement_timeout_ms)
    if timeout:
        statements.append(_statement_timeout_sql(dialect, timeout))
    channel = os.environ.get("SPWA_HISTORY_CHANNEL", "").strip()
    if channel and dialect.db_type == "postgres":
        if not channel.isalnum():
            raise RuntimeError(f"SPWA_HISTORY_CHANNEL must be a plain word, got {channel!r}")
        statements.append(f"SET spwa.channel = '{channel}'")
    if statements:
        _on_each_connection(engine, statements)
    return engine, dialect


def _resolve_timeout(explicit: int | None) -> int:
    return configured_statement_timeout_ms() if explicit is None else max(0, int(explicit))


def _statement_timeout_sql(dialect: SQLDialect, ms: int) -> str:
    if dialect.db_type == "postgres":
        return f"SET statement_timeout = {ms}"
    return f"SET SESSION max_execution_time = {ms}"


def _on_each_connection(engine: Engine, statements: list[str]) -> None:
    """Run these on each new DBAPI connection. Committed, so the pool's
    rollback-on-return does not undo them."""
    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        for sql in statements:
            cur.execute(sql)
        cur.close()
        dbapi_conn.commit()


def get_db_dependency(engine: Engine):
    def get_db() -> Generator[Connection, None, None]:
        with engine.connect() as conn:
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
    return get_db


# ── Raw SQL helpers ──────────────────────────────────────────────────────────

def get_row(conn: Connection, table: str, where: dict[str, Any]) -> dict | None:
    cols = list(where.keys())
    clause = " AND ".join(f'"{c}" = :{c}' for c in cols)
    sql = f'SELECT * FROM "{table}"'
    if clause:
        sql += f" WHERE {clause}"
    sql += " LIMIT 1"
    row = conn.execute(text(sql), where).mappings().first()
    return dict(row) if row else None


def get_rows(conn: Connection, table: str, where: dict[str, Any],
             limit: int = 20, offset: int = 0) -> list[dict]:
    cols = list(where.keys())
    clause = " AND ".join(f'"{c}" = :{c}' for c in cols)
    params: dict[str, Any] = dict(where)
    params["_limit"] = limit
    params["_offset"] = offset
    sql = f'SELECT * FROM "{table}"'
    if clause:
        sql += f" WHERE {clause}"
    sql += " LIMIT :_limit OFFSET :_offset"
    rows = conn.execute(text(sql), params).mappings().all()
    return [dict(r) for r in rows]


def insert_row(conn: Connection, table: str, data: dict[str, Any]) -> int:
    cols = list(data.keys())
    col_sql = ", ".join(f'"{c}"' for c in cols)
    val_sql = ", ".join(f":{c}" for c in cols)
    sql = f'INSERT INTO "{table}" ({col_sql}) VALUES ({val_sql})'
    if conn.engine.dialect.name == "postgresql":
        return conn.execute(text(sql + " RETURNING id"), data).scalar()
    return conn.execute(text(sql), data).lastrowid


def update_row(conn: Connection, table: str, row_id: int, data: dict[str, Any]) -> int:
    update_data = {k: v for k, v in data.items() if k != "id"}
    if not update_data:
        return 0
    set_sql = ", ".join(f'"{c}" = :{c}' for c in update_data)
    params: dict[str, Any] = dict(update_data)
    params["_id"] = row_id
    result = conn.execute(text(f'UPDATE "{table}" SET {set_sql} WHERE id = :_id'), params)
    return result.rowcount


def delete_row(conn: Connection, table: str, where: dict[str, Any]) -> int:
    cols = list(where.keys())
    clause = " AND ".join(f'"{c}" = :{c}' for c in cols)
    result = conn.execute(text(f'DELETE FROM "{table}" WHERE {clause}'), where)
    return result.rowcount
