"""spwa deploy / update / adopt — remote deploy machinery.

Anti-clobber has two layers:

  1. Claim check — does the stack's `[apps]` table record a deploy of this
     app? If so, the user probably wants `spwa update`, not `spwa deploy`.

  2. Resource probe — does the target host have systemd/nginx/DB/user
     resources matching this app name that we don't claim? If so, we would
     step on another app's state (or the same app's, re-plumbed with fresh
     credentials against its old data). Either way — refuse without --force.

`spwa deploy --adopt` bypasses both — the user is explicitly claiming existing
state.
"""
from __future__ import annotations

import shutil
import tempfile
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from spwa.cli import project as project_mod
from spwa.cli import vault
from spwa import cron as cron_mod
from spwa.cli.remote import Host, rsync_up, scp_up, ssh_run
from spwa.cli.render import SQL_DIR, render
from spwa.cli.probe import probe, print_apps


def ssh_preflight(host: Host) -> None:
    """Fail loudly if SSH itself is broken (bad key, host down, host-key mismatch).

    Probes below use check=False and interpret returncode as
    'resource exists / doesn't exist' — that semantic breaks silently if SSH
    fails for any reason. Call this once before probing.
    """
    r = ssh_run(host, "echo ok", check=False)
    if r.returncode != 0 or r.stdout.strip() != "ok":
        raise click.ClickException(
            f"SSH preflight to {host.target} failed (exit {r.returncode}):\n"
            f"  stderr: {r.stderr.strip()}\n"
            f"  hint: check ssh_key path in the stack, host reachability, "
            f"or clear a stale known_hosts entry if the host was rebuilt."
        )


@dataclass
class Collision:
    kind: str        # "claim" | "deploy_dir" | "systemd" | "nginx" | "user" | "db"
    detail: str      # human explanation
    ours: bool       # true if the stack's [apps] table already claims this app


RSYNC_EXCLUDES = (
    # Dev-only stuff — must not travel to the box
    ".git/", ".venv/", ".pytest_cache/", "__pycache__/", "node_modules/",
    "*.pyc", ".DS_Store", ".spwa/", ".claude/", ".github/",
    "dev.db*", "*.egg-info/",
    # Local secrets. Production config arrives as systemd Environment= lines
    # rendered from the vault, so a .env on the box is never *needed* — but an
    # app that loads one at import time (the usual dotenv pattern) would let it
    # supply any variable systemd happens not to set. That fails silently and
    # looks configured, which is worse than failing loudly.
    ".env", ".env.*",
    # NOTE: apps declare their own runtime-persistent directories in
    # spwa.toml under [app].persistent_dirs — those get added to this
    # exclude list per-call (see _rsync_excludes_for_project below).
)


def _rsync_excludes_for_project(project: project_mod.Project) -> tuple[str, ...]:
    """RSYNC_EXCLUDES + the app's declared persistent dirs.

    Persistent dirs are runtime-writable (uploads, user-generated files, etc.)
    and MUST NOT be touched by `rsync --delete` on `spwa update` — clobbering
    them would destroy live user data.
    """
    return RSYNC_EXCLUDES + tuple(project.persistent_dirs)


def _ensure_persistent_dirs(host: Host, project: project_mod.Project,
                            deploy_dir: str, system_user: str) -> None:
    """Create each declared persistent dir on the target if missing.

    Idempotent: `mkdir -p` never overwrites. `chown` is unconditional so ownership
    stays correct across user renames, but the dir contents are never touched.
    """
    for rel in project.persistent_dirs:
        p = f"{deploy_dir}/{rel.rstrip('/')}"
        # -p is idempotent; chown at parent only (not -R) so file mtimes stay put
        # on existing content. Fresh dirs are empty so recursion doesn't matter.
        ssh_run(host, f"mkdir -p {p} && chown {system_user}:{system_user} {p}")


def _host_from_stack(stack: dict[str, Any]) -> Host:
    server = stack.get("server", {})
    ip = server.get("ip")
    if not ip:
        raise click.ClickException("stack missing [server].ip")
    return Host(
        address=ip,
        ssh_port=int(server.get("ssh_port", 22)),
        ssh_key=server.get("ssh_key", ""),
        user=server.get("deploy_user") or server.get("ssh_user") or "root",
        strict_host_keys=stack.get("kind") != "docker-sim",
    )


def _capability_check(project: project_mod.Project, stack: dict[str, Any]) -> None:
    """Fail early if the project requires a capability the stack doesn't provide."""
    stack_caps = stack.get("capabilities", {})
    for cap in ("identity", "db", "mail", "cron"):
        if getattr(project.capabilities, cap) and not stack_caps.get(cap, {}).get("enabled"):
            raise click.ClickException(
                f"project needs capability '{cap}' but stack does not provide it. "
                f"Run: spwa configure {project.stack} {cap}"
            )


def _resolve_stack_name(project: project_mod.Project, override: str | None) -> str:
    name = override or project.stack
    if not name:
        raise click.ClickException(
            "no stack specified. Pass --stack or set [stacks].default in spwa.toml."
        )
    return name


