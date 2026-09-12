"""spwa configure — interactive dialogs for capability setup on a stack.

Each capability owns a section under `[capabilities.<name>]` in the stack file.
Fixed capability set: identity, db, mail, cron.
"""
from __future__ import annotations

from typing import Callable

import click

from spwa.cli import vault


CAPABILITIES = ("identity", "db", "mail", "cron")

_CAP_DIALOGS: dict[str, Callable[[dict], dict]] = {}


def dialog(name: str) -> Callable:
    def _reg(fn: Callable[[dict], dict]) -> Callable:
        _CAP_DIALOGS[name] = fn
        return fn
    return _reg


def run_dialog(stack_name: str, capability: str) -> None:
    if capability not in _CAP_DIALOGS:
        raise click.ClickException(
            f"unknown capability '{capability}'. Valid: {', '.join(CAPABILITIES)}"
        )
    stack = vault.load_stack(stack_name) if vault.stack_exists(stack_name) else {"kind": _prompt_kind()}
    caps = stack.setdefault("capabilities", {})
    current = caps.get(capability, {})
    updated = _CAP_DIALOGS[capability](current)
    updated["enabled"] = True
    caps[capability] = updated
    vault.save_stack(stack_name, stack)
    click.echo(f"configured {capability} on stack '{stack_name}'.")


STACK_KINDS = (
    "colo",           # bare Linux you SSH into — spwa doesn't touch provisioning
    "docker-sim",     # local docker VPS simulator
    "scaleway",
    "ovh",
    "digitalocean",
    "aws",
    "gcp",
    "azure",
)


def _prompt_kind() -> str:
    click.echo("New stack — which kind of host?")
    click.echo("  colo         bare Linux you SSH into (spwa doesn't provision anything)")
    click.echo("  docker-sim   local docker container (for testing)")
    click.echo("  scaleway | ovh | digitalocean | aws | gcp | azure   (cloud providers)")
    return click.prompt("kind", type=click.Choice(list(STACK_KINDS), case_sensitive=False))


# ── identity ─────────────────────────────────────────────────────────────────

@dialog("identity")
def _identity(current: dict) -> dict:
    require_verify = click.confirm(
        "Require email verification before login?",
        default=bool(current.get("require_verification", True)),
    )
    mail_ref = click.prompt(
        "Which mail capability provides delivery?",
        default=current.get("mail") or "mail",
    )
    click.echo("Password hashing:")
    click.echo("  sha256     default; interchangeable with the Perl CrudApp backend")
    click.echo("  argon2id   stronger; needs `pip install 'spwa[argon2]'` on the host.")
    click.echo("             Existing passwords keep working and migrate on next login.")
    password_algo = click.prompt(
        "password_algo",
        type=click.Choice(["sha256", "argon2id"]),
        default=current.get("password_algo", "sha256"),
    )
    return {"require_verification": require_verify, "mail": mail_ref,
            "password_algo": password_algo}


# ── db ───────────────────────────────────────────────────────────────────────

@dialog("db")
def _db(current: dict) -> dict:
    engine = click.prompt(
        "Engine",
        type=click.Choice(["postgres", "mysql"]),
        default=current.get("engine", "postgres"),
    )
    mode = click.prompt(
        "Mode: 'local' (server hosts the DB), 'remote' (external DB), or 'managed' (provider-managed, e.g. RDS)",
        type=click.Choice(["local", "remote", "managed"]),
        default=current.get("mode", "local"),
    )
    host = click.prompt("Admin host", default=current.get("host") or "localhost")
    port = click.prompt("Admin port", type=int,
                        default=current.get("port") or (5432 if engine == "postgres" else 3306))
    admin_user = click.prompt("Admin user", default=current.get("admin_user") or "postgres")
    admin_password = click.prompt(
        "Admin password (blank if peer/socket auth)",
        default=current.get("admin_password") or "",
        show_default=False,
        hide_input=True,
    )
    return {
        "engine": engine,
        "mode": mode,
        "host": host,
        "port": port,
        "admin_user": admin_user,
        "admin_password": admin_password,
    }


# ── mail ─────────────────────────────────────────────────────────────────────

@dialog("mail")
def _mail(current: dict) -> dict:
    mode = click.prompt(
        "Mode: 'smtp' (remote SMTP relay), 'local-relay' (server's own postfix), 'none' (silently drop)",
        type=click.Choice(["smtp", "local-relay", "none"]),
        default=current.get("mode", "smtp"),
    )
    out: dict = {"mode": mode}
    if mode == "smtp":
        out["host"] = click.prompt("SMTP host", default=current.get("host") or "smtp.postmarkapp.com")
        out["port"] = click.prompt("SMTP port", type=int, default=current.get("port") or 587)
        out["starttls"] = click.confirm("Use STARTTLS?", default=bool(current.get("starttls", True)))
        out["user"] = click.prompt("SMTP username", default=current.get("user") or "")
        out["password"] = click.prompt(
            "SMTP password", default=current.get("password") or "",
            show_default=False, hide_input=True,
        )
    if mode != "none":
        out["from_addr"] = click.prompt(
            "From address",
            default=current.get("from_addr") or "noreply@example.com",
        )
    return out


# ── cron ─────────────────────────────────────────────────────────────────────

@dialog("cron")
def _cron(current: dict) -> dict:
    mode = click.prompt(
        "Mode: 'system' (system crontab, requires root) or 'user' (deploy user's crontab)",
        type=click.Choice(["system", "user"]),
        default=current.get("mode", "user"),
    )
    return {"mode": mode}
