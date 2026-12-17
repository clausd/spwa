"""spwa CLI entry point."""
from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

import click

from spwa import __version__
from spwa.cli import adopt as adopt_mod
from spwa.cli import configure as configure_mod
from spwa.cli import crypto
from spwa.cli import deploy as deploy_mod
from spwa.cli import init as init_mod
from spwa.cli import project as project_mod
from spwa.cli import vault
from spwa.cli.vault import _dump_toml


@click.group()
@click.version_option(__version__, prog_name="spwa")
def main() -> None:
    """spwa — simple python app platform: deploy Vue+FastAPI apps to any Linux host."""


# ── stacks / info ────────────────────────────────────────────────────────────

@main.command("stacks")
@click.option("--all", "include_archived", is_flag=True, help="Include archived stacks.")
def cmd_stacks(include_archived: bool) -> None:
    """List named stacks with their kind and configured capabilities."""
    names = vault.list_stacks(include_archived=include_archived)
    if not names:
        click.echo(f"no stacks yet — try `spwa configure <name> mail` to create one.")
        return
    for entry in names:
        raw_name = entry.split(" ")[0]
        try:
            data = vault.load_stack(raw_name)
        except click.ClickException:
            click.echo(f"  {entry}: (unreadable)")
            continue
        kind = data.get("kind", "?")
        caps = [c for c in ("identity", "db", "mail", "cron")
                if data.get("capabilities", {}).get(c, {}).get("enabled")]
        click.echo(f"  {entry:20} kind={kind:12} caps=[{', '.join(caps) or '-'}]")


@main.command("info")
@click.argument("stack", required=False)
def cmd_info(stack: str | None) -> None:
    """Show capabilities of a named stack. Inside a project, defaults to current."""
    if not stack:
        proj = project_mod.find_project()
        if proj is None or not proj.stack:
            raise click.ClickException("no stack given and no current spwa project.")
        stack = proj.stack
    data = vault.load_stack(stack)
    click.echo(_dump_toml(data))
    for app in vault.list_apps(stack):
        if app in data.get("apps", {}):
            continue  # inline, shown above
        click.echo(f"# app {app}: {vault.app_path(stack, app)}")
        click.echo(_dump_toml(vault.load_app_file(stack, app), prefix=f"apps.{app}"))


# ── configure ────────────────────────────────────────────────────────────────

@main.command("configure")
@click.argument("stack")
@click.argument("capability", type=click.Choice(list(configure_mod.CAPABILITIES)))
def cmd_configure(stack: str, capability: str) -> None:
    """Interactive dialog to set up a capability on a stack."""
    configure_mod.run_dialog(stack, capability)


# ── clone / archive ──────────────────────────────────────────────────────────

@main.command("clone")
@click.argument("stack")
@click.argument("new_name")
def cmd_clone(stack: str, new_name: str) -> None:
    """Copy a stack config to a new name."""
    if vault.stack_exists(new_name):
        raise click.ClickException(f"stack '{new_name}' already exists.")
    data = vault.load_stack(stack)
    # drop app claims on the copy — they don't transfer
    data.pop("apps", None)
    vault.save_stack(new_name, data)
    click.echo(f"cloned '{stack}' → '{new_name}'.")


@main.command("archive")
@click.argument("stack")
def cmd_archive(stack: str) -> None:
    """Hide a stack from inventory (moves to ~/.spwa/stacks/archived/)."""
    dest = vault.archive_stack(stack)
    click.echo(f"archived → {dest}")


# ── export / import ──────────────────────────────────────────────────────────

@main.command("export")
@click.argument("stack", required=False)
@click.option("--out", "-o", type=click.Path(), required=True, help="Output .age file.")
def cmd_export(stack: str | None, out: str) -> None:
    """Bundle stacks (all, or one) into an age-encrypted export file.

    You'll be prompted for a passphrase. Empty passphrase produces an unencrypted
    file (age refuses this by default — provide one or set SPWA_ALLOW_PLAINTEXT=1).
    """
    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as tmp:
        bundle: dict[str, Any] = {"format": 1, "stacks": {}, "apps": {}}
        for name in [stack] if stack else vault.list_stacks():
            bundle["stacks"][name] = vault.load_stack(name)
            files = {app: vault.load_app_file(name, app) for app in vault.list_apps(name)}
            files = {app: data for app, data in files.items() if data}
            if files:
                bundle["apps"][name] = files
        tmp.write(_dump_toml(bundle))
        source = Path(tmp.name)
    try:
        crypto.age_encrypt(source, Path(out))
    finally:
        source.unlink(missing_ok=True)


