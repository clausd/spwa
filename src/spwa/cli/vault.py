"""spwa vault — the local dev-box store of stack configs at ~/.spwa/stacks/.

Plaintext by design: the local box is trusted. Exports use age-encrypted files.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import tomllib

import click


VAULT_ROOT = Path.home() / ".spwa"
STACKS_DIR = VAULT_ROOT / "stacks"
ARCHIVE_DIR = STACKS_DIR / "archived"


def ensure_vault() -> None:
    STACKS_DIR.mkdir(parents=True, exist_ok=True)
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)


def stack_path(name: str, *, archived: bool = False) -> Path:
    base = ARCHIVE_DIR if archived else STACKS_DIR
    return base / f"{name}.toml"


def list_stacks(*, include_archived: bool = False) -> list[str]:
    if not STACKS_DIR.exists():
        return []
    live = sorted(p.stem for p in STACKS_DIR.glob("*.toml"))
    if not include_archived:
        return live
    archived = sorted(f"{p.stem} (archived)" for p in ARCHIVE_DIR.glob("*.toml"))
    return live + archived


def load_stack(name: str) -> dict[str, Any]:
    for archived in (False, True):
        p = stack_path(name, archived=archived)
        if p.exists():
            with p.open("rb") as f:
                return tomllib.load(f)
    raise click.ClickException(
        f"stack '{name}' not found. Available: {', '.join(list_stacks()) or '(none)'}"
    )


def stack_exists(name: str) -> bool:
    return stack_path(name).exists() or stack_path(name, archived=True).exists()


def save_stack(name: str, data: dict[str, Any]) -> Path:
    """Write a stack file as TOML, 0600 perms. Overwrites."""
    ensure_vault()
    p = stack_path(name)
    lines = [
        f"# spwa stack: {name}",
        f"# updated: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "",
    ]
    lines.append(_dump_toml(data))
    p.write_text("\n".join(lines))
    p.chmod(0o600)
    return p


def archive_stack(name: str) -> Path:
    ensure_vault()
    src = stack_path(name)
    if not src.exists():
        raise click.ClickException(f"stack '{name}' is not live (already archived?).")
    dst = stack_path(name, archived=True)
    if dst.exists():
        raise click.ClickException(f"archived stack '{name}' already exists at {dst}")
    src.rename(dst)
    return dst


# ── minimal TOML writer (stdlib has no writer) ──────────────────────────────

def _quote(v: str) -> str:
    return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _fmt_scalar(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, str):
        return _quote(v)
    if isinstance(v, list):
        return "[" + ", ".join(_fmt_scalar(x) for x in v) + "]"
    return _quote(str(v))


def _dump_toml(data: dict[str, Any], *, prefix: str = "") -> str:
    """Very small TOML writer: nested dicts become [section.subsection] headers."""
    root_scalars: list[str] = []
    tables: list[tuple[str, dict]] = []

    for k, v in data.items():
        if isinstance(v, dict):
            tables.append((k, v))
        else:
            root_scalars.append(f"{k} = {_fmt_scalar(v)}")

    out: list[str] = []
    if prefix and root_scalars:
        out.append(f"[{prefix}]")
    out.extend(root_scalars)
    if root_scalars:
        out.append("")

    for name, subtable in tables:
        header = f"{prefix}.{name}" if prefix else name
        out.append(_dump_toml(subtable, prefix=header))

    return "\n".join(out)
