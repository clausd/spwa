"""Tests for the adopt-migration gaps:

  1. `probe.probe()` extracts `User=` and `Environment="DATABASE_URL=..."`
     from a running systemd unit.
  2. `cmd_deploy --adopt` saves those into stack.apps.<name>.
  3. `_effective_user` / `_effective_deploy_dir` / `_effective_database_url`
     return adopted values when present, otherwise spwa defaults.
  4. `_service_env` uses the adopted DATABASE_URL verbatim (preserves password).
  5. `_install_tls_cert` in 'letsencrypt' mode returns the standard certbot
     paths and doesn't copy anything.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import click
import pytest

from spwa.cli import deploy
from spwa.cli.probe import probe, RemoteApp
from spwa.cli.project import Capabilities, Project
from spwa.cli.remote import Host


HOST = Host(address="1.2.3.4", user="root")


def _cp(returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


def _project(**over) -> Project:
    return Project(
        root=Path("/tmp/fake"),
        name=over.get("name", "demodag"),
        package="demodag",
        capabilities=over.get("capabilities",
                              Capabilities(identity=True, db=True, mail=True)),
    )


def _stack_with_apps(apps_entry: dict) -> dict:
    return {
        "kind": "digitalocean",
        "server": {"ip": "1.2.3.4", "ssh_key": "", "deploy_user": "root"},
        "capabilities": {
            "db": {"enabled": True, "engine": "postgres", "mode": "managed",
                   "connection_url": "postgresql://admin:X@db.example/postgres?sslmode=require",
                   "host": "db.example", "port": 5432},
            "mail": {"enabled": True, "mode": "smtp"},
            "identity": {"enabled": True},
        },
        "apps": {"demodag": apps_entry} if apps_entry else {},
    }


# ── probe.probe extracts User + DATABASE_URL ────────────────────────────────

def _fake_unit(user: str, db_url: str, workdir: str = "/opt/demodag/python") -> str:
    return f"""[Unit]
