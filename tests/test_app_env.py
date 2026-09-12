"""
Tests for [app.env] — app-declared environment variables.

The split under test: spwa.toml is committed and holds non-secret defaults,
while [apps.<name>.env] in the stack vault holds secrets and always wins.
"""
import sys
from pathlib import Path

import click
import pytest

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR / "src"))

from spwa.cli import deploy, project as project_mod  # noqa: E402
from spwa.cron import render_crontab  # noqa: E402


def write_project(tmp_path: Path, body: str) -> project_mod.Project:
    (tmp_path / "spwa.toml").write_text(body)
    return project_mod.find_project(tmp_path)


BASE_TOML = """
[app]
name = "demo"
package = "demo"

[capabilities]
db = false
"""


# ── Parsing and validation ───────────────────────────────────────────────────

def test_env_is_read_from_spwa_toml(tmp_path):
    proj = write_project(tmp_path, BASE_TOML + """
[app.env]
FEATURE_FLAGS = "beta,gamma"
MAX_UPLOAD_MB = 25
""")
    # Numbers are coerced to strings — everything reaching systemd is text.
    assert proj.env == {"FEATURE_FLAGS": "beta,gamma", "MAX_UPLOAD_MB": "25"}


def test_missing_env_section_is_empty(tmp_path):
    assert write_project(tmp_path, BASE_TOML).env == {}


@pytest.mark.parametrize("key", ["lowercase", "Has-Dash", "1LEADING", "with space"])
def test_bad_key_names_rejected(tmp_path, key):
    with pytest.raises(click.ClickException, match="UPPER_SNAKE_CASE"):
        write_project(tmp_path, BASE_TOML + f'\n[app.env]\n"{key}" = "x"\n')


@pytest.mark.parametrize("key", ["DATABASE_URL", "SPWA_APP_NAME", "SPWA_SMTP_PASS"])
def test_framework_owned_keys_rejected(tmp_path, key):
    """An app must not be able to shadow its own DATABASE_URL or SMTP creds."""
    with pytest.raises(click.ClickException, match="reserved"):
        write_project(tmp_path, BASE_TOML + f'\n[app.env]\n{key} = "x"\n')


def test_non_scalar_value_rejected(tmp_path):
    with pytest.raises(click.ClickException, match="string or number"):
        write_project(tmp_path, BASE_TOML + '\n[app.env]\nLIST = ["a", "b"]\n')


def test_env_survives_save_round_trip(tmp_path):
    proj = write_project(tmp_path, BASE_TOML + '\n[app.env]\nAPI_BASE = "https://x.example"\n')
    project_mod.save_project(proj)
    assert project_mod.find_project(tmp_path).env == {"API_BASE": "https://x.example"}


# ── Merging into the service environment ─────────────────────────────────────

def test_vault_overrides_spwa_toml(tmp_path):
    """The whole point of the split: a secret in the vault beats the committed default."""
    proj = write_project(tmp_path, BASE_TOML + """
[app.env]
SLACK_SIGNING_SECRET = "placeholder"
API_BASE = "https://staging.example"
""")
    stack = {"apps": {"demo": {"env": {"SLACK_SIGNING_SECRET": "s3cr3t-from-vault"}}}}

    env = deploy._service_env(proj, stack, "demo")

    assert env["SLACK_SIGNING_SECRET"] == "s3cr3t-from-vault"
    assert env["API_BASE"] == "https://staging.example"


def test_vault_can_add_keys_absent_from_spwa_toml(tmp_path):
    proj = write_project(tmp_path, BASE_TOML)
    stack = {"apps": {"demo": {"env": {"ONLY_IN_VAULT": "yes"}}}}

    assert deploy._service_env(proj, stack, "demo")["ONLY_IN_VAULT"] == "yes"


def test_framework_keys_win_over_vault(tmp_path):
    """_clean_env guards spwa.toml, but the vault half is unvalidated — the
    merge order is what actually stops an app clobbering SPWA_APP_NAME."""
    proj = write_project(tmp_path, BASE_TOML.replace('name = "demo"',
                                                     'name = "demo"\ndisplay_name = "Demo App"'))
    stack = {"apps": {"demo": {"env": {"SPWA_APP_NAME": "hijacked"}}}}

    assert deploy._service_env(proj, stack, "demo")["SPWA_APP_NAME"] == "Demo App"


