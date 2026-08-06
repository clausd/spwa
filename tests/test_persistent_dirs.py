"""Unit tests for [app].persistent_dirs — spwa's no-clobber mechanism for
runtime-writable directories (uploads, generated files, etc.).

Two guarantees:
  1. Excluded from rsync so `spwa update` never overwrites them.
  2. Created on the target during deploy so the app can write to them.
"""
from __future__ import annotations

import subprocess
import tempfile
import tomllib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import tomli_w  # only for building test fixtures — spwa uses stdlib tomllib for reads

# tomli_w may not be present; fall back to manual TOML for tests
try:
    import tomli_w
    _write_toml = lambda d: tomli_w.dumps(d)
except ImportError:
    def _write_toml(d: dict) -> str:
        lines = []
        for k, v in d.items():
            if isinstance(v, dict):
                lines.append(f"[{k}]")
                for kk, vv in v.items():
                    if isinstance(vv, list):
                        arr = ", ".join(f'"{x}"' for x in vv)
                        lines.append(f"{kk} = [{arr}]")
                    elif isinstance(vv, bool):
                        lines.append(f"{kk} = {'true' if vv else 'false'}")
                    else:
                        lines.append(f'{kk} = "{vv}"')
        return "\n".join(lines) + "\n"

from spwa.cli.deploy import (
    RSYNC_EXCLUDES,
    _ensure_persistent_dirs,
    _rsync_excludes_for_project,
)
from spwa.cli.project import Project, Capabilities, _load


def _cp(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _proj(persistent: list[str]) -> Project:
    return Project(
        root=Path("/tmp/fake"),
        name="fakeapp",
        package="fakeapp",
        capabilities=Capabilities(),
        persistent_dirs=persistent,
    )


HOST = MagicMock(target="root@example.com")


# ── project.py parsing ───────────────────────────────────────────────────────

def test_persistent_dirs_load_normalizes_trailing_slash(tmp_path):
    (tmp_path / "spwa.toml").write_text(_write_toml({
        "app": {"name": "x", "package": "x", "persistent_dirs": ["uploads", "data/"]},
        "capabilities": {},
    }))
    p = _load(tmp_path / "spwa.toml")
    assert p.persistent_dirs == ["uploads/", "data/"]


def test_persistent_dirs_default_empty(tmp_path):
    (tmp_path / "spwa.toml").write_text(_write_toml({
        "app": {"name": "x", "package": "x"},
        "capabilities": {},
    }))
    p = _load(tmp_path / "spwa.toml")
    assert p.persistent_dirs == []


def test_persistent_dirs_absolute_rejected(tmp_path):
    import click
    (tmp_path / "spwa.toml").write_text(_write_toml({
        "app": {"name": "x", "package": "x", "persistent_dirs": ["/etc/passwd"]},
        "capabilities": {},
    }))
    with pytest.raises(click.ClickException, match="relative"):
        _load(tmp_path / "spwa.toml")


def test_persistent_dirs_dotdot_rejected(tmp_path):
    import click
    (tmp_path / "spwa.toml").write_text(_write_toml({
        "app": {"name": "x", "package": "x", "persistent_dirs": ["../outside"]},
        "capabilities": {},
    }))
    with pytest.raises(click.ClickException, match="relative"):
        _load(tmp_path / "spwa.toml")


# ── rsync exclusion ──────────────────────────────────────────────────────────

def test_rsync_excludes_includes_all_defaults_plus_app_dirs():
    excludes = _rsync_excludes_for_project(_proj(["uploads/", "user_files/"]))
    # Defaults still present
    assert ".git/" in excludes and "__pycache__/" in excludes and ".claude/" in excludes
    # App-declared additions
    assert "uploads/" in excludes
    assert "user_files/" in excludes


def test_rsync_excludes_no_persistent_dirs_is_just_defaults():
    excludes = _rsync_excludes_for_project(_proj([]))
    assert tuple(excludes) == RSYNC_EXCLUDES


def test_rsync_excludes_uploads_not_hardcoded():
    """Regression guard: if uploads/ sneaks back into RSYNC_EXCLUDES as a
    hardcoded default, apps that DON'T name it can be surprised. Every
    persistent dir must be declared."""
    assert "uploads/" not in RSYNC_EXCLUDES


# ── mkdir on deploy ──────────────────────────────────────────────────────────

def test_ensure_persistent_dirs_mkdirs_and_chowns():
    calls: list[str] = []
    def side(_host, cmd, **_kw):
        calls.append(cmd)
        return _cp(returncode=0)
    with patch("spwa.cli.deploy.ssh_run", side_effect=side):
        _ensure_persistent_dirs(HOST, _proj(["uploads/", "cache/"]),
                                deploy_dir="/opt/fakeapp", system_user="deploy")
    # Two mkdir commands, one per dir
    assert any("mkdir -p /opt/fakeapp/uploads" in c for c in calls)
    assert any("mkdir -p /opt/fakeapp/cache" in c for c in calls)
    # Ownership set (non-recursive — file mtimes stay put on existing content)
    assert any("chown deploy:deploy /opt/fakeapp/uploads" in c for c in calls)
    assert not any("chown -R" in c for c in calls)


def test_ensure_persistent_dirs_noop_when_empty():
    with patch("spwa.cli.deploy.ssh_run") as mock:
        _ensure_persistent_dirs(HOST, _proj([]),
                                deploy_dir="/opt/fakeapp", system_user="deploy")
    assert mock.call_count == 0
