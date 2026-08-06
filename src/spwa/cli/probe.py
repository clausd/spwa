"""spwa probe — inspect a remote host for existing throwback/spwa deploys.

Used by `spwa deploy --adopt` and `spwa import` to reconstruct config from a
running server. Read-only; changes nothing on the target.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import click

from spwa.cli.remote import Host, ssh_run


@dataclass
class RemoteApp:
    unit: str                        # systemd unit stem, e.g. "myapp"
    working_dir: str = ""
    system_user: str = ""            # `User=` from the unit — the OS uid that runs it
    environ: dict[str, str] = field(default_factory=dict)
    nginx_domain: str = ""
    kind: str = ""                   # "throwback" | "spwa" | "unknown"


def probe(host: Host) -> list[RemoteApp]:
    """Return the list of apps found running on the host (throwback- or spwa-shaped)."""
    r = ssh_run(host, "ls /etc/systemd/system/*.service 2>/dev/null | head -50", check=False)
    if r.returncode != 0:
        return []
    apps: list[RemoteApp] = []
    for line in r.stdout.strip().splitlines():
        unit_stem = line.strip().rsplit("/", 1)[-1].removesuffix(".service")
        unit_body = ssh_run(host, f"cat /etc/systemd/system/{unit_stem}.service", check=False)
        if unit_body.returncode != 0:
            continue
        text = unit_body.stdout
        if "uvicorn" not in text.lower():
            continue
        kind = "throwback" if "throwback" in text.lower() else "spwa"
        env: dict[str, str] = {}
        working_dir = ""
        system_user = ""
        for raw in text.splitlines():
            raw = raw.strip()
            if raw.startswith("Environment="):
                v = raw[len("Environment="):].strip('"')
                if "=" in v:
                    k, val = v.split("=", 1)
                    env[k] = val
            elif raw.startswith("WorkingDirectory="):
                working_dir = raw[len("WorkingDirectory="):]
            elif raw.startswith("User="):
                system_user = raw[len("User="):].strip()

        # Nginx domain lookup (best-effort)
        nginx = ssh_run(host, f"cat /etc/nginx/sites-available/{unit_stem} 2>/dev/null", check=False)
        domain = ""
        if nginx.returncode == 0:
            for raw in nginx.stdout.splitlines():
                m = re.search(r"server_name\s+([^\s;]+)", raw)
                if m and m.group(1) != "_":
                    domain = m.group(1)
                    break

        apps.append(RemoteApp(unit=unit_stem, working_dir=working_dir,
                              system_user=system_user, environ=env,
                              nginx_domain=domain, kind=kind))
    return apps


def print_apps(apps: list[RemoteApp]) -> None:
    for a in apps:
        click.echo(f"  {a.unit}  ({a.kind})")
        click.echo(f"     working_dir: {a.working_dir or '(unknown)'}")
        click.echo(f"     system_user: {a.system_user or '(unknown)'}")
        click.echo(f"     nginx domain: {a.nginx_domain or '(unknown)'}")
        db_url = a.environ.get("DATABASE_URL", "")
        if db_url:
            masked = db_url[:20] + "…" + db_url[-10:] if len(db_url) > 40 else db_url
            click.echo(f"     DATABASE_URL: {masked}")