Description=Demodag
[Service]
Type=simple
User={user}
WorkingDirectory={workdir}
Environment="DATABASE_URL={db_url}"
Environment="THROWBACK_PATH=/opt/throwback"
ExecStart=/opt/demodag/python/.venv/bin/uvicorn main:app --workers 2
"""


def test_probe_extracts_user_and_database_url():
    unit_body = _fake_unit("deploy",
        "postgresql+psycopg2://demodag:REALPW@db.example/demodag?sslmode=require")

    def side(host, cmd, **kw):
        if "ls /etc/systemd/system" in cmd:
            return _cp(returncode=0, stdout="/etc/systemd/system/demodag.service\n")
        if "cat /etc/systemd/system/demodag.service" in cmd:
            return _cp(returncode=0, stdout=unit_body)
        if "cat /etc/nginx/sites-available/demodag" in cmd:
            return _cp(returncode=0, stdout="server { server_name join.demodag.org; }")
        return _cp(returncode=1)

    with patch("spwa.cli.probe.ssh_run", side_effect=side):
        apps = probe(HOST)
    assert len(apps) == 1
    a = apps[0]
    assert a.unit == "demodag"
    assert a.system_user == "deploy"
    assert a.environ["DATABASE_URL"] == "postgresql+psycopg2://demodag:REALPW@db.example/demodag?sslmode=require"
    assert a.working_dir == "/opt/demodag/python"
    assert a.nginx_domain == "join.demodag.org"
    assert a.kind == "throwback"   # THROWBACK_PATH env → detected as throwback


# ── effective-* helpers respect adopted stack.apps entries ──────────────────

def test_effective_user_defaults_to_app_name():
    stack = _stack_with_apps({})   # no claim yet
    assert deploy._effective_user(stack, "demodag") == "demodag"


def test_effective_user_uses_adopted_when_set():
    stack = _stack_with_apps({"system_user": "deploy"})
    assert deploy._effective_user(stack, "demodag") == "deploy"


def test_effective_deploy_dir_uses_adopted():
    stack = _stack_with_apps({"deploy_dir": "/opt/legacy-demodag"})
    assert deploy._effective_deploy_dir(stack, "demodag") == "/opt/legacy-demodag"


def test_effective_database_url_uses_adopted():
    stack = _stack_with_apps({"database_url": "postgresql://demodag:REALPW@db/demodag?sslmode=require"})
    assert deploy._effective_database_url(stack, "demodag") == \
        "postgresql://demodag:REALPW@db/demodag?sslmode=require"


def test_effective_database_url_builds_default_when_not_adopted():
    """Fresh app: build per-app URL from stack config, not the adopted URL."""
    stack = _stack_with_apps({})
    url = deploy._effective_database_url(stack, "demodag")
    # Should end up as demodag:demodag@db.example/demodag with sslmode preserved
    assert "demodag:demodag@db.example" in url
    assert "/demodag" in url
    assert "sslmode=require" in url


# ── _service_env uses adopted DATABASE_URL (preserves the real password) ────

def test_service_env_prefers_adopted_database_url():
    stack = _stack_with_apps({"database_url": "postgresql://demodag:SECRETPW@db/demodag?sslmode=require"})
    env = deploy._service_env(_project(), stack, "demodag")
    assert env["DATABASE_URL"] == "postgresql://demodag:SECRETPW@db/demodag?sslmode=require"
    # NOT the constructed fallback with password == app name
    assert "demodag:demodag" not in env["DATABASE_URL"]


# ── letsencrypt TLS mode: returns paths, copies nothing ────────────────────

def test_install_tls_cert_letsencrypt_mode_returns_certbot_paths():
    stack = {"server": {"tls": {"mode": "letsencrypt"}}}
    with patch("spwa.cli.deploy.ssh_run", return_value=_cp(returncode=0)), \
         patch("spwa.cli.deploy.scp_up") as scp_mock:
        cert, key = deploy._install_tls_cert(HOST, stack, "demodag", "join.demodag.org")
    assert cert == "/etc/letsencrypt/live/join.demodag.org/fullchain.pem"
    assert key == "/etc/letsencrypt/live/join.demodag.org/privkey.pem"
    scp_mock.assert_not_called()   # spwa does NOT copy the cert


def test_install_tls_cert_letsencrypt_fails_loudly_when_cert_missing():
    stack = {"server": {"tls": {"mode": "letsencrypt"}}}
    with patch("spwa.cli.deploy.ssh_run", return_value=_cp(returncode=1)):
        with pytest.raises(click.ClickException, match="letsencrypt cert not found"):
            deploy._install_tls_cert(HOST, stack, "demodag", "join.demodag.org")


def test_install_tls_cert_no_mode_returns_empty():
    stack = {"server": {}}
    cert, key = deploy._install_tls_cert(HOST, stack, "demodag", "join.demodag.org")
    assert cert == "" and key == ""


def test_install_tls_cert_per_app_override_wins_over_stack_default():
    """One stack can host apps on different TLS modes — apps.<name>.tls wins."""
    stack = {
        "server": {"tls": {"mode": "origin-cert",
                           "cert": "/local/cf.crt", "key": "/local/cf.key"}},
        "apps": {"demodag": {"tls": {"mode": "letsencrypt"}}},
    }
    with patch("spwa.cli.deploy.ssh_run", return_value=_cp(returncode=0)), \
         patch("spwa.cli.deploy.scp_up") as scp_mock:
        cert, key = deploy._install_tls_cert(HOST, stack, "demodag", "join.demodag.org")
    assert cert == "/etc/letsencrypt/live/join.demodag.org/fullchain.pem"
    scp_mock.assert_not_called()   # letsencrypt path — no cert copy


# ── nginx template renders letsencrypt paths ────────────────────────────────

def test_nginx_template_renders_with_letsencrypt_paths():
    from spwa.cli.render import render
    out = render("nginx-site.conf.j2", {
        "app_name": "demodag", "domain": "join.demodag.org",
        "socket_path": "/run/demodag/demodag.sock",
        "tls_cert": "/etc/letsencrypt/live/join.demodag.org/fullchain.pem",
        "tls_key":  "/etc/letsencrypt/live/join.demodag.org/privkey.pem",
    })
    assert "listen 443 ssl" in out
    assert "/etc/letsencrypt/live/join.demodag.org/fullchain.pem" in out
    assert "return 301 https://" in out   # http→https redirect on the :80 block


# ── systemd template honors adopted system_user ─────────────────────────────

def test_systemd_template_honors_system_user():
    from spwa.cli.render import render
    out = render("systemd.service.j2", {
        "app_name": "demodag", "system_user": "deploy",
        "package": "demodag", "deploy_dir": "/opt/demodag",
        "socket_path": "/run/demodag/demodag.sock", "workers": 2,
        "environment_lines": 'Environment="DATABASE_URL=postgresql://…"',
        "tls_cert": "", "tls_key": "",
    })
    assert "User=deploy" in out
    assert "Group=deploy" in out
    # deploy_dir stays as spwa expects; only the *user* is inherited
    assert "WorkingDirectory=/opt/demodag" in out
