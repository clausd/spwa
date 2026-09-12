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

The real fix is probably an explicit `[apps.<name>.capabilities.<cap>]` layer
that merges over the stack's, rather than routing overrides through env vars.
Worth designing before a third app lands on a shared stack.
