"""The vault's `[apps.<name>]` settings survive a deploy, and an update never
silently turns HTTPS off.

The incident: settings written before the first deploy made the entry look
deployed, so deploy refused and needed --force; the forced deploy then saved
`{deploy_dir, domain}` over the entry, dropping its tls and env blocks; the
next `spwa update` rendered an HTTP-only nginx site, the domain fell through
to another app's cert on 443, and Cloudflare answered 526.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import click
import pytest

from spwa.cli import deploy, vault
from spwa.cli.project import Capabilities, Project
from spwa.cli.remote import Host


HOST = Host(address="1.2.3.4", user="root")
TLS = {"mode": "host-cert", "cert": "/etc/ssl/x/x.crt", "key": "/etc/ssl/x/x.key"}


def _cp(returncode: int = 0, stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


def _project() -> Project:
    return Project(root=Path("/tmp/fake"), name="myapp", package="myapp",
                   capabilities=Capabilities(identity=True, db=False, mail=False))


def _stack(entry: dict | None) -> dict:
    stack = {
        "kind": "colo",
        "server": {"ip": "1.2.3.4", "ssh_port": 22, "ssh_key": "", "deploy_user": "root"},
        "capabilities": {"identity": {"enabled": True}},
    }
    if entry is not None:
        stack["apps"] = {"myapp": entry}
    return stack


@pytest.fixture
def vault_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(vault, "STACKS_DIR", tmp_path)
    monkeypatch.setattr(vault, "ARCHIVE_DIR", tmp_path / "archived")
    return tmp_path


# ── a finished deploy keeps the entry's settings ────────────────────────────

def test_record_deploy_keeps_tls_and_env(vault_dir):
    vault.save_stack("prod", _stack({"tls": TLS, "env": {"ADMINS": "a@b.c"}}))
    deploy._record_deploy("prod", "myapp", "/opt/myapp", "myapp.example")
    entry = vault.load_app("prod", "myapp")
    assert "apps" not in vault.load_stack("prod")   # moved into its own file
    assert entry == {"tls": TLS, "env": {"ADMINS": "a@b.c"},
                     "deploy_dir": "/opt/myapp", "domain": "myapp.example"}


def test_record_deploy_keeps_settings_written_while_it_ran(vault_dir):
    vault.save_stack("prod", _stack(None))
    started_with = vault.load_stack("prod")
    vault.save_stack("prod", _stack({"tls": TLS}))   # the user edits mid-deploy
    deploy._record_deploy("prod", "myapp", "/opt/myapp", "myapp.example")
    assert vault.load_app("prod", "myapp")["tls"] == TLS
    assert "apps" not in started_with


def test_record_deploy_keeps_other_apps(vault_dir):
    stack = _stack({"tls": TLS})
    stack["apps"]["sibling"] = {"deploy_dir": "/opt/sibling", "env": {"K": "v"}}
    vault.save_stack("prod", stack)
    deploy._record_deploy("prod", "myapp", "/opt/myapp", "myapp.example")
    assert vault.load_stack("prod")["apps"]["sibling"] == {"deploy_dir": "/opt/sibling", "env": {"K": "v"}}


# ── settings alone are not a deploy ──────────────────────────────────────────

# ── host file and app files ──────────────────────────────────────────────────

def test_app_capabilities_complete_the_hosts(vault_dir):
    host = _stack(None)
    host["capabilities"]["mail"] = {"enabled": True, "mode": "smtp", "host": "smtp.example", "port": 465}
    vault.save_stack("prod", host)
    vault.save_app_file("prod", "myapp", {
        "domain": "myapp.example",
        "capabilities": {"mail": {"user": "me@myapp.example", "from_addr": "me@myapp.example"}},
    })
    view = vault.app_view("prod", "myapp")
    assert view["capabilities"]["mail"] == {
        "enabled": True, "mode": "smtp", "host": "smtp.example", "port": 465,
        "user": "me@myapp.example", "from_addr": "me@myapp.example"}
    assert view["apps"]["myapp"] == {"domain": "myapp.example"}
    assert "user" not in vault.load_stack("prod")["capabilities"]["mail"]   # view is not saved


def test_a_key_in_both_files_is_refused(vault_dir):
    host = _stack(None)
    host["capabilities"]["mail"] = {"enabled": True, "from_addr": "shared@example"}
    vault.save_stack("prod", host)
    vault.save_app_file("prod", "myapp", {"capabilities": {"mail": {"from_addr": "me@example"}}})
    with pytest.raises(click.ClickException, match=r"capabilities\.mail\.from_addr is set in both"):
        vault.app_view("prod", "myapp")


def test_inline_entry_and_app_file_may_not_disagree(vault_dir):
    vault.save_stack("prod", _stack({"domain": "old.example"}))
    vault.save_app_file("prod", "myapp", {"domain": "new.example"})
    with pytest.raises(click.ClickException, match="domain is set in both"):
        vault.load_app("prod", "myapp")


def test_inline_entry_and_app_file_merge(vault_dir):
    vault.save_stack("prod", _stack({"tls": TLS}))
    vault.save_app_file("prod", "myapp", {"env": {"K": "v"}})
    assert vault.load_app("prod", "myapp") == {"tls": TLS, "env": {"K": "v"}}
    assert vault.list_apps("prod") == ["myapp"]
    deploy._record_deploy("prod", "myapp", "/opt/myapp", "myapp.example")
    assert vault.load_app_file("prod", "myapp") == {
        "tls": TLS, "env": {"K": "v"}, "deploy_dir": "/opt/myapp", "domain": "myapp.example"}


def test_app_files_are_private(vault_dir):
    p = vault.save_app_file("prod", "myapp", {"env": {"SECRET": "x"}})
    assert p == vault_dir / "prod" / "myapp.toml"
    assert p.stat().st_mode & 0o077 == 0
    assert p.parent.stat().st_mode & 0o077 == 0


def test_archive_takes_app_files_along(vault_dir):
    vault.save_stack("prod", _stack(None))
    vault.save_app_file("prod", "myapp", {"domain": "x"})
    vault.archive_stack("prod")
    assert vault.load_app_file("prod", "myapp") == {"domain": "x"}
    assert not (vault_dir / "prod").exists()


def test_settings_only_entry_does_not_block_deploy():
    side = lambda h, c, **kw: _cp(0, "ok\n") if c == "echo ok" else _cp(1)
    with patch("spwa.cli.deploy.ssh_run", side_effect=side):
        deploy._anti_clobber(HOST, _stack({"tls": TLS}), "prod", "myapp", _project(), force=False)


def test_settings_only_entry_does_not_make_strangers_ours():
    def side(host, cmd, **kw):
        if "/etc/systemd/system/myapp.service" in cmd:
            return _cp(0)
        return _cp(1)
    with patch("spwa.cli.deploy.ssh_run", side_effect=side):
        findings = deploy.probe_collisions(HOST, _stack({"tls": TLS}), "myapp", _project())
    assert findings and not any(f.ours for f in findings)


def test_update_refuses_an_entry_that_was_never_deployed():
    with patch("spwa.cli.project.require_project", return_value=_project()), \
         patch("spwa.cli.vault.load_stack", return_value=_stack({"tls": TLS})), \
         patch("spwa.cli.deploy.ssh_run") as ssh, \
         patch("spwa.cli.deploy.rsync_up") as rsync, \
         patch("spwa.cli.deploy.scp_up"):
        with pytest.raises(click.ClickException, match="spwa deploy"):
            deploy.cmd_update("prod")
    ssh.assert_not_called()
    rsync.assert_not_called()


# ── update / deploy never drop HTTPS without being told ─────────────────────

def test_update_stops_before_turning_https_off():
    def side(host, cmd, **kw):
        return _cp(0) if "grep -qs ssl_certificate /etc/nginx/sites-available/myapp" in cmd else _cp(1)
    with patch("spwa.cli.project.require_project", return_value=_project()), \
         patch("spwa.cli.vault.load_stack", return_value=_stack({"deploy_dir": "/opt/myapp"})), \
         patch("spwa.cli.deploy.ssh_run", side_effect=side), \
         patch("spwa.cli.deploy.rsync_up") as rsync, \
         patch("spwa.cli.deploy.scp_up") as scp:
        with pytest.raises(click.ClickException, match=r"(?s)\[tls\] block.*myapp\.toml"):
            deploy.cmd_update("prod")
    rsync.assert_not_called()   # stopped before touching anything
    scp.assert_not_called()


def test_no_tls_is_fine_when_the_site_was_http_only():
    with patch("spwa.cli.deploy.ssh_run", return_value=_cp(1)):
        deploy._refuse_to_drop_tls(HOST, _stack({"deploy_dir": "/opt/myapp"}), "myapp")


def test_a_tls_setting_needs_no_check():
    with patch("spwa.cli.deploy.ssh_run") as ssh:
        deploy._refuse_to_drop_tls(HOST, _stack({"tls": TLS}), "myapp")
        stack = _stack({})
        stack["server"]["tls"] = {"mode": "letsencrypt"}
        deploy._refuse_to_drop_tls(HOST, stack, "myapp")
    ssh.assert_not_called()
