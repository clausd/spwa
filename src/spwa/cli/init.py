"""spwa init — scaffold a lean Vue+spwa skeleton into an empty directory.

Uses the spwa-skeleton template repo (git-cloned, then adapted).
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import click

from spwa.cli import project as project_mod
from spwa.cli import vault
from spwa.cli.project import Project, Capabilities


DEFAULT_TEMPLATE = "https://github.com/spwa-platform/spwa-skeleton.git"


def cmd_init(template: str | None, name_override: str | None,
             stack: str | None, dev_stack: str | None) -> None:
    cwd = Path.cwd()
    if (cwd / "spwa.toml").exists():
        raise click.ClickException("spwa.toml already exists here — this is already a spwa project.")

    non_empty = any(cwd.iterdir())
    if non_empty and not click.confirm(f"{cwd} is not empty — scaffold anyway?"):
        raise click.ClickException("aborted.")

    template = template or DEFAULT_TEMPLATE
    click.echo(f"cloning skeleton from {template}…")
    _clone_into_cwd(template, cwd)

    name = name_override or cwd.name
    if not stack:
        stacks = vault.list_stacks()
        if not stacks:
            click.echo("no stacks configured yet — set one with `spwa configure <name> <capability>`.", err=True)
        else:
            stack = click.prompt("target stack", type=click.Choice(stacks))
    if not dev_stack:
        stacks = vault.list_stacks()
        if stacks and click.confirm("configure a separate dev stack for local testing?", default=False):
            dev_stack = click.prompt("dev stack", type=click.Choice(stacks))

    project = Project(
        root=cwd,
        name=name,
        package=name.replace("-", "_").lower(),
        stack=stack or "",
        dev_stack=dev_stack or "",
        capabilities=Capabilities(identity=True, db=True, mail=True, cron=False),
    )
    project_mod.save_project(project)

    click.echo("")
    click.echo(f"initialized spwa project '{name}' in {cwd}")
    click.echo(f"  package: {project.package}")
    click.echo(f"  stack:   {project.stack or '(unset)'}")
    click.echo("")
    click.echo("next steps:")
    click.echo("  1. edit src/{}/main.py to add your routes".format(project.package))
    click.echo("  2. run `spwa deploy` to push to your stack")


def _clone_into_cwd(source: str, cwd: Path) -> None:
    """git clone `source` into a temp dir then move contents into cwd (preserves any existing)."""
    tmp = cwd / ".spwa-skeleton-tmp"
    if tmp.exists():
        shutil.rmtree(tmp)
    result = subprocess.run(
        ["git", "clone", "--depth=1", source, str(tmp)],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise click.ClickException(
            f"git clone failed:\n{result.stderr.strip()}\n"
            f"pass --template <path-or-url> to use a different template."
        )
    # remove the cloned .git
    shutil.rmtree(tmp / ".git", ignore_errors=True)
    # move contents up one level
    for entry in tmp.iterdir():
        dest = cwd / entry.name
        if dest.exists():
            click.echo(f"skipping (exists): {entry.name}")
            continue
        shutil.move(str(entry), str(dest))
    tmp.rmdir()