def test_an_app_can_override_its_own_sender(tmp_path):
    """Several apps on one stack should not all send mail as each other.

    SMTP is stack-level config, so without this every app on a shared stack
    inherits one From address — fine for one app, wrong the moment there are two."""
    proj = write_project(tmp_path, BASE_TOML.replace("db = false", "mail = true"))
    stack = {
        "capabilities": {"mail": {"enabled": True, "mode": "smtp",
                                  "host": "smtp.example", "from_addr": "shared@example.com",
                                  "user": "shared@example.com", "password": "a"}},
        "apps": {"demo": {"env": {"SPWA_SMTP_FROM": "snack-noreply@example.org",
                                  "SPWA_SMTP_USER": "snack-noreply@example.org",
                                  "SPWA_SMTP_PASS": "b"}}},
    }

    env = deploy._service_env(proj, stack, "demo")

    assert env["SPWA_SMTP_FROM"] == "snack-noreply@example.org"
    assert env["SPWA_SMTP_USER"] == "snack-noreply@example.org"
    # Untouched keys still come from the stack.
    assert env["SPWA_SMTP_HOST"] == "smtp.example"


def test_identity_keys_are_never_overridable(tmp_path):
    """Which app this is, and which database it owns, stay the framework's to
    decide — borrowing another app's name or DATABASE_URL is a data leak."""
    proj = write_project(tmp_path, BASE_TOML.replace(
        'name = "demo"', 'name = "demo"\ndisplay_name = "Demo App"').replace(
        "db = false", "db = true"))
    stack = {
        "capabilities": {"db": {"enabled": True, "engine": "postgres",
                                "mode": "local", "host": "localhost", "port": 5432,
                                "admin_user": "postgres", "admin_password": ""}},
        "apps": {"demo": {"env": {"SPWA_APP_NAME": "hijacked",
                                  "SPWA_APP_DOMAIN": "evil.example",
                                  "DATABASE_URL": "postgresql:///someone_elses_db"}}},
    }

    env = deploy._service_env(proj, stack, "demo")

    assert env["SPWA_APP_NAME"] == "Demo App"
    assert env["SPWA_APP_DOMAIN"] == ""
    assert "someone_elses_db" not in env["DATABASE_URL"]


def test_app_env_reaches_cron(tmp_path):
    """Cron tasks run outside systemd, so they need the vars re-emitted."""
    proj = write_project(tmp_path, BASE_TOML + '\n[app.env]\nAPI_BASE = "https://x.example"\n')
    env = deploy._service_env(proj, {"apps": {"demo": {"env": {"TOKEN": "abc"}}}}, "demo")

    rendered = render_crontab("demo", "/opt/demo/.venv",
                              [("0 * * * *", "hourly")], user="demo", env=env)

    assert "API_BASE=https://x.example" in rendered
    assert "TOKEN=abc" in rendered


def test_password_algo_reaches_the_app(tmp_path):
    """The stack knob is useless unless deploy actually exports it."""
    proj = write_project(tmp_path, BASE_TOML.replace("db = false", "identity = true"))
    stack = {"capabilities": {"identity": {"enabled": True, "password_algo": "argon2id"}}}

    assert deploy._service_env(proj, stack, "demo")["SPWA_IDENTITY_PASSWORD_ALGO"] == "argon2id"


def test_password_algo_absent_when_unset(tmp_path):
    """No knob set means no env var, so the runtime default applies."""
    proj = write_project(tmp_path, BASE_TOML.replace("db = false", "identity = true"))
    stack = {"capabilities": {"identity": {"enabled": True}}}

    assert "SPWA_IDENTITY_PASSWORD_ALGO" not in deploy._service_env(proj, stack, "demo")


# ── Escaping ─────────────────────────────────────────────────────────────────

def test_systemd_escaping_of_awkward_values():
    """A secret containing a quote would otherwise produce an unparseable unit
    file, or silently truncate the value."""
    assert deploy._systemd_escape('a"b') == 'a\\"b'
    assert deploy._systemd_escape(r"back\slash") == r"back\\slash"
    assert deploy._systemd_escape("two\nlines") == "two lines"


def test_cron_env_cannot_inject_a_second_directive():
    rendered = render_crontab("demo", "/opt/demo/.venv", [("0 * * * *", "t")],
                              env={"TOKEN": "abc\nMAILTO=attacker@example.com"})

    assert "MAILTO=attacker@example.com" not in rendered.split("\n")
    assert "TOKEN=abc MAILTO=attacker@example.com" in rendered
