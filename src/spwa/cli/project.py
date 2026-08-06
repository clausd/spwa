"""spwa project — the per-app config in `spwa.toml` at the repo root."""
from __future__ import annotations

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
        raw=data,
    )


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

    path = project.root / PROJECT_FILE
    path.write_text(
        "# spwa project config — safe to commit (contains no secrets)\n\n"
        + _dump_toml(data)
    )
    return path