@main.command("import")
@click.argument("source", type=click.Path(exists=True))
def cmd_import(source: str) -> None:
    """Load stacks from an .age bundle (from `spwa export`) OR a throwback stacks dir."""
    src = Path(source)
    if src.is_dir():
        _import_throwback_dir(src)
        return
    # Otherwise assume age-encrypted bundle
    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as tmp:
        dest = Path(tmp.name)
    try:
        crypto.age_decrypt(src, dest)
        import tomllib
        with dest.open("rb") as f:
            bundle = tomllib.load(f)
        if bundle.get("format") != 1:
            raise click.ClickException("unrecognized export format.")
        for name, data in bundle.get("stacks", {}).items():
            if vault.stack_exists(name):
                if not click.confirm(f"stack '{name}' already exists — overwrite?"):
                    continue
            vault.save_stack(name, data)
            for app, app_data in bundle.get("apps", {}).get(name, {}).items():
                vault.save_app_file(name, app, app_data)
            click.echo(f"  imported '{name}'")
    finally:
        dest.unlink(missing_ok=True)


def _import_throwback_dir(src: Path) -> None:
    click.echo(f"importing throwback stacks from {src}…")
    count = 0
    for p in src.glob("*.toml"):
        import tomllib
        with p.open("rb") as f:
            data = tomllib.load(f)
        # Coerce shape: throwback used [server]/[database]/[services] top-level;
        # spwa uses [server]/[capabilities.*]/[apps]. Translate best-effort.
        new = {
            "kind": "colo",
            "server": data.get("server", {}),
        }
        db = data.get("database", {})
        if db.get("url"):
            new.setdefault("capabilities", {})["db"] = {
                "enabled": True,
                "engine": "postgres",  # throwback default
                "mode": "existing",
                "connection_url": db["url"],
            }
        services = data.get("services", {})
        if services:
            new["apps"] = {name: {"deploy_dir": path} for name, path in services.items()}
        # Note: throwback stacks sometimes carried a [pulumi] section with
        # provisioning outputs. We drop it — provisioning is an implementation
        # detail in spwa and the source of truth lives in the infra repo itself.
        name = p.stem
        if vault.stack_exists(name):
            if not click.confirm(f"stack '{name}' already exists — overwrite?"):
                continue
        vault.save_stack(name, new)
        click.echo(f"  imported '{name}' (translated from throwback shape)")
        count += 1
    click.echo(f"done — {count} stack(s) imported.")


# ── init / deploy / update / adopt ───────────────────────────────────────────

@main.command("init")
@click.option("--template", help="Skeleton source (git URL or local path).")
@click.option("--name", help="App name (defaults to directory name).")
@click.option("--stack", help="Target stack.")
@click.option("--dev-stack", help="Dev-test stack.")
def cmd_init(template: str | None, name: str | None,
             stack: str | None, dev_stack: str | None) -> None:
    """Scaffold a lean Vue+spwa skeleton in the current directory."""
    init_mod.cmd_init(template, name, stack, dev_stack)


@main.command("deploy")
@click.option("--stack", "stack_override", help="Override [stacks].default from spwa.toml.")
@click.option("--adopt", is_flag=True,
              help="Probe target for an existing throwback deploy and take ownership.")
@click.option("--force", is_flag=True,
              help="Bypass anti-clobber (requires typed-name confirmation).")
def cmd_deploy(stack_override: str | None, adopt: bool, force: bool) -> None:
    """First-time deploy of the current app to a stack."""
    deploy_mod.cmd_deploy(stack_override, adopt, force)


@main.command("update")
@click.option("--stack", "stack_override", help="Override [stacks].default from spwa.toml.")
def cmd_update(stack_override: str | None) -> None:
    """Push a new version to an already-deployed app."""
    deploy_mod.cmd_update(stack_override)


@main.command("adopt")
@click.option("--throwback-path", type=click.Path(exists=True, file_okay=False),
              help="Explicit path to the throwback repo (for shared assets).")
def cmd_adopt(throwback_path: str | None) -> None:
    """Normalize an existing throwback app repo into a spwa project (in cwd)."""
    adopt_mod.cmd_adopt(Path(throwback_path) if throwback_path else None)


if __name__ == "__main__":
    main()
