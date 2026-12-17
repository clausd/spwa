# spwa backlog

## Capability config is stack-level; it breaks down with several apps

Surfaced deploying Snack onto the `do` stack alongside demodag and spwa-todo.

A stack models *one app's* infrastructure. The moment two apps share one,
every capability needs an app-scoped layer, and only some have it:

- **mail** — had none. Both apps would have sent as `today@classy.dk`.
  Patched narrowly: `[apps.<name>.env]` may now override capability keys,
  while `SPWA_APP_NAME`, `SPWA_APP_DOMAIN` and `DATABASE_URL` stay
  framework-owned. That is an escape hatch, not a design.
- **tls** — already has it (`stack.apps[<name>].tls` beats `server.tls`), but
  assumed a cert per app. A wildcard shared by several apps got duplicated per
  app, turning one rotation into n redeploys. Added `host-cert` mode: name a
  cert already on the host, copy nothing.
- **db** — fine by construction; each app gets its own database and role.
- **identity, cron** — untested with several apps sharing a stack.

Done: app files (`~/.spwa/stacks/<stack>/<app>.toml`) with their own
`[capabilities.<cap>]` keys. They complete the host's rather than override them,
and a key set in both is refused. The `SPWA_SMTP_*` env overrides still work
but are no longer needed. Still open: `spwa configure` writes only the host
file; an `--app` flag for the app-level keys would finish it.

## Lessons from Readme (guiltfree_feeds) that belong in the framework

Each of these is worked around in the app today; every spwa app will hit them.

Done: statement timeout by default (`spwa.db`, off in cron) and the startup
warning for `async def` routes that use the db (`spwa.web.warn_async_db_routes`).
Readme can drop its own `connect` listener and `AMADEUS_STATEMENT_TIMEOUT_MS`.

- **SSRF guard for fetching user-supplied URLs (later).** Readme's feed discovery
  refuses private, loopback and link-local addresses, including after redirects,
  with an env escape hatch for local testing (`src/amadeus/discover.py`,
  `AMADEUS_DISCOVER_ALLOW_PRIVATE=1`). Any app that fetches a URL a user typed
  needs the same check. Proposal: a small `spwa.net` helper, an httpx client or
  transport that resolves and checks each hop.

## Connecting a user across spwa apps: a handshake, not an identity service

today.classy.dk and a hosted brainmeld should be able to act for the same
person without a central login. Idea: signed in to app A, "connect to B";
B sends you to A with a one-time request, A asks you to confirm, then hands B
an API token narrowed to what you agreed (tokens can already be narrowed to a
workspace). Each side keeps "my user ↔ their user" and either can revoke.
Until then an agent bridges apps by holding a token for each MCP endpoint.
