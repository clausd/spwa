"""spwa adopt — normalize an existing throwback app repo into a spwa project.

Reads `crudapp.conf`, writes `spwa.toml`, copies shared frontend assets from the
throwback path into the repo, marks `.spwa/migrated-from-throwback`.
"""
from __future__ import annotations

import configparser
import shutil
from datetime import datetime, timezone
from pathlib import Path

import click

from spwa.cli import project as project_mod
from spwa.cli.project import Project, Capabilities


def cmd_adopt(throwback_path: Path | None) -> None:
    cwd = Path.cwd().resolve()
    conf = cwd / "crudapp.conf"
    if not conf.is_file():
        raise click.ClickException("no crudapp.conf in current directory — not a throwback repo?")
    if (cwd / "spwa.toml").exists():
        raise click.ClickException("spwa.toml already exists — already adopted.")

    parser = configparser.ConfigParser()
    parser.read(conf)

    def g(section: str, key: str, fallback: str = "") -> str:
        try:
            return parser.get(section, key).strip()
        except (configparser.NoSectionError, configparser.NoOptionError):
            return fallback

    name = g("deploy", "app_name") or cwd.name
    domain = g("deploy", "domain") or ""
    caps = Capabilities(
        identity=bool(g("smtp", "host")),  # heuristic: has SMTP → uses identity
        db=True,                            # throwback always had DB
        mail=bool(g("smtp", "host")),
        cron=False,
    )

    project = Project(
        root=cwd, name=name, package=name.replace("-", "_").lower(),
        domain=domain, capabilities=caps,
    )
    project_mod.save_project(project)

    # Copy shared frontend assets from throwback tree if we can find them
    tb_root = throwback_path
    if tb_root is None:
        # Heuristic: walk up looking for CrudApp.pm
        for d in [cwd, *cwd.parents]:
            if (d / "CrudApp.pm").exists():
                tb_root = d
                break

    if tb_root and (tb_root / "example").is_dir():
        _copy_shared_assets(tb_root, cwd)
    else:
        click.echo("note: shared example/ dir not found — copy index.html and js/crud-client.js manually.", err=True)

    marker = cwd / ".spwa" / "migrated-from-throwback"
    marker.parent.mkdir(exist_ok=True)
    marker.write_text(datetime.now(timezone.utc).isoformat() + "\n")

    click.echo(f"adopted {name}")
    click.echo("  wrote spwa.toml")
    click.echo("  wrote .spwa/migrated-from-throwback")
    click.echo("")
    click.echo("next steps:")
    click.echo("  - review spwa.toml (adjust capabilities as needed)")
    click.echo("  - if you have a live deploy: `spwa deploy --adopt` against the target stack")


def _copy_shared_assets(tb_root: Path, cwd: Path) -> None:
    src_index = tb_root / "example" / "index.html"
    src_js = tb_root / "example" / "js" / "crud-client.js"
    src_tmpl = tb_root / "example" / "email_templates"

    dst_static = cwd / "static"
    dst_static.mkdir(exist_ok=True)

    if src_index.exists():
        shutil.copy2(src_index, dst_static / "index.html")
        click.echo("  copied index.html → static/")
    if src_js.exists():
        (dst_static / "js").mkdir(exist_ok=True)
        shutil.copy2(src_js, dst_static / "js" / "crud-client.js")
        click.echo("  copied crud-client.js → static/js/")
    if src_tmpl.is_dir():
        dst_tmpl = cwd / "email_templates"
        if not dst_tmpl.exists():
            shutil.copytree(src_tmpl, dst_tmpl)
            click.echo("  copied email_templates/")