def probe_collisions(host: Host, stack: dict[str, Any], app_name: str,
                     project: project_mod.Project) -> list[Collision]:
    """SSH-probe the target for resources that match this app's name.

    Returns a Collision for each real-world thing found (deploy dir, systemd
    unit, nginx site, unix user, database, role). Each carries `ours=True` if
    the stack's `[apps]` table records a deploy of this app — meaning the
    finding is expected, not hostile. Settings alone don't claim anything.
    """
    findings: list[Collision] = []
    claimed = _is_deployed(stack, app_name)

    # Deploy directory candidates: /opt/<app> (spwa canonical) and /var/www/<app>
    # (common alternative). Only flag if non-empty.
    for parent in ("/opt", "/var/www"):
        path = f"{parent}/{app_name}"
        r = ssh_run(host, f"test -d {path}", check=False)
        if r.returncode == 0:
            r2 = ssh_run(host, f"ls -A {path} 2>/dev/null | head -1", check=False)
            if r2.returncode == 0 and r2.stdout.strip():
                findings.append(Collision("deploy_dir",
                    f"{path} exists and is non-empty", claimed))

    # systemd unit
    r = ssh_run(host, f"test -f /etc/systemd/system/{app_name}.service", check=False)
    if r.returncode == 0:
        findings.append(Collision("systemd",
            f"/etc/systemd/system/{app_name}.service exists", claimed))

    # nginx site (sites-available is authoritative; sites-enabled is a symlink)
    r = ssh_run(host, f"test -e /etc/nginx/sites-available/{app_name}", check=False)
    if r.returncode == 0:
        findings.append(Collision("nginx",
            f"/etc/nginx/sites-available/{app_name} exists", claimed))

    # cron drop-in (system cron)
    r = ssh_run(host, f"test -f /etc/cron.d/{app_name}", check=False)
    if r.returncode == 0:
        findings.append(Collision("cron",
            f"/etc/cron.d/{app_name} exists", claimed))

    # unix user
    r = ssh_run(host, f"id -u {app_name}", check=False)
    if r.returncode == 0:
        findings.append(Collision("user",
            f"unix user '{app_name}' exists", claimed))

    # database + role — probe for ALL modes, including "managed".
    # For managed (RDS / provider-hosted / Pulumi-created), the admin_url in
    # the stack config points at the managed endpoint. We run the probe
    # through the deploy host (it has network reach to the DB — it must, or
    # the app couldn't connect), which keeps the probe uniform across modes.
    if project.capabilities.db:
        db = stack.get("capabilities", {}).get("db", {})
        findings.extend(_probe_db(host, db, app_name, claimed))

    return findings


def _probe_db(host: Host, db: dict[str, Any], app_name: str,
              claimed: bool) -> list[Collision]:
    engine = db.get("engine", "postgres")
    findings: list[Collision] = []
    if engine == "postgres":
        admin = _admin_url(db)
        r = ssh_run(host,
            f"psql '{admin}' -tAc \"SELECT 1 FROM pg_database WHERE datname='{app_name}'\"",
            check=False)
        if r.returncode == 0 and r.stdout.strip() == "1":
            findings.append(Collision("db",
                f"postgres database '{app_name}' exists on {db.get('host')}", claimed))
        r = ssh_run(host,
            f"psql '{admin}' -tAc \"SELECT 1 FROM pg_roles WHERE rolname='{app_name}'\"",
            check=False)
        if r.returncode == 0 and r.stdout.strip() == "1":
            findings.append(Collision("db",
                f"postgres role '{app_name}' exists on {db.get('host')}", claimed))
    elif engine == "mysql":
        pwd = db.get("admin_password", "")
        pwd_arg = f"-p'{pwd}'" if pwd else ""
        r = ssh_run(host,
            f"mysql -h {db.get('host','localhost')} -P {db.get('port',3306)} "
            f"-u {db.get('admin_user','root')} {pwd_arg} -sN "
            f"-e \"SHOW DATABASES LIKE '{app_name}'\"",
            check=False)
        if r.returncode == 0 and app_name in r.stdout:
            findings.append(Collision("db",
                f"mysql database '{app_name}' exists on {db.get('host')}", claimed))
    return findings


def _anti_clobber(host: Host, stack: dict[str, Any], stack_name: str,
                  app_name: str, project: project_mod.Project,
                  force: bool) -> None:
    """Enforce both anti-clobber layers.

    Layer 1 (claim table): if `[apps].<name>` records a deploy, the caller
    probably wants `spwa update`, not `spwa deploy`. An entry holding only
    settings (tls, env) is not a claim — writing those before the first
    deploy is the natural order.
    Layer 2 (resource probe): SSH-inspect the target for real resources; any
    hostile finding (matching name but not in the claim table) triggers refuse.

    --force skips both, but requires typing the exact app name to confirm.
    """
    claim_conflict = _is_deployed(stack, app_name)

    ssh_preflight(host)   # fail loudly if SSH itself is broken
    click.echo(f"Probing {host.target} for existing resources…", err=True)
    findings = probe_collisions(host, stack, app_name, project)
    hostile = [c for c in findings if not c.ours]

    if not claim_conflict and not hostile:
        return  # clean target — proceed

    # Report what we found
    if claim_conflict:
        click.echo(f"  [claim]   stack '{stack_name}' already lists app '{app_name}'", err=True)
    for c in hostile:
        click.echo(f"  [{c.kind:9}] {c.detail}", err=True)

    if not force:
        options = []
        if claim_conflict and not hostile:
            options.append("`spwa update` if you meant to push a new version")
        if hostile:
            options.append("`spwa deploy --adopt` to take ownership interactively")
        options.append("rename this app in spwa.toml if the collision is with someone else")
        options.append("`--force` to overwrite (typed-name confirmation)")
        raise click.ClickException(
            "target has existing state this deploy would clobber.\n  options:\n    "
            + "\n    ".join(options)
        )

    click.echo("--force is set. This will overwrite the resources above.", err=True)
    typed = click.prompt(f"type the app name ({app_name}) to confirm")
    if typed != app_name:
        raise click.ClickException("confirmation failed — aborted.")


def _is_deployed(stack: dict[str, Any], app_name: str) -> bool:
    """A finished deploy (or adopt) is what writes `deploy_dir`; tls/env
    blocks alone are settings waiting for one."""
    return "deploy_dir" in stack.get("apps", {}).get(app_name, {})


