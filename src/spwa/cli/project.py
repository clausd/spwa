"""spwa project — the per-app config in `spwa.toml` at the repo root."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomllib

import click

from spwa.cli.vault import _dump_toml


PROJECT_FILE = "spwa.toml"


@dataclass
class Capabilities:
    identity: bool = False
    db: bool = False
    mail: bool = False
    cron: bool = False


@dataclass
class Project:
    root: Path
    name: str
    display_name: str = ""       # human-facing (email subjects, page titles); falls back to name
    domain: str = ""
    stack: str = ""
    dev_stack: str = ""
    package: str = ""
    capabilities: Capabilities = field(default_factory=Capabilities)
    persistent_dirs: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)   # non-secret defaults; vault overrides
    raw: dict[str, Any] = field(default_factory=dict)


def find_project(start: Path | None = None) -> Project | None:
    """Walk up from `start` (cwd if None) looking for spwa.toml. Return None if not found."""
    cwd = (start or Path.cwd()).resolve()
    for d in (cwd, *cwd.parents):
        p = d / PROJECT_FILE
        if p.is_file():
            return _load(p)
    return None


def require_project(start: Path | None = None) -> Project:
    proj = find_project(start)
    if proj is None:
        raise click.ClickException(
            f"no {PROJECT_FILE} in current directory or parents "
            f"— run `spwa init` here or cd into an existing project."
        )
    return proj


def _load(path: Path) -> Project:
    with path.open("rb") as f:
        data = tomllib.load(f)
    app = data.get("app", {})
    caps = data.get("capabilities", {})
    stacks = data.get("stacks", {})
    name = app.get("name") or path.parent.name
    raw_persistent = app.get("persistent_dirs", []) or []
    persistent = [_clean_persistent(p) for p in raw_persistent if p]
    return Project(
        root=path.parent,
        name=name,
        display_name=app.get("display_name") or name,
        domain=app.get("domain", ""),
        stack=stacks.get("default", ""),
        dev_stack=stacks.get("dev", ""),
        package=app.get("package") or _default_package(name),
        capabilities=Capabilities(
            identity=bool(caps.get("identity", False)),
            db=bool(caps.get("db", False)),
            mail=bool(caps.get("mail", False)),
            cron=bool(caps.get("cron", False)),
        ),
        persistent_dirs=persistent,
        env=_clean_env(app.get("env", {}) or {}),
        raw=data,
    )


# Reserved for the framework — an app must not shadow these, or it would be
# silently overriding its own DATABASE_URL or SMTP credentials.
RESERVED_ENV = ("DATABASE_URL",)
RESERVED_ENV_PREFIX = "SPWA_"


def _clean_env(env: dict[str, Any]) -> dict[str, str]:
    """Validate [app.env]: shell-safe UPPER_SNAKE names, scalar values, no
    framework-owned keys. Values here are committed, so secrets belong in the
    stack vault under [apps.<name>.env] instead."""
    cleaned: dict[str, str] = {}
    for key, value in env.items():
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise click.ClickException(
                f"[app.env] key {key!r} must be UPPER_SNAKE_CASE (letters, digits, underscore)"
            )
        if key in RESERVED_ENV or key.startswith(RESERVED_ENV_PREFIX):
            raise click.ClickException(
                f"[app.env] key {key!r} is reserved by spwa — the framework sets it for you"
            )
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise click.ClickException(
                f"[app.env] value for {key!r} must be a string or number"
            )
        cleaned[key] = str(value)
    return cleaned


def _clean_persistent(p: str) -> str:
    """Normalize a persistent dir entry.

    Must be relative (no leading /), no .. traversal, no absolute paths.
    Trailing slash is added — matches rsync's directory-exclude form and
    signals `mkdir -p` shape at create time.
    """
    p = str(p).strip().rstrip("/")
    if not p:
        raise click.ClickException(f"empty entry in [app].persistent_dirs")
    if p.startswith("/") or ".." in Path(p).parts:
        raise click.ClickException(
            f"[app].persistent_dirs entry {p!r} must be a relative path with no '..'"
        )
    return p + "/"


def _default_package(name: str) -> str:
    return name.replace("-", "_").replace(" ", "_").lower()


def save_project(project: Project) -> Path:
    data: dict[str, Any] = {
        "app": {
            "name": project.name,
            "package": project.package,
        },
        "stacks": {},
        "capabilities": {
            "identity": project.capabilities.identity,
            "db": project.capabilities.db,
            "mail": project.capabilities.mail,
            "cron": project.capabilities.cron,
        },
    }
    if project.display_name and project.display_name != project.name:
        data["app"]["display_name"] = project.display_name
    if project.domain:
        data["app"]["domain"] = project.domain
    if project.stack:
        data["stacks"]["default"] = project.stack
    if project.dev_stack:
        data["stacks"]["dev"] = project.dev_stack
    if project.persistent_dirs:
        # Strip trailing / for the pretty round-trip; _clean_persistent adds it back on load.
        data["app"]["persistent_dirs"] = [p.rstrip("/") for p in project.persistent_dirs]
    if project.env:
        data["app"]["env"] = dict(project.env)

    path = project.root / PROJECT_FILE
    path.write_text(
        "# spwa project config — safe to commit (contains no secrets)\n\n"
        + _dump_toml(data)
    )
    return path
