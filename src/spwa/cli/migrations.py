"""spwa migrations — apply ordered SQL files to a database.

Convention: migrations live in `<app>/migrations/*.sql`, sorted lexicographically.
State tracked in `_migrations` table (created by the framework schema).
"""
from __future__ import annotations

from pathlib import Path

import click


def list_migration_files(migrations_dir: Path) -> list[Path]:
    if not migrations_dir.is_dir():
        return []
    return sorted(migrations_dir.glob("*.sql"))


def pending_names(all_files: list[Path], applied: set[str]) -> list[Path]:
    return [p for p in all_files if p.name not in applied]


def render_apply_script(dialect: str, framework_sql_path: Path,
                        migrations: list[Path], remote_migrations_dir: str) -> str:
    """Build a bash script that applies framework + pending migrations via psql/mysql on the target.

    The script:
      - Applies the framework schema (idempotent — uses CREATE TABLE IF NOT EXISTS).
      - Reads applied names from `_migrations`.
      - Applies any migrations/*.sql whose filename isn't in that table.
    """
    if dialect == "postgres":
        client = "psql -v ON_ERROR_STOP=1"
    elif dialect == "mysql":
        client = "mysql"
    else:
        raise click.ClickException(f"unsupported dialect '{dialect}'")

    lines = ["#!/bin/bash", "set -euo pipefail", "",
             '# Framework schema (idempotent)',
             f"{client} \"$DATABASE_URL\" < {framework_sql_path.as_posix()}", ""]

    # This runner is invoked remotely; the actual "which migrations already ran"
    # decision is made server-side by comparing against _migrations.
    lines += [
        'APPLIED=$(' + client + ' "$DATABASE_URL" -Atc "SELECT name FROM _migrations")',
        f'for f in {remote_migrations_dir}/*.sql; do',
        '  [ -e "$f" ] || continue',
        '  base=$(basename "$f")',
        '  if echo "$APPLIED" | grep -qxF "$base"; then continue; fi',
        '  echo "applying $base"',
        f'  {client} "$DATABASE_URL" < "$f"',
        f'  {client} "$DATABASE_URL" -c "INSERT INTO _migrations (name) VALUES (\'$base\')"',
        'done',
    ]
    return "\n".join(lines) + "\n"