def _record_deploy(stack_name: str, app_name: str, deploy_dir: str, domain: str) -> None:
    """Note a finished deploy in the vault, keeping everything else the app's
    entry holds. Re-reads the file rather than saving the copy loaded at the
    start: a deploy takes minutes, and tls/env blocks written meanwhile must
    survive too."""
    stack = vault.load_stack(stack_name)
    entry = stack.setdefault("apps", {}).setdefault(app_name, {})
    entry["deploy_dir"] = deploy_dir
    entry["domain"] = domain
    vault.save_stack(stack_name, stack)


def _deploy_dir(app_name: str) -> str:
    return f"/opt/{app_name}"


# ── Effective app identity ───────────────────────────────────────────────────
# For adopted apps the vault's `[apps.<name>]` remembers the original unix
# user, deploy dir, and DATABASE_URL. These helpers return the adopted
# value if present, otherwise the spwa default.

def _effective_user(stack: dict[str, Any], app_name: str) -> str:
    return stack.get("apps", {}).get(app_name, {}).get("system_user") or app_name


def _effective_deploy_dir(stack: dict[str, Any], app_name: str) -> str:
    return stack.get("apps", {}).get(app_name, {}).get("deploy_dir") or _deploy_dir(app_name)


def _effective_database_url(stack: dict[str, Any], app_name: str) -> str:
    """Adopted DATABASE_URL if present; otherwise built from stack DB config.
    Empty string means the db capability is not in use."""
    adopted = stack.get("apps", {}).get(app_name, {}).get("database_url")
    if adopted:
        return adopted
    db = stack.get("capabilities", {}).get("db", {})
    if not db.get("enabled"):
        return ""
    return _per_app_db_url(db, app_name, app_name)


def _systemd_escape(value: str) -> str:
    r"""Escape a value for a double-quoted systemd Environment= line.

    Matters now that arbitrary app secrets flow through here: an API key
    containing a quote or backslash would otherwise produce a unit file that
    fails to parse, or worse, silently truncates the secret. Newlines are
    stripped because Environment= is single-line by definition."""
    return (str(value)
            .replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", " ")
            .replace("\r", ""))


def _app_env(project: project_mod.Project, stack: dict[str, Any], app_name: str) -> dict[str, str]:
    """App-declared environment: non-secret defaults from spwa.toml's [app.env],
    overridden by [apps.<name>.env] in the stack vault.

    The split is the point — spwa.toml is committed, so secrets live only in the
    vault, and the vault always wins on a key collision."""
    merged: dict[str, str] = dict(project.env)
    vault_env = stack.get("apps", {}).get(app_name, {}).get("env", {}) or {}
    for key, value in vault_env.items():
        merged[key] = "" if value is None else str(value)
    return merged


# Framework-owned regardless of what an app asks for. These say *which app
# this is* — letting one borrow another's name or database would be a
# confusing failure at best and a data leak at worst.
IDENTITY_ENV = ("SPWA_APP_NAME", "SPWA_APP_DOMAIN", "DATABASE_URL")


def _service_env(project: project_mod.Project, stack: dict[str, Any], app_name: str) -> dict[str, str]:
    env: dict[str, str] = {
        "SPWA_APP_NAME": project.display_name or project.name,
        "SPWA_APP_DOMAIN": project.domain or "",
    }
    if project.capabilities.db:
        env["DATABASE_URL"] = _effective_database_url(stack, app_name)
    identity = stack.get("capabilities", {}).get("identity", {})
    if project.capabilities.identity and identity.get("password_algo"):
        env["SPWA_IDENTITY_PASSWORD_ALGO"] = str(identity["password_algo"])
    db_cap = stack.get("capabilities", {}).get("db", {})
    if project.capabilities.db and db_cap.get("statement_timeout_ms") is not None:
        env["SPWA_DB_STATEMENT_TIMEOUT_MS"] = str(int(db_cap["statement_timeout_ms"]))
    mail = stack.get("capabilities", {}).get("mail", {})
    if project.capabilities.mail and mail.get("mode") == "smtp":
        env["SPWA_SMTP_HOST"] = mail.get("host", "")
        env["SPWA_SMTP_PORT"] = str(mail.get("port", 587))
        env["SPWA_SMTP_USER"] = mail.get("user", "")
        env["SPWA_SMTP_PASS"] = mail.get("password", "")
        env["SPWA_SMTP_FROM"] = mail.get("from_addr", "")
        env["SPWA_SMTP_STARTTLS"] = "1" if mail.get("starttls") else "0"
        env["SPWA_SMTP_SSL"] = "1" if mail.get("ssl") else "0"

    # App-declared vars are applied last, so an app can override how a shared
    # capability is configured for it — most usefully its own sender address
    # and SMTP credentials, since several apps on one stack should not all
    # send mail as each other.
    #
    # What it cannot override is IDENTITY_ENV: which app it is, and which
    # database it owns. Those stay the framework's to decide.
    for key, value in _app_env(project, stack, app_name).items():
        if key in IDENTITY_ENV:
            continue
        env[key] = value
    return env


