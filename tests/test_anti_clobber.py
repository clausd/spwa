"""Anti-clobber tests: claim table check + capability resource probes.

Mocks `ssh_run` and `click.prompt` so we exercise the wiring without a real host.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import click
import pytest

from spwa.cli.deploy import (
    Collision, _anti_clobber, probe_collisions,
)
from spwa.cli.project import Capabilities, Project
from spwa.cli.remote import Host


def _cp(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


def _with_preflight(fn):
    """Wrap a side_effect so `echo ok` (the preflight) always succeeds."""
    def wrapped(host, cmd, **kw):
        if cmd == "echo ok":
            return _cp(returncode=0, stdout="ok\n")
        return fn(host, cmd, **kw)
    return wrapped


def _project(**over) -> Project:
    return Project(
        root=Path("/tmp/fake"),
        name=over.get("name", "myapp"),
        package="myapp",
        capabilities=over.get("capabilities", Capabilities(identity=True, db=True, mail=True)),
    )


def _stack(app_claimed: bool = False, engine: str = "postgres") -> dict:
    stack = {
        "kind": "colo",
        "server": {"ip": "1.2.3.4", "ssh_port": 22, "ssh_key": "", "deploy_user": "root"},
        "capabilities": {
            "db": {"enabled": True, "engine": engine, "mode": "local",
                   "host": "localhost", "port": 5432 if engine == "postgres" else 3306,
                   "admin_user": "postgres" if engine == "postgres" else "root",
                   "admin_password": ""},
            "identity": {"enabled": True, "require_verification": True},
            "mail": {"enabled": True, "mode": "smtp"},
        },
    }
    if app_claimed:
        stack["apps"] = {"myapp": {"deploy_dir": "/opt/myapp"}}
    return stack


HOST = Host(address="1.2.3.4", user="root")


# ── probe_collisions unit tests ──────────────────────────────────────────────

def test_probe_finds_nothing_on_clean_host():
    with patch("spwa.cli.deploy.ssh_run", return_value=_cp(returncode=1)):
        findings = probe_collisions(HOST, _stack(), "myapp", _project())
    assert findings == []


def test_probe_finds_stray_systemd_unit():
    def side(host, cmd, **kw):
        if "/etc/systemd/system/myapp.service" in cmd:
            return _cp(returncode=0)
        return _cp(returncode=1)
    with patch("spwa.cli.deploy.ssh_run", side_effect=side):
        findings = probe_collisions(HOST, _stack(), "myapp", _project())
    kinds = [c.kind for c in findings]
    assert kinds == ["systemd"]
    assert findings[0].ours is False


def test_probe_finds_var_www_dir():
    def side(host, cmd, **kw):
        if "test -d /var/www/myapp" in cmd:
            return _cp(returncode=0)
        if "ls -A /var/www/myapp" in cmd:
            return _cp(returncode=0, stdout="index.html\n")
        return _cp(returncode=1)
    with patch("spwa.cli.deploy.ssh_run", side_effect=side):
        findings = probe_collisions(HOST, _stack(), "myapp", _project())
    kinds = [c.kind for c in findings]
    assert kinds == ["deploy_dir"]
    assert "/var/www/myapp" in findings[0].detail


def test_probe_skips_empty_dir():
    def side(host, cmd, **kw):
        if "test -d /opt/myapp" in cmd:
            return _cp(returncode=0)
        if "ls -A /opt/myapp" in cmd:
            return _cp(returncode=0, stdout="")
        return _cp(returncode=1)
    with patch("spwa.cli.deploy.ssh_run", side_effect=side):
        findings = probe_collisions(HOST, _stack(), "myapp", _project())
    assert findings == []


def test_probe_finds_postgres_db_and_role():
    def side(host, cmd, **kw):
        if "pg_database WHERE datname" in cmd:
            return _cp(returncode=0, stdout="1\n")
        if "pg_roles WHERE rolname" in cmd:
            return _cp(returncode=0, stdout="1\n")
        return _cp(returncode=1)
    with patch("spwa.cli.deploy.ssh_run", side_effect=side):
        findings = probe_collisions(HOST, _stack(), "myapp", _project())
    assert [c.kind for c in findings] == ["db", "db"]


def test_probe_finds_mysql_db():
    def side(host, cmd, **kw):
        if "SHOW DATABASES LIKE" in cmd:
            return _cp(returncode=0, stdout="myapp\n")
        return _cp(returncode=1)
    with patch("spwa.cli.deploy.ssh_run", side_effect=side):
        findings = probe_collisions(HOST, _stack(engine="mysql"), "myapp", _project())
    assert [c.kind for c in findings] == ["db"]


def test_probe_finds_managed_postgres_db():
    """Managed-mode DBs (RDS, provider-hosted, Pulumi-provisioned) must still be
    probed. The admin_url in the stack points at the managed endpoint; the
    probe runs via psql on the deploy host, which has network reach to the
    endpoint (it must, since the app itself will connect to it)."""
    stack = _stack()
    stack["capabilities"]["db"]["mode"] = "managed"
    stack["capabilities"]["db"]["host"] = "mydb.abc123.us-east-1.rds.amazonaws.com"
    stack["capabilities"]["db"]["admin_user"] = "pgroot"
    stack["capabilities"]["db"]["admin_password"] = "secret"

    seen_admin_url = []

    def side(host, cmd, **kw):
        if "pg_database WHERE datname" in cmd:
            seen_admin_url.append(cmd)
            return _cp(returncode=0, stdout="1\n")
        return _cp(returncode=1)

    with patch("spwa.cli.deploy.ssh_run", side_effect=side):
        findings = probe_collisions(HOST, stack, "myapp", _project())

    assert [c.kind for c in findings] == ["db"]
    # Verify the probe actually pointed at the managed endpoint, not localhost
    assert "rds.amazonaws.com" in seen_admin_url[0]


def test_probe_skips_db_when_capability_disabled():
    def side(host, cmd, **kw):
        assert "pg_database" not in cmd
        assert "SHOW DATABASES" not in cmd
        return _cp(returncode=1)
    project = _project(capabilities=Capabilities(identity=True, db=False, mail=True))
    with patch("spwa.cli.deploy.ssh_run", side_effect=side):
        findings = probe_collisions(HOST, _stack(), "myapp", project)
    assert findings == []


def test_probe_marks_findings_ours_when_claimed():
    def side(host, cmd, **kw):
        if "/etc/systemd/system/myapp.service" in cmd:
            return _cp(returncode=0)
        return _cp(returncode=1)
    with patch("spwa.cli.deploy.ssh_run", side_effect=side):
        findings = probe_collisions(HOST, _stack(app_claimed=True), "myapp", _project())
    assert len(findings) == 1
    assert findings[0].ours is True


# ── _anti_clobber wiring tests ───────────────────────────────────────────────

def test_anti_clobber_passes_on_clean_target_and_no_claim():
    side = _with_preflight(lambda h, c, **kw: _cp(returncode=1))
    with patch("spwa.cli.deploy.ssh_run", side_effect=side):
        _anti_clobber(HOST, _stack(), "prod", "myapp", _project(), force=False)


def test_anti_clobber_blocks_when_claim_exists():
    side = _with_preflight(lambda h, c, **kw: _cp(returncode=1))
    with patch("spwa.cli.deploy.ssh_run", side_effect=side):
        with pytest.raises(click.ClickException) as exc:
            _anti_clobber(HOST, _stack(app_claimed=True), "prod", "myapp", _project(), force=False)
    assert "spwa update" in exc.value.message


def test_anti_clobber_blocks_when_hostile_systemd_unit():
    def base(host, cmd, **kw):
        if "/etc/systemd/system/myapp.service" in cmd:
            return _cp(returncode=0)
        return _cp(returncode=1)
    with patch("spwa.cli.deploy.ssh_run", side_effect=_with_preflight(base)):
        with pytest.raises(click.ClickException) as exc:
            _anti_clobber(HOST, _stack(), "prod", "myapp", _project(), force=False)
    msg = exc.value.message.lower()
    assert "adopt" in msg or "clobber" in msg


def test_anti_clobber_blocks_when_hostile_pg_database():
    def base(host, cmd, **kw):
        if "pg_database WHERE datname" in cmd:
            return _cp(returncode=0, stdout="1\n")
        return _cp(returncode=1)
    with patch("spwa.cli.deploy.ssh_run", side_effect=_with_preflight(base)):
        with pytest.raises(click.ClickException):
            _anti_clobber(HOST, _stack(), "prod", "myapp", _project(), force=False)


def test_anti_clobber_force_wrong_typed_name_aborts():
    def base(host, cmd, **kw):
        if "/etc/systemd/system/myapp.service" in cmd:
            return _cp(returncode=0)
        return _cp(returncode=1)
    with patch("spwa.cli.deploy.ssh_run", side_effect=_with_preflight(base)), \
         patch("click.prompt", return_value="wrongname"):
        with pytest.raises(click.ClickException, match="aborted"):
            _anti_clobber(HOST, _stack(), "prod", "myapp", _project(), force=True)


def test_anti_clobber_force_correct_typed_name_passes():
    def base(host, cmd, **kw):
        if "/etc/systemd/system/myapp.service" in cmd:
            return _cp(returncode=0)
        return _cp(returncode=1)
    with patch("spwa.cli.deploy.ssh_run", side_effect=_with_preflight(base)), \
         patch("click.prompt", return_value="myapp"):
        _anti_clobber(HOST, _stack(), "prod", "myapp", _project(), force=True)


def test_anti_clobber_passes_when_findings_are_ours():
    """If the stack already claims the app and the target has matching
    resources, the findings are ours (not hostile). Claim conflict still needs
    --force + typed confirm to bypass, but 'ours' resources don't add errors."""
    def base(host, cmd, **kw):
        if "/etc/systemd/system/myapp.service" in cmd:
            return _cp(returncode=0)
        return _cp(returncode=1)
    with patch("spwa.cli.deploy.ssh_run", side_effect=_with_preflight(base)), \
         patch("click.prompt", return_value="myapp"):
        _anti_clobber(HOST, _stack(app_claimed=True), "prod", "myapp", _project(), force=True)


def test_anti_clobber_preflight_fails_loudly_on_broken_ssh():
    """If SSH itself is broken, we must NOT interpret every non-zero return as
    'resource absent' — we'd silently green-light a deploy onto a target we
    can't see. Preflight catches this."""
    def side(host, cmd, **kw):
        return _cp(returncode=255, stderr="host key verification failed")
    with patch("spwa.cli.deploy.ssh_run", side_effect=side):
        with pytest.raises(click.ClickException, match="SSH preflight"):
            _anti_clobber(HOST, _stack(), "prod", "myapp", _project(), force=False)
