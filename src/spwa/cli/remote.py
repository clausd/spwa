"""spwa remote — SSH / rsync / scp helpers."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Iterable

import click


@dataclass
class Host:
    address: str            # e.g. "1.2.3.4" or "deploy@host"
    ssh_port: int = 22
    ssh_key: str = ""
    user: str = ""          # explicit user; overrides one embedded in address
    strict_host_keys: bool = True   # False for docker-sim (throwaway boxes)

    @property
    def target(self) -> str:
        addr = self.address
        if "@" not in addr and self.user:
            addr = f"{self.user}@{addr}"
        return addr

    def as_user(self, user: str) -> "Host":
        return Host(address=self.address.split("@")[-1], ssh_port=self.ssh_port,
                    ssh_key=self.ssh_key, user=user,
                    strict_host_keys=self.strict_host_keys)

    def ssh_opts(self) -> list[str]:
        if self.strict_host_keys:
            opts = ["-o", "StrictHostKeyChecking=accept-new", "-o", "BatchMode=yes"]
        else:
            # Throwaway sim boxes get rebuilt often; ignore host-key churn.
            opts = ["-o", "StrictHostKeyChecking=no",
                    "-o", "UserKnownHostsFile=/dev/null",
                    "-o", "LogLevel=ERROR",
                    "-o", "BatchMode=yes"]
        if self.ssh_port and self.ssh_port != 22:
            opts += ["-p", str(self.ssh_port)]
        if self.ssh_key:
            opts += ["-i", self.ssh_key]
        return opts


def ssh_run(host: Host, command: str, *, check: bool = True,
            capture: bool = True) -> subprocess.CompletedProcess:
    args = ["ssh", *host.ssh_opts(), host.target, command]
    result = subprocess.run(args, capture_output=capture, text=True)
    if check and result.returncode != 0:
        raise click.ClickException(
            f"ssh {host.target} failed (exit {result.returncode}):\n"
            f"  cmd: {command}\n"
            f"  stderr: {result.stderr.strip()}"
        )
    return result


def rsync_up(host: Host, source: str, dest: str, *,
             excludes: Iterable[str] = (), skip_gitignored: bool = False) -> None:
    """Mirror source to dest. skip_gitignored leaves out what the source's
    .gitignore files name, and removes any such file already at dest: for
    spwa's own code, where an ignored file is a local secret, never a build
    product (an app's ignored build output, by contrast, has to ship)."""
    ssh_cmd = " ".join(["ssh", *host.ssh_opts()])
    args = ["rsync", "-az", "--delete", "-e", ssh_cmd]
    if skip_gitignored:
        args += ["--filter", ":- .gitignore", "--delete-excluded"]
    for pat in excludes:
        args += ["--exclude", pat]
    args += [f"{source}/", f"{host.target}:{dest}/"]
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode != 0:
        raise click.ClickException(f"rsync failed:\n{result.stderr.strip()}")


def scp_up(host: Host, local: str, remote: str) -> None:
    # Reuse host's ssh_opts via `-o` so we get the same strictness policy.
    opts: list[str] = []
    for tok in host.ssh_opts():
        opts.append(tok)
    # scp uses -P not -p; strip the -p that ssh_opts added and re-add as -P.
    fixed: list[str] = []
    i = 0
    while i < len(opts):
        if opts[i] == "-p" and i + 1 < len(opts):
            fixed += ["-P", opts[i + 1]]
            i += 2
        else:
            fixed.append(opts[i])
            i += 1
    args = ["scp", *fixed, local, f"{host.target}:{remote}"]
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode != 0:
        raise click.ClickException(f"scp failed:\n{result.stderr.strip()}")