def _render_configs(project: project_mod.Project, stack: dict[str, Any],
                    app_name: str, domain: str, service_env: dict[str, str],
                    tls_cert: str = "", tls_key: str = "") -> dict[str, str]:
    deploy_dir = _effective_deploy_dir(stack, app_name)
    system_user = _effective_user(stack, app_name)
    socket_path = f"/run/{app_name}/{app_name}.sock"
    env_lines = "\n".join(
        f'Environment="{k}={_systemd_escape(v)}"' for k, v in service_env.items()
    )
    vars_ = {
        "app_name": app_name,
        "system_user": system_user,
        "package": project.package,
        "domain": domain,
        "deploy_dir": deploy_dir,
        "socket_path": socket_path,
        "workers": stack.get("server", {}).get("workers", 2),
        "environment_lines": env_lines,
        "tls_cert": tls_cert,
        "tls_key": tls_key,
    }
    return {
        f"{app_name}.service": render("systemd.service.j2", vars_),
        app_name: render("nginx-site.conf.j2", vars_),
        f"deploy-{app_name}": render("sudoers.j2", vars_),
    }


def _install_crontab(host: Host, project: project_mod.Project,
                     stack: dict[str, Any], app_name: str,
                     service_env: dict[str, str]) -> None:
    """Install /etc/cron.d/<app> if the app declares a crontab and the stack
    provides cron. Idempotent — overwrites any prior version."""
    if not project.capabilities.cron:
        return
    cron_cfg = stack.get("capabilities", {}).get("cron", {})
    if not cron_cfg.get("enabled"):
        return
    crontab_local = project.root / "crontab"
    if not crontab_local.is_file():
        return
    entries = cron_mod.parse_crontab(crontab_local)
    if not entries:
        return
    system_user = _effective_user(stack, app_name)
    deploy_dir = _effective_deploy_dir(stack, app_name)
    content = cron_mod.render_crontab(
        app_pkg=project.package,
        app_venv=f"{deploy_dir}/.venv",
        entries=entries,
        user=system_user,
        env=service_env,
    )
    # /var/log/spwa/<pkg>.log must be writable by the app user.
    ssh_run(host, f"mkdir -p /var/log/spwa && chown {system_user}:{system_user} /var/log/spwa && chmod 755 /var/log/spwa")
    ssh_run(host, f"touch /var/log/spwa/{project.package}.log && chown {system_user}:{system_user} /var/log/spwa/{project.package}.log")
    with tempfile.NamedTemporaryFile("w", suffix=".cron", delete=False) as f:
        f.write(content)
        local_cron = f.name
    try:
        remote_cron = f"/tmp/{app_name}.cron"
        ssh_run(host, f"rm -f {remote_cron}", check=False)
        scp_up(host, local_cron, remote_cron)
        # cron.d files MUST be owned by root and mode 644 (or 600) or cron ignores them.
        ssh_run(host, f"mv {remote_cron} /etc/cron.d/{app_name} && chown root:root /etc/cron.d/{app_name} && chmod 644 /etc/cron.d/{app_name}")
    finally:
        Path(local_cron).unlink(missing_ok=True)


TLS_MODES = ("origin-cert", "host-cert", "letsencrypt")


def _tls_config(stack: dict[str, Any], app_name: str) -> dict[str, Any]:
    app_tls = stack.get("apps", {}).get(app_name, {}).get("tls")
    return app_tls if app_tls else stack.get("server", {}).get("tls", {})


def _refuse_to_drop_tls(host: Host, stack: dict[str, Any], app_name: str) -> None:
    """Stop before rendering an HTTP-only site over a live HTTPS one.

    With no tls block the nginx site gets no 443 server, so the domain falls
    through to whichever site is the default on 443 — another app's cert, which
    Cloudflare answers with a 526. That has only ever meant a lost tls block,
    so ask rather than guess. Removing the site file on the host is the way to
    go HTTP-only on purpose.
    """
    if _tls_config(stack, app_name).get("mode") in TLS_MODES:
        return
    site = f"/etc/nginx/sites-available/{app_name}"
    if ssh_run(host, f"grep -qs ssl_certificate {site}", check=False).returncode == 0:
        raise click.ClickException(
            f"{app_name} is served over HTTPS now, but the stack has no tls setting for it,\n"
            f"so this would turn HTTPS off. Add an [apps.{app_name}.tls] block to the stack\n"
            f"file (see `ssl_certificate` in {site} on the host for the paths in use).\n"
            f"To go HTTP-only on purpose, remove {site} on the host first."
        )


def _install_tls_cert(host: Host, stack: dict[str, Any], app_name: str,
                      domain: str) -> tuple[str, str]:
    """Return (cert_path, key_path) that nginx should point at. Modes:

    - `origin-cert`  — Cloudflare/etc origin cert. spwa scp's the cert files
      to /etc/ssl/spwa/<app>.{crt,key} and returns those paths.
    - `host-cert`    — a cert already installed on the host, at paths the
      stack names. spwa copies nothing and only checks it is there. This is
      what a wildcard shared by several apps wants: origin-cert would put a
      duplicate under each app name, turning one rotation into n redeploys.
    - `letsencrypt`  — cert already managed by certbot on the host at the
      standard /etc/letsencrypt/live/<domain>/{fullchain,privkey}.pem paths.
      spwa touches nothing; just returns the paths.
    - unset / other  — no TLS. Returns ("", "").

    Per-app override: `stack.apps[<name>].tls` wins over `stack.server.tls`.
    Necessary when one stack hosts an app on Cloudflare origin cert AND
    another app on Let's Encrypt.
    """
    tls_cfg = _tls_config(stack, app_name)
    mode = tls_cfg.get("mode")
    if mode == "origin-cert":
        cert_local = tls_cfg.get("cert")
        key_local = tls_cfg.get("key")
        if not cert_local or not key_local:
            raise click.ClickException(
                "server.tls.mode is 'origin-cert' but cert/key paths are missing."
            )
        remote_cert = f"/etc/ssl/spwa/{app_name}.crt"
        remote_key = f"/etc/ssl/spwa/{app_name}.key"
        ssh_run(host, "mkdir -p /etc/ssl/spwa && chmod 755 /etc/ssl/spwa")
        scp_up(host, cert_local, f"/tmp/{app_name}.crt")
        scp_up(host, key_local, f"/tmp/{app_name}.key")
        ssh_run(host, f"mv /tmp/{app_name}.crt {remote_cert} && chmod 644 {remote_cert}")
        ssh_run(host, f"mv /tmp/{app_name}.key {remote_key} && chmod 600 {remote_key}")
        return remote_cert, remote_key
    if mode == "host-cert":
        cert = tls_cfg.get("cert")
        key = tls_cfg.get("key")
        if not cert or not key:
            raise click.ClickException(
                "tls.mode is 'host-cert' but cert/key paths are missing."
            )
        for path in (cert, key):
            if ssh_run(host, f"test -f {path}", check=False).returncode != 0:
                raise click.ClickException(
                    f"tls.mode is 'host-cert' but {path} is not on {host.address}. "
                    f"Install the certificate there first, or use 'origin-cert' "
                    f"to have spwa upload it."
                )
        return cert, key

    if mode == "letsencrypt":
        if not domain:
            raise click.ClickException(
                "server.tls.mode is 'letsencrypt' but no domain — set [app].domain in spwa.toml"
            )
        cert = f"/etc/letsencrypt/live/{domain}/fullchain.pem"
        key = f"/etc/letsencrypt/live/{domain}/privkey.pem"
        # Sanity-check: cert must already exist on the target. spwa doesn't run certbot.
        r = ssh_run(host, f"test -f {cert} && test -f {key}", check=False)
        if r.returncode != 0:
            raise click.ClickException(
                f"letsencrypt cert not found at {cert} on {host.target}. "
                f"Run `certbot --nginx -d {domain}` on the host first."
            )
        return cert, key
    return "", ""


