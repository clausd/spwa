-- spwa framework tables (PostgreSQL)
-- Applied by `spwa deploy` before app-owned migrations run.

CREATE TABLE IF NOT EXISTS _auth (
    id             SERIAL PRIMARY KEY,
    username       TEXT UNIQUE NOT NULL,
    password_salt  TEXT NOT NULL,
    password_hash  TEXT NOT NULL,
    access_rules   TEXT NOT NULL DEFAULT '{}',
    email          TEXT UNIQUE,
    email_verified INTEGER NOT NULL DEFAULT 0,
    created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS _sessions (
    id         SERIAL PRIMARY KEY,
    token      TEXT UNIQUE NOT NULL,
    user_id    INTEGER NOT NULL REFERENCES _auth(id) ON DELETE CASCADE,
    expires_at TIMESTAMP NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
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

CREATE TABLE IF NOT EXISTS _login_attempts (
    username     TEXT PRIMARY KEY,
    failed_count INTEGER NOT NULL DEFAULT 0,
    locked_until INTEGER
);

CREATE TABLE IF NOT EXISTS _migrations (
    name       TEXT PRIMARY KEY,
    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
