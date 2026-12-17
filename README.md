# spwa — simple python app platform

Heroku-style one-liners for Vue + FastAPI apps deployed to any Linux host you can SSH into. Ships a runtime library and a deploy CLI in one package.

## Install

```bash
# From GitHub (not on PyPI yet):
pip install git+https://github.com/clausd/spwa.git

# Or clone + editable install if you want to hack on spwa itself:
git clone https://github.com/clausd/spwa.git
pip install -e ./spwa
```

Puts a `spwa` binary on your PATH and exposes `from spwa import ...` for apps.

## Two things the CLI manages

- **The app** — the current repo, described by `spwa.toml`.
- **The stacks** — named infrastructure configs in `~/.spwa/stacks/*.toml`. One stack can host many apps;
  each app's own settings and secrets (domain, tls, env, its own mail login) live in
  `~/.spwa/stacks/<stack>/<app>.toml`. A setting lives in one file or the other, never both: deploy refuses an overlap.

Global commands (`spwa stacks`, `spwa configure`, `spwa info`, ...) work anywhere. App commands (`spwa deploy`, `spwa update`, ...) require a `spwa.toml` in the current directory (or an ancestor).

## Quickstart

```bash
# 1. Set up a stack (interactive; asks per capability)
spwa configure prod db
spwa configure prod mail
spwa configure prod identity
spwa configure prod cron       # optional

# 2. Scaffold a new app
mkdir myapp && cd myapp
spwa init                       # clones spwa-skeleton and wires it as a project

# 3. Deploy
spwa deploy                     # first-time, anti-clobber
# ... edit code ...
spwa update                     # push new version + run migrations
```

## What's in the box

Four capabilities apps can opt into (`spwa.toml → [capabilities]`):

- **identity** — email-loop signup + login + verification. Wire with `spwa.identity.router(...)`.
- **db** — PostgreSQL or MySQL. Ordered `migrations/*.sql` in the repo, run by `spwa update`.
- **mail** — SMTP send + `{{variable}}` templates.
- **cron** — top-level `crontab` file → scheduled callables in `<pkg>/tasks.py`.

Plus, for agents: personal API tokens (`spwa.tokens`) and an MCP endpoint (`spwa.mcp`) that
exposes only the tasks you list in `<pkg>/agent.py` — not the whole API.
And edit history (`spwa.history`, Postgres): `SELECT spwa_track('todos')` in a migration
records every change to that table with who made it and whether by browser, API token,
MCP or cron. And sharing (`spwa.workspaces`): resources live in workspaces whose
members are owners, editors or viewers; one `workspaces.require(...)` per route.
And presence (`spwa.presence`): who else has this open, pushed live to the page by
`/presence.js`.
And live documents (`spwa.docs`): a JSON tree that several people and agents edit at
once, with the server deciding the order, every edit attributed, and any past
version recoverable. `/docs.js` is the browser side.

See [spwa-todo](https://github.com/clausd/spwa-todo) for a reference app that uses all four.

## Design promises

- Heroku-style simplicity, but **anywhere** — colo Linux, any of the named cloud providers (Scaleway, OVH, DigitalOcean, AWS, GCP, Azure), or a local docker sim. Provisioning tooling (Pulumi, Terraform, provider CLIs) is an implementation detail — never surfaced in `spwa.toml`.
- **Anti-clobber**: `spwa deploy` refuses to overwrite an existing app slot. Use `spwa update` for updates; `--force` requires typed-name confirmation.
- **Local vault is trusted**: stack configs stay plaintext on your dev box. Export with `spwa export` (age-encrypted) to share or back up.
- **No github-checkout dependencies** on target hosts. The runtime is a pip install; apps depend on `spwa` in their own `pyproject.toml`.

## Migrating from throwback

If you have an app on the parked throwback framework:

```bash
cd my-old-throwback-app
spwa adopt                              # rewrites config to spwa.toml, copies frontend
spwa import ~/.throwback/stacks/        # if you had any stacks locally
spwa deploy --adopt                     # probes the live server, asks before claiming
```

## Docs

- `llms.txt` — dense reference optimized for coding agents.
- Individual verb `--help` — `spwa deploy --help`, etc.

## Status

Early. Everything the CLI implements is here; sharp edges remain. Feedback welcome.

## License

[MPL-2.0](LICENSE) — Mozilla Public License 2.0. File-level weak copyleft:
modifications to spwa source files must be shared under the same license,
but you can use spwa in a larger work under any license.