def _apply_migrations_remote(host: Host, project: project_mod.Project,
                             stack: dict[str, Any], app_name: str) -> None:
    """Ship framework schema + app migrations and run them on the target.

    Uses the per-app DATABASE_URL (same one systemd will export) so migrations
    run as the app user, not the admin — matches production access reality.

    For adopted apps, the framework schema step is skipped entirely: the tables
    already exist (from the pre-spwa era) and the app user may not own them,
    so running CREATE INDEX IF NOT EXISTS would fail with "must be owner of
    table". App migrations still run.
    """
    if not project.capabilities.db:
        return
    dialect = stack["capabilities"]["db"]["engine"]
    fw = SQL_DIR / f"framework-{dialect}.sql"
    deploy_dir = _effective_deploy_dir(stack, app_name)
    system_user = _effective_user(stack, app_name)
    is_adopted = "adopted_from" in stack.get("apps", {}).get(app_name, {})
    remote_fw = f"{deploy_dir}/.spwa/framework.sql"
    ssh_run(host, f"sudo -u {system_user} mkdir -p {deploy_dir}/.spwa")
    scp_up(host, str(fw), f"/tmp/spwa-framework-{app_name}.sql")
    ssh_run(host, f"mv /tmp/spwa-framework-{app_name}.sql {remote_fw} && chown {system_user}:{system_user} {remote_fw}")

    # For adopted apps skip framework — but still create _migrations so app
    # migrations can be tracked. It's a fresh table nobody else owns.
    migrations_remote = f"{deploy_dir}/migrations"
    client = "psql -v ON_ERROR_STOP=1" if dialect == "postgres" else "mysql"
    fw_step = (
        f'{client} "$DATABASE_URL" -c "CREATE TABLE IF NOT EXISTS _migrations '
        f'(name VARCHAR(255) PRIMARY KEY, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"'
        if is_adopted else
        f'{client} "$DATABASE_URL" < {remote_fw}'
    )
    script = "\n".join([
        "#!/bin/bash", "set -euo pipefail",
        fw_step,
        f'if [ -d "{migrations_remote}" ]; then',
        f'  APPLIED=$({client} "$DATABASE_URL" -Atc "SELECT name FROM _migrations" 2>/dev/null || true)',
        f'  for f in {migrations_remote}/*.sql; do',
        '    [ -e "$f" ] || continue',
        '    base=$(basename "$f")',
        '    if echo "$APPLIED" | grep -qxF "$base"; then continue; fi',
        '    echo "applying $base"',
        f'    {client} "$DATABASE_URL" < "$f"',
        f'    {client} "$DATABASE_URL" -c "INSERT INTO _migrations (name) VALUES (\'$base\')"',
        '  done',
        'fi',
    ]) + "\n"
    remote_script = f"/tmp/spwa-migrate-{app_name}.sh"
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
        f.write(script)
        local_script = f.name
    try:
        # Old runs may have left a version owned by the app user; rm before scp.
        ssh_run(host, f"rm -f {remote_script}", check=False)
        scp_up(host, local_script, remote_script)
        ssh_run(host, f"chmod +x {remote_script} && chown {system_user}:{system_user} {remote_script}")
        db_url = _effective_database_url(stack, app_name)
        # psql/mysql don't understand SQLAlchemy driver hints (`postgresql+psycopg2://`,
        # `mysql+pymysql://`) — strip them so the CLI can parse the URL.
        psql_url = db_url.replace("postgresql+psycopg2://", "postgresql://") \
                         .replace("mysql+pymysql://", "mysql://")
        # sudo -u strips env by default; use --preserve-env after `env` sets DATABASE_URL.
        ssh_run(host,
            f"sudo --preserve-env=DATABASE_URL -u {system_user} "
            f"env DATABASE_URL={shlex_quote(psql_url)} bash {remote_script}")
    finally:
        Path(local_script).unlink(missing_ok=True)


def shlex_quote(s: str) -> str:
    import shlex
    return shlex.quote(s)


