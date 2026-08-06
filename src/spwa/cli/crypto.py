"""spwa crypto — age passphrase encryption for exports."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import click


def _require_age() -> None:
    if not shutil.which("age"):
        raise click.ClickException(
            "'age' is not installed. Install it: https://github.com/FiloSottile/age"
        )


def age_encrypt(source: Path, dest: Path) -> None:
    """Encrypt with a passphrase (age -p). Prompts on stdin."""
    _require_age()
    result = subprocess.run(
        ["age", "-p", "-o", str(dest), str(source)],
        capture_output=False, text=True,
    )
    if result.returncode != 0:
        raise click.ClickException(f"age encryption failed (exit {result.returncode})")
    click.echo(f"encrypted: {dest}", err=True)


def age_decrypt(source: Path, dest: Path) -> None:
    """Decrypt an age file. Prompts for passphrase if the file uses one."""
    _require_age()
    result = subprocess.run(
        ["age", "-d", "-o", str(dest), str(source)],
        capture_output=False, text=True,
    )
    if result.returncode != 0:
        raise click.ClickException(f"age decryption failed (exit {result.returncode})")
    click.echo(f"decrypted: {dest}", err=True)
