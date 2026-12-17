"""spwa vault — the local dev-box store of stack configs at ~/.spwa/stacks/.

Plaintext by design: the local box is trusted. Exports use age-encrypted files.

Two kinds of file, so many apps can share one box without sharing secrets:

    stacks/<stack>.toml          the host: kind, [server], [capabilities.*]
    stacks/<stack>/<app>.toml    one app's slot on it: deploy_dir, domain, [tls],
                                 [env], and [capabilities.<cap>] keys of its own
                                 (its own mail login, say)

app_view() merges them for a deploy and refuses when both files set the same
key: each setting has one home, so neither file silently beats the other. An
app's keys under [capabilities.<cap>] complete the host's, they never override
them; to give apps different values, take the key out of the host file.

Older stacks keep app entries inline as [apps.<app>] in the host file. Those
still count, as a third source under the same no-overlap rule, and update_app
moves an entry into its own file the first time it writes to it.
"""
from __future__ import annotations

import copy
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
    apps = apps_dir(name)
    if apps.is_dir():
        apps.rename(apps_dir(name, archived=True))
    return dst


# ── app files ────────────────────────────────────────────────────────────────

def apps_dir(stack: str, *, archived: bool = False) -> Path:
    return (ARCHIVE_DIR if archived else STACKS_DIR) / stack


def app_path(stack: str, app: str, *, archived: bool = False) -> Path:
    return apps_dir(stack, archived=archived) / f"{app}.toml"


def list_apps(stack: str) -> list[str]:
    """Apps with a file or an inline [apps.<app>] entry on this stack."""
    names = set(load_stack(stack).get("apps", {}))
    for archived in (False, True):
        d = apps_dir(stack, archived=archived)
        if d.is_dir():
            names.update(p.stem for p in d.glob("*.toml"))
    return sorted(names)


def load_app_file(stack: str, app: str) -> dict[str, Any]:
    """The app's own file, or {} if it has none."""
    for archived in (False, True):
        p = app_path(stack, app, archived=archived)
        if p.exists():
            with p.open("rb") as f:
                return tomllib.load(f)
    return {}


def save_app_file(stack: str, app: str, data: dict[str, Any]) -> Path:
    """Write the app's file, 0600 like a stack. Overwrites."""
    ensure_vault()
    p = app_path(stack, app)
    p.parent.mkdir(mode=0o700, exist_ok=True)
    p.write_text("\n".join([
        f"# spwa app: {app} on stack {stack}",
        f"# updated: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "",
        _dump_toml(data),
    ]))
    p.chmod(0o600)
    return p


def _merge_apart(sources: list[tuple[str, dict]], where: str = "") -> dict[str, Any]:
    """Merge dicts that must not disagree: tables merge, but a key set in more
    than one source is an error naming both files."""
    out: dict[str, Any] = {}
    seen: dict[str, str] = {}
    for label, data in sources:
        for key, value in data.items():
            path = f"{where}.{key}" if where else key
            if key not in out:
                out[key], seen[key] = copy.deepcopy(value), label
            elif isinstance(out[key], dict) and isinstance(value, dict):
                out[key] = _merge_apart([(seen[key], out[key]), (label, value)], path)
                seen[key] = f"{seen[key]} and {label}"
            else:
                raise click.ClickException(
                    f"{path} is set in both {seen[key]} and {label}. "
                    f"Each setting lives in one file: remove it from one of them."
                )
    return out


def load_app(stack: str, app: str) -> dict[str, Any]:
    """The app's settings on this stack: its file plus any inline [apps.<app>]."""
    inline = load_stack(stack).get("apps", {}).get(app, {})
    return _merge_apart([(f"[apps.{app}] in {stack_path(stack).name}", inline),
                         (str(app_path(stack, app)), load_app_file(stack, app))])


def app_view(stack: str, app: str) -> dict[str, Any]:
    """The stack as one app's deploy sees it: the host file with this app's
    [capabilities] merged in and apps[app] holding its settings. Read-only:
    never save it back, write through update_app."""
    view = load_stack(stack)
    entry = load_app(stack, app)
    caps = entry.pop("capabilities", None)
    if caps:
        view["capabilities"] = _merge_apart(
            [(stack_path(stack).name, view.get("capabilities", {})),
             (f"the {app} app file", caps)], "capabilities")
    view.setdefault("apps", {})[app] = entry
    return view


def update_app(stack: str, app: str, values: dict[str, Any]) -> Path:
    """Set top-level keys in the app's file, keeping everything else it holds.
    An inline [apps.<app>] entry in the host file moves into the app file."""
    host = load_stack(stack)
    inline = host.get("apps", {}).pop(app, None)
    data = load_app_file(stack, app)
    if inline:
        data = _merge_apart([(f"[apps.{app}] in {stack_path(stack).name}", inline),
                             (str(app_path(stack, app)), data)])
    data.update(values)
    path = save_app_file(stack, app, data)
    if inline is not None:
        if not host["apps"]:
            host.pop("apps")
        save_stack(stack, host)
        click.echo(f"moved [apps.{app}] from {stack_path(stack)} to {path}")
    return path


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