def _ensure_database(host: Host, stack: dict[str, Any], app_name: str) -> None:
    """Create the per-app database + role on first deploy."""
    db = stack.get("capabilities", {}).get("db", {})
    if not db.get("enabled"):
        return
    engine = db["engine"]
    admin_url = _admin_url(db)
    if engine == "postgres":
        # Ship two SQL scripts + a driver bash script; run with PGURL via env.
        _ensure_database_pg(host, admin_url, app_name)
    else:
        _ensure_database_mysql(host, db, app_name)


def _ensure_database_pg(host: Host, admin_url: str, app_name: str) -> None:
    """Idempotently create per-app role + database + schema grant on postgres."""
    # 1. Create role if missing (in admin DB — usually 'defaultdb' on DO)
    # 2. Create database if missing (owned by the role)
    # 3. Grant schema public on the *app* database (pg 15+ requires this)
    # Use \gexec so IF NOT EXISTS semantics for CREATE ROLE (which lacks it in pg).
    role_sql = (
        f"SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', '{app_name}', '{app_name}') "
        f"WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{app_name}')\n\\gexec\n"
    )
    db_sql = (
        f"SELECT format('CREATE DATABASE %I OWNER %I', '{app_name}', '{app_name}') "
        f"WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = '{app_name}')\n\\gexec\n"
    )
    parsed = urllib.parse.urlparse(admin_url)
    app_admin_url = urllib.parse.urlunparse((
        parsed.scheme, parsed.netloc, f"/{app_name}",
        parsed.params, parsed.query, parsed.fragment,
    ))
    grant_sql = (
        f'GRANT ALL ON SCHEMA public TO "{app_name}";\n'
        f'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO "{app_name}";\n'
        f'ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO "{app_name}";\n'
    )
    remote = f"/tmp/spwa-ensure-{app_name}"
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp)
        (p / "role.sql").write_text(role_sql)
        (p / "db.sql").write_text(db_sql)
        (p / "grant.sql").write_text(grant_sql)
        ssh_run(host, f"mkdir -p {remote}")
        for name in ("role.sql", "db.sql", "grant.sql"):
            scp_up(host, str(p / name), f"{remote}/{name}")
    admin_q = shlex_quote(admin_url)
    app_q = shlex_quote(app_admin_url)
    # Wrap in sh -c so $PGURL is expanded by the inner shell *after* env sets it.
    ssh_run(host, f"env PGURL={admin_q} sh -c 'psql \"$PGURL\" -v ON_ERROR_STOP=1 -f {remote}/role.sql'")
    ssh_run(host, f"env PGURL={admin_q} sh -c 'psql \"$PGURL\" -v ON_ERROR_STOP=1 -f {remote}/db.sql'")
    ssh_run(host, f"env PGURL={app_q} sh -c 'psql \"$PGURL\" -v ON_ERROR_STOP=1 -f {remote}/grant.sql'")
    ssh_run(host, f"rm -rf {remote}")


def _ensure_database_mysql(host: Host, db: dict[str, Any], app_name: str) -> None:
    pwd = db.get("admin_password", "")
    pwd_arg = f"-p'{pwd}'" if pwd else ""
    ssh_run(host, (
        f"mysql -h {db['host']} -P {db.get('port', 3306)} -u {db['admin_user']} {pwd_arg} "
        f"-e \"CREATE DATABASE IF NOT EXISTS {app_name}; "
        f"CREATE USER IF NOT EXISTS '{app_name}'@'%' IDENTIFIED BY '{app_name}'; "
        f"GRANT ALL ON {app_name}.* TO '{app_name}'@'%'; FLUSH PRIVILEGES;\""
    ), check=False)


def _admin_url(db: dict[str, Any]) -> str:
    """Admin connection URL.

    If `connection_url` is set, use it verbatim (preserves query params like
    `sslmode=require` that managed providers require). Otherwise construct
    from host/port/admin_user/admin_password with URL-encoding.
    """
    if url := db.get("connection_url"):
        return url
    engine = db["engine"]
    pwd = db.get("admin_password", "")
    enc_pwd = urllib.parse.quote(pwd, safe="") if pwd else ""
    auth = f"{db['admin_user']}:{enc_pwd}" if pwd else db["admin_user"]
    if engine == "postgres":
        return f"postgresql://{auth}@{db['host']}:{db.get('port', 5432)}/postgres"
    return f"mysql://{auth}@{db['host']}:{db.get('port', 3306)}"


def _per_app_db_url(db: dict[str, Any], app_name: str, app_password: str) -> str:
    """Build the per-app DATABASE_URL, preserving the admin URL's scheme and query
    (so `sslmode=require` etc. carry over). Swap creds and DB name."""
    admin = _admin_url(db)
    parsed = urllib.parse.urlparse(admin)
    enc_pw = urllib.parse.quote(app_password, safe="")
    netloc = f"{app_name}:{enc_pw}@{parsed.hostname}"
    if parsed.port:
        netloc += f":{parsed.port}"
    return urllib.parse.urlunparse((
        parsed.scheme, netloc, f"/{app_name}",
        parsed.params, parsed.query, parsed.fragment,
    ))


# ── main entry points ────────────────────────────────────────────────────────

