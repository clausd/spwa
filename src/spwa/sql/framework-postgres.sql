-- spwa framework tables (PostgreSQL)
-- Applied by `spwa deploy` before app-owned migrations run.

CREATE TABLE IF NOT EXISTS _auth (
    id             SERIAL PRIMARY KEY,
    username       TEXT UNIQUE NOT NULL,
    password_salt  TEXT NOT NULL,
    password_hash  TEXT NOT NULL,
    -- Which algorithm produced password_hash. Defaults to the Perl-compatible
    -- scheme so existing rows keep working untouched; verification always
    -- dispatches on this column, never on the configured algorithm.
    password_algo  TEXT NOT NULL DEFAULT 'sha256',
    access_rules   TEXT NOT NULL DEFAULT '{}',
    email          TEXT UNIQUE,
    email_verified INTEGER NOT NULL DEFAULT 0,
    created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Additive upgrade for databases created before password_algo existed.
-- CREATE TABLE IF NOT EXISTS leaves an existing table alone, so this is what
-- carries the column onto an already-deployed app when its spwa is updated.
ALTER TABLE _auth ADD COLUMN IF NOT EXISTS password_algo TEXT NOT NULL DEFAULT 'sha256';

CREATE TABLE IF NOT EXISTS _sessions (
    id         SERIAL PRIMARY KEY,
    token      TEXT UNIQUE NOT NULL,
    user_id    INTEGER NOT NULL REFERENCES _auth(id) ON DELETE CASCADE,
    expires_at TIMESTAMP NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
-- How the session was made: 'password' or 'magic'. A fresh magic-link session
-- may set a new password without the old one (POST /password) — that is the reset.
ALTER TABLE _sessions ADD COLUMN IF NOT EXISTS via TEXT NOT NULL DEFAULT 'password';
CREATE INDEX IF NOT EXISTS idx_sessions_token   ON _sessions(token);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON _sessions(expires_at);

CREATE TABLE IF NOT EXISTS _email_verifications (
    id         SERIAL PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES _auth(id) ON DELETE CASCADE,
    token      TEXT UNIQUE NOT NULL,
    expires_at TIMESTAMP NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_email_verif_token ON _email_verifications(token);
CREATE INDEX IF NOT EXISTS idx_email_verif_user  ON _email_verifications(user_id);

-- Single-use, short-lived links for passwordless sign-in. A row may exist
-- before the _auth row does: consuming a link for an unknown email creates
-- the account (see auth.consume_magic_link).
CREATE TABLE IF NOT EXISTS _magic_links (
    token       TEXT PRIMARY KEY,
    email       TEXT NOT NULL,
    user_id     INTEGER REFERENCES _auth(id) ON DELETE CASCADE,
    purpose     TEXT NOT NULL DEFAULT 'login',
    expires_at  TIMESTAMP NOT NULL,
    consumed_at TIMESTAMP,
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_magic_email ON _magic_links (email, created_at DESC);

-- Long-lived personal API tokens a user hands to an agent or script. Only the
-- SHA-256 of the token is stored; the token itself is shown once, at creation.
-- scope is 'read' (safe HTTP methods only) or 'write' (everything).
CREATE TABLE IF NOT EXISTS _api_tokens (
    id           SERIAL PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES _auth(id) ON DELETE CASCADE,
    name         TEXT NOT NULL,
    token_hash   TEXT UNIQUE NOT NULL,
    prefix       TEXT NOT NULL,
    scope        TEXT NOT NULL DEFAULT 'write',
    expires_at   TIMESTAMP,
    last_used_at TIMESTAMP,
    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_api_tokens_user ON _api_tokens(user_id);

-- Workspaces: who may touch which resources. An app's resource tables carry a
-- workspace_id; a member holds one role in a workspace: owner, editor or viewer.
-- Each user can have one personal workspace (personal_for), made on first use.
-- See spwa.workspaces.
CREATE TABLE IF NOT EXISTS _workspaces (
    id           SERIAL PRIMARY KEY,
    name         TEXT NOT NULL,
    personal_for INTEGER UNIQUE REFERENCES _auth(id) ON DELETE CASCADE,
    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS _workspace_members (
    workspace_id INTEGER NOT NULL REFERENCES _workspaces(id) ON DELETE CASCADE,
    user_id      INTEGER NOT NULL REFERENCES _auth(id) ON DELETE CASCADE,
    role         TEXT NOT NULL CHECK (role IN ('owner', 'editor', 'viewer')),
    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (workspace_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_workspace_members_user ON _workspace_members(user_id);

-- A token may be narrowed to one workspace: it then acts as its user there
-- and nowhere else. NULL means everywhere the user is a member.
ALTER TABLE _api_tokens ADD COLUMN IF NOT EXISTS
    workspace_id INTEGER REFERENCES _workspaces(id) ON DELETE CASCADE;

-- Presence: who has a resource open right now. One row per open tab
-- (client_id) in a room; a row not seen for spwa.presence.TTL seconds is gone.
-- state is a small JSON object the app shares, e.g. which field someone edits.
CREATE TABLE IF NOT EXISTS _presence (
    room       TEXT NOT NULL,
    client_id  TEXT NOT NULL,
    user_id    INTEGER NOT NULL REFERENCES _auth(id) ON DELETE CASCADE,
    state      TEXT NOT NULL DEFAULT '{}',
    seen_at    TIMESTAMP NOT NULL,
    PRIMARY KEY (room, client_id)
);

-- Live documents: a JSON tree several people and agents edit at once. The
-- server orders edits (JSON Patch batches) by version; _doc_ops is that order,
-- with who made each edit, so it is also the document's history. See spwa.docs.
CREATE TABLE IF NOT EXISTS _docs (
    doc_key    TEXT PRIMARY KEY,
    version    BIGINT NOT NULL DEFAULT 0,
    doc        JSONB NOT NULL,            -- the head: everything but the collections
    collections JSONB NOT NULL DEFAULT '[]',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
ALTER TABLE _docs ADD COLUMN IF NOT EXISTS collections JSONB NOT NULL DEFAULT '[]';

-- A collection's items, one record each (a brainmeld row, a todo): the
-- document reads {..., "<coll>": {"<item_id>": data}}. version is the
-- document version that last changed the item; _doc_ops says by whom.
CREATE TABLE IF NOT EXISTS _doc_items (
    doc_key  TEXT NOT NULL REFERENCES _docs(doc_key) ON DELETE CASCADE,
    coll     TEXT NOT NULL,
    item_id  TEXT NOT NULL,
    data     JSONB NOT NULL,
    version  BIGINT NOT NULL,
    PRIMARY KEY (doc_key, coll, item_id)
);
CREATE INDEX IF NOT EXISTS idx_doc_items_data ON _doc_items USING GIN (data jsonb_path_ops);
CREATE INDEX IF NOT EXISTS idx_doc_items_text
    ON _doc_items USING GIN (jsonb_to_tsvector('simple', data, '["string"]'));

CREATE TABLE IF NOT EXISTS _doc_ops (
    doc_key   TEXT NOT NULL REFERENCES _docs(doc_key) ON DELETE CASCADE,
    version   BIGINT NOT NULL,          -- the document's version after this batch
    ops       JSONB NOT NULL,
    undo      JSONB NOT NULL,           -- the ops that take version back to version - 1
    client_id TEXT,                     -- the tab that sent it
    op_id     TEXT,                     -- the client's id for the batch; makes retries safe
    actor_id  INTEGER,
    channel   TEXT,
    token_id  INTEGER,
    at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (doc_key, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_doc_ops_op ON _doc_ops (doc_key, op_id);

CREATE TABLE IF NOT EXISTS _login_attempts (
    username     TEXT PRIMARY KEY,
    failed_count INTEGER NOT NULL DEFAULT 0,
    locked_until INTEGER
);

CREATE TABLE IF NOT EXISTS _migrations (
    name       TEXT PRIMARY KEY,
    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Edit history: who changed what, and through which door. An app opts a table
-- in from one of its migrations:
--     SELECT spwa_track('todos');
--     SELECT spwa_track('notes', ignore => ARRAY['search_vector']);
-- Every insert, update and delete on it then lands here. The actor comes from
-- transaction-local settings that get_current_user and the MCP endpoint set
-- (spwa.history.set_actor), so routes and tools need no code of their own.
-- An insert stores the new row, a delete the old one, an update only the
-- columns that changed (old and new values). ignore'd columns are never stored.
CREATE TABLE IF NOT EXISTS _history (
    id         BIGSERIAL PRIMARY KEY,
    table_name TEXT NOT NULL,
    row_id     TEXT,                   -- the row's id column as text; NULL if it has none
    op         TEXT NOT NULL,          -- insert | update | delete
    old        JSONB,
    new        JSONB,
    actor_id   INTEGER,                -- _auth.id; no FK, so history outlives the account
    channel    TEXT,                   -- web | api | mcp | cron; NULL when nobody was set
    token_id   INTEGER,                -- _api_tokens.id when an API token acted
    txid       BIGINT NOT NULL DEFAULT txid_current(),
    at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_history_row   ON _history (table_name, row_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_history_actor ON _history (actor_id, id DESC);

CREATE OR REPLACE FUNCTION _spwa_history() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    skip text[] := coalesce(TG_ARGV, '{}');
    o jsonb;
    n jsonb;
    rid text;
BEGIN
    IF TG_OP <> 'INSERT' THEN o := to_jsonb(OLD); rid := o ->> 'id'; o := o - skip; END IF;
    IF TG_OP <> 'DELETE' THEN n := to_jsonb(NEW); rid := n ->> 'id'; n := n - skip; END IF;
    IF TG_OP = 'UPDATE' THEN
        SELECT jsonb_object_agg(d.key, d.value), jsonb_object_agg(d.key, n -> d.key)
          INTO o, n
          FROM jsonb_each(o) d
         WHERE n -> d.key IS DISTINCT FROM d.value;
        IF o IS NULL THEN RETURN NULL; END IF;  -- nothing we keep changed
    END IF;
    INSERT INTO _history (table_name, row_id, op, old, new, actor_id, channel, token_id)
    VALUES (TG_TABLE_NAME, rid, lower(TG_OP), o, n,
            nullif(current_setting('spwa.actor_id', true), '')::integer,
            nullif(current_setting('spwa.channel', true), ''),
            nullif(current_setting('spwa.token_id', true), '')::integer);
    RETURN NULL;
END $$;

CREATE OR REPLACE FUNCTION spwa_track(tbl regclass, ignore text[] DEFAULT '{}') RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format('DROP TRIGGER IF EXISTS _spwa_history ON %s', tbl);
    EXECUTE format(
        'CREATE TRIGGER _spwa_history AFTER INSERT OR UPDATE OR DELETE ON %s '
        'FOR EACH ROW EXECUTE FUNCTION _spwa_history(%s)',
        tbl, coalesce((SELECT string_agg(quote_literal(c), ', ') FROM unnest(ignore) c), ''));
END $$;

CREATE OR REPLACE FUNCTION spwa_untrack(tbl regclass) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    EXECUTE format('DROP TRIGGER IF EXISTS _spwa_history ON %s', tbl);
END $$;

-- Access changes are worth a trail of their own.
SELECT spwa_track('_workspace_members');
