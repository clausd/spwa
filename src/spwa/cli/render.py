"""spwa render — Jinja2 template rendering from packaged templates/."""
from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, FileSystemLoader


TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
SQL_DIR = Path(__file__).resolve().parent.parent / "sql"


def render(name: str, variables: dict) -> str:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        keep_trailing_newline=True,
    )
    return env.get_template(name).render(**variables)