def cmd_deploy(stack_override: str | None, adopt: bool, force: bool) -> None:
    project = project_mod.require_project()
    stack_name = _resolve_stack_name(project, stack_override)
    stack = vault.load_stack(stack_name)
    _capability_check(project, stack)

    app_name = project.name
    host = _host_from_stack(stack)

    if adopt:
        click.echo(f"Probing {host.target} for existing deploys…")
        apps = probe(host)
        if not apps:
            raise click.ClickException("no throwback/spwa apps found on host.")
        print_apps(apps)
        picks = [a for a in apps if a.unit == app_name]
        if not picks:
            raise click.ClickException(
                f"no app named '{app_name}' found on host. "
                f"Rename in spwa.toml or pick from list above."
            )
        target = picks[0]
        if not click.confirm(f"adopt {target.unit} ({target.kind}-shaped) into stack '{stack_name}'?"):
            raise click.ClickException("aborted.")
        # Extract as much as we can from the running unit — these are the
        # ground-truth values, not spwa defaults. Save them so subsequent
        # `spwa update` reuses the existing user / DATABASE_URL / deploy dir
        # instead of stomping on them.
        adopted_dir = target.working_dir.replace("/python", "") or _deploy_dir(app_name)
        adopted_entry: dict[str, Any] = {
            "deploy_dir": adopted_dir,
            "domain": target.nginx_domain or project.domain,
            "adopted_from": target.kind,
        }
        if target.system_user:
            adopted_entry["system_user"] = target.system_user
        if target.environ.get("DATABASE_URL"):
            adopted_entry["database_url"] = target.environ["DATABASE_URL"]
        # Detect Let's Encrypt from the existing nginx site so future updates
        # keep pointing at the certbot-managed paths instead of scp'ing an
        # origin cert on top.
        nginx_body = ssh_run(host, f"cat /etc/nginx/sites-available/{app_name} 2>/dev/null",
                             check=False)
        if nginx_body.returncode == 0 and "/etc/letsencrypt/live/" in nginx_body.stdout:
            adopted_entry["tls"] = {"mode": "letsencrypt"}
        # Keep settings already in the entry (env, a tls block the user wrote).
        entry = stack.setdefault("apps", {}).setdefault(app_name, {})
        if "tls" in entry:
            adopted_entry.pop("tls", None)
        entry.update(adopted_entry)
        vault.save_stack(stack_name, stack)
        click.echo(f"claimed '{app_name}' on stack '{stack_name}'.")
        click.echo(f"  system_user:  {adopted_entry.get('system_user') or '(unknown — spwa will default to app name)'}")
        click.echo(f"  deploy_dir:   {adopted_dir}")
        click.echo(f"  DATABASE_URL: {'preserved' if 'database_url' in adopted_entry else '(none found — spwa will build one)'}")
        click.echo("next: `spwa update` to push spwa-shaped configs.")
        return

    _anti_clobber(host, stack, stack_name, app_name, project, force)
    _refuse_to_drop_tls(host, stack, app_name)

    deploy_dir = _effective_deploy_dir(stack, app_name)
    system_user = _effective_user(stack, app_name)
    domain = project.domain or f"{app_name}.local"

    # If we're not adopting, there's no DB yet. If we're on the --force path,
    # anti-clobber already got confirmation for existing state — but we still
    # avoid CREATE ROLE + CREATE DATABASE against a live cluster.
    is_adopted = "adopted_from" in stack.get("apps", {}).get(app_name, {})
    if not is_adopted:
        click.echo(f"1. Ensuring database exists (per-app: {app_name})…")
        _ensure_database(host, stack, app_name)
    else:
        click.echo("1. Skipping database creation (adopted app; DB is pre-existing).")

    click.echo(f"2. Creating deploy user + directory {deploy_dir}…")
    ssh_run(host, f"id -u {system_user} >/dev/null 2>&1 || useradd -r -s /bin/bash -d {deploy_dir} {system_user}")
    ssh_run(host, f"mkdir -p {deploy_dir} && chown -R {system_user}:{system_user} {deploy_dir}")

    click.echo(f"3. Rsyncing code → {deploy_dir} (persistent dirs preserved)…")
    _ensure_persistent_dirs(host, project, deploy_dir, system_user)
    rsync_up(host, str(project.root), deploy_dir,
             excludes=_rsync_excludes_for_project(project))
    ssh_run(host, f"chown -R {system_user}:{system_user} {deploy_dir}")

    # Ship the spwa framework alongside the app. `spwa` is a name taken on PyPI
    # (an unrelated 10.1 release), so we cannot rely on `pip install spwa`
    # resolving to us. Instead we ship the source and install locally.
    spwa_source = Path(__file__).resolve().parents[3]
    click.echo(f"3b. Syncing spwa framework → /opt/spwa (shared, from {spwa_source.name})…")
    ssh_run(host, "mkdir -p /opt/spwa && chmod 755 /opt/spwa")
    rsync_up(host, str(spwa_source), "/opt/spwa", excludes=RSYNC_EXCLUDES)

    click.echo("4. Installing TLS cert (if configured)…")
    tls_cert, tls_key = _install_tls_cert(host, stack, app_name, domain)
    if tls_cert:
        click.echo(f"   TLS cert: {tls_cert}")
    else:
        click.echo("   (no TLS configured — HTTP only)")

    service_env = _service_env(project, stack, app_name)
    configs = _render_configs(project, stack, app_name, domain, service_env,
                              tls_cert=tls_cert, tls_key=tls_key)
    click.echo("5. Installing systemd / nginx / sudoers configs…")
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        for name, content in configs.items():
            (tmpdir / name).write_text(content)
        scp_up(host, str(tmpdir / f"{app_name}.service"), f"/tmp/{app_name}.service")
        scp_up(host, str(tmpdir / app_name), f"/tmp/{app_name}.nginx")
        scp_up(host, str(tmpdir / f"deploy-{app_name}"), f"/tmp/{app_name}.sudoers")
    ssh_run(host, f"mv /tmp/{app_name}.service /etc/systemd/system/{app_name}.service")
    ssh_run(host, f"mv /tmp/{app_name}.nginx /etc/nginx/sites-available/{app_name}")
    ssh_run(host, f"mv /tmp/{app_name}.sudoers /etc/sudoers.d/deploy-{app_name} && chmod 440 /etc/sudoers.d/deploy-{app_name}")
    ssh_run(host, f"ln -sf /etc/nginx/sites-available/{app_name} /etc/nginx/sites-enabled/{app_name}")
    # Do NOT rm /etc/nginx/sites-enabled/default here — a sibling app on the box
    # may be using it. If the default site conflicts, the user removes it manually.

    click.echo("6. Building venv + installing spwa framework + app…")
    ssh_run(host, f"sudo -u {system_user} python3 -m venv {deploy_dir}/.venv")
    # Install spwa first (wheel-built from /opt/spwa), then the app editable.
    # Single pip call so the dependency graph resolves locally, not from PyPI.
    ssh_run(host, f"sudo -u {system_user} {deploy_dir}/.venv/bin/pip install --quiet /opt/spwa -e {deploy_dir}")

    click.echo("7. Applying framework schema + migrations…")
    _apply_migrations_remote(host, project, stack, app_name)

    click.echo("8. Enabling and starting service…")
    ssh_run(host, "systemctl daemon-reload")
    ssh_run(host, f"systemctl enable --now {app_name}")

    click.echo("9. Reloading nginx…")
    ssh_run(host, "nginx -t && (systemctl is-active --quiet nginx && systemctl reload nginx || systemctl start nginx)")

    click.echo("10. Installing cron drop-in (if declared)…")
    _install_crontab(host, project, stack, app_name, service_env)

    _record_deploy(stack_name, app_name, deploy_dir, domain)

    scheme = "https" if tls_cert else "http"
    click.echo("")
    click.echo(f"deployed {app_name} to stack '{stack_name}'  →  {scheme}://{domain}/")


def cmd_update(stack_override: str | None = None) -> None:
    project = project_mod.require_project()
    stack_name = _resolve_stack_name(project, stack_override)
    stack = vault.load_stack(stack_name)
    app_name = project.name
    if not _is_deployed(stack, app_name):
        raise click.ClickException(
            f"stack '{stack_name}' has no deploy of '{app_name}'. Run `spwa deploy` first."
        )
    host = _host_from_stack(stack)
    _refuse_to_drop_tls(host, stack, app_name)
    deploy_dir = _effective_deploy_dir(stack, app_name)
    system_user = _effective_user(stack, app_name)

    click.echo(f"1. Rsyncing code → {deploy_dir} (persistent dirs preserved)…")
    _ensure_persistent_dirs(host, project, deploy_dir, system_user)
    rsync_up(host, str(project.root), deploy_dir,
             excludes=_rsync_excludes_for_project(project))
    ssh_run(host, f"chown -R {system_user}:{system_user} {deploy_dir}")

    spwa_source = Path(__file__).resolve().parents[3]
    click.echo("1b. Syncing spwa framework → /opt/spwa…")
    ssh_run(host, "mkdir -p /opt/spwa && chmod 755 /opt/spwa")
    rsync_up(host, str(spwa_source), "/opt/spwa", excludes=RSYNC_EXCLUDES)

    click.echo("2. Reinstalling spwa framework + app…")
    # The venv might not exist yet (first `spwa update` after `spwa deploy --adopt`).
    ssh_run(host, f"[ -d {deploy_dir}/.venv ] || sudo -u {system_user} python3 -m venv {deploy_dir}/.venv")
    ssh_run(host, f"sudo -u {system_user} {deploy_dir}/.venv/bin/pip install --quiet --force-reinstall --no-deps /opt/spwa")
    ssh_run(host, f"sudo -u {system_user} {deploy_dir}/.venv/bin/pip install --quiet -e {deploy_dir}")

    # Re-render service configs so env/domain changes propagate. Idempotent.
    click.echo("3. Refreshing systemd unit (in case env or domain changed)…")
    domain = project.domain or f"{app_name}.local"
    tls_cert, tls_key = _install_tls_cert(host, stack, app_name, domain)
    service_env = _service_env(project, stack, app_name)
    configs = _render_configs(project, stack, app_name, domain,
                              service_env, tls_cert=tls_cert, tls_key=tls_key)
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        for fname, content in configs.items():
            (tmpdir / fname).write_text(content)
        scp_up(host, str(tmpdir / f"{app_name}.service"), f"/tmp/{app_name}.service")
        scp_up(host, str(tmpdir / app_name), f"/tmp/{app_name}.nginx")
        scp_up(host, str(tmpdir / f"deploy-{app_name}"), f"/tmp/{app_name}.sudoers")
    ssh_run(host, f"mv /tmp/{app_name}.service /etc/systemd/system/{app_name}.service")
    ssh_run(host, f"mv /tmp/{app_name}.nginx /etc/nginx/sites-available/{app_name}")
    ssh_run(host, f"mv /tmp/{app_name}.sudoers /etc/sudoers.d/deploy-{app_name} && chmod 440 /etc/sudoers.d/deploy-{app_name}")
    ssh_run(host, f"ln -sf /etc/nginx/sites-available/{app_name} /etc/nginx/sites-enabled/{app_name}")
    ssh_run(host, "systemctl daemon-reload")

    click.echo("4. Applying pending migrations…")
    _apply_migrations_remote(host, project, stack, app_name)

    click.echo("5. Refreshing cron drop-in (if declared)…")
    _install_crontab(host, project, stack, app_name, service_env)

    click.echo("6. Restarting service…")
    ssh_run(host, f"systemctl restart {app_name}")

    click.echo("7. Reloading nginx…")
    ssh_run(host, "nginx -t && systemctl reload nginx")

    click.echo(f"updated {app_name} on stack '{stack_name}'.")
