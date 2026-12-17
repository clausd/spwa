-- spwa framework tables (MySQL)
-- Applied by `spwa deploy` before app-owned migrations run.

CREATE TABLE IF NOT EXISTS _auth (
    id             INT AUTO_INCREMENT PRIMARY KEY,
    username       VARCHAR(255) UNIQUE NOT NULL,
    password_salt  TEXT NOT NULL,
    password_hash  TEXT NOT NULL,
    -- Which algorithm produced password_hash. Defaults to the Perl-compatible
    -- scheme so existing rows keep working untouched; verification always
    -- dispatches on this column, never on the configured algorithm.
    password_algo  VARCHAR(32) NOT NULL DEFAULT 'sha256',
    access_rules   TEXT NOT NULL,
    email          VARCHAR(255) UNIQUE,
    email_verified INT NOT NULL DEFAULT 0,
    created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS _sessions (
    id         INT AUTO_INCREMENT PRIMARY KEY,
    token      VARCHAR(255) UNIQUE NOT NULL,
    user_id    INT NOT NULL,
    expires_at TIMESTAMP NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    -- 'password' or 'magic'; see framework-postgres.sql
    via        VARCHAR(16) NOT NULL DEFAULT 'password',
    FOREIGN KEY (user_id) REFERENCES _auth(id) ON DELETE CASCADE,
    INDEX idx_sessions_token (token),
    INDEX idx_sessions_expires (expires_at)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS _email_verifications (
    id         INT AUTO_INCREMENT PRIMARY KEY,
    user_id    INT NOT NULL,
    token      VARCHAR(255) UNIQUE NOT NULL,
    expires_at TIMESTAMP NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES _auth(id) ON DELETE CASCADE,
    INDEX idx_email_verif_token (token),
    INDEX idx_email_verif_user (user_id)
) ENGINE=InnoDB;

-- Single-use, short-lived links for passwordless sign-in. A row may exist
-- before the _auth row does: consuming a link for an unknown email creates
-- the account (see auth.consume_magic_link).
CREATE TABLE IF NOT EXISTS _magic_links (
    token       VARCHAR(255) PRIMARY KEY,
    email       VARCHAR(255) NOT NULL,
    user_id     INT,
    purpose     VARCHAR(32) NOT NULL DEFAULT 'login',
    expires_at  TIMESTAMP NOT NULL,
    consumed_at TIMESTAMP NULL DEFAULT NULL,
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (user_id) REFERENCES _auth(id) ON DELETE CASCADE,
    INDEX idx_magic_email (email, created_at)
) ENGINE=InnoDB;

-- Workspaces and their members; see framework-postgres.sql and spwa.workspaces.
CREATE TABLE IF NOT EXISTS _workspaces (
    id           INT AUTO_INCREMENT PRIMARY KEY,
    name         VARCHAR(255) NOT NULL,
    personal_for INT UNIQUE,
    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (personal_for) REFERENCES _auth(id) ON DELETE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS _workspace_members (
    workspace_id INT NOT NULL,
    user_id      INT NOT NULL,
    role         VARCHAR(16) NOT NULL,
    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (workspace_id, user_id),
    FOREIGN KEY (workspace_id) REFERENCES _workspaces(id) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES _auth(id) ON DELETE CASCADE,
    INDEX idx_workspace_members_user (user_id)
) ENGINE=InnoDB;

-- Long-lived personal API tokens a user hands to an agent or script. Only the
-- SHA-256 of the token is stored; the token itself is shown once, at creation.
-- scope is 'read' (safe HTTP methods only) or 'write' (everything).
CREATE TABLE IF NOT EXISTS _api_tokens (
    id           INT AUTO_INCREMENT PRIMARY KEY,
    user_id      INT NOT NULL,
    name         VARCHAR(255) NOT NULL,
    token_hash   VARCHAR(64) UNIQUE NOT NULL,
    prefix       VARCHAR(32) NOT NULL,
    scope        VARCHAR(16) NOT NULL DEFAULT 'write',
    expires_at   TIMESTAMP NULL DEFAULT NULL,
    last_used_at TIMESTAMP NULL DEFAULT NULL,
    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    -- narrowed to one workspace; NULL = everywhere the user is a member
    workspace_id INT NULL DEFAULT NULL,
    FOREIGN KEY (user_id) REFERENCES _auth(id) ON DELETE CASCADE,
    FOREIGN KEY (workspace_id) REFERENCES _workspaces(id) ON DELETE CASCADE,
    INDEX idx_api_tokens_user (user_id)
) ENGINE=InnoDB;

-- Presence; see framework-postgres.sql and spwa.presence.
CREATE TABLE IF NOT EXISTS _presence (
    room       VARCHAR(128) NOT NULL,
    client_id  VARCHAR(64) NOT NULL,
    user_id    INT NOT NULL,
    state      TEXT NOT NULL,
    seen_at    TIMESTAMP NOT NULL,
    PRIMARY KEY (room, client_id),
    FOREIGN KEY (user_id) REFERENCES _auth(id) ON DELETE CASCADE
) ENGINE=InnoDB;

-- Live documents; see framework-postgres.sql and spwa.docs.
CREATE TABLE IF NOT EXISTS _docs (
    doc_key    VARCHAR(128) PRIMARY KEY,
    version    BIGINT NOT NULL DEFAULT 0,
    doc        LONGTEXT NOT NULL,
    collections TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS _doc_items (
    doc_key  VARCHAR(128) NOT NULL,
    coll     VARCHAR(32) NOT NULL,
    item_id  VARCHAR(128) NOT NULL,
    data     LONGTEXT NOT NULL,
    version  BIGINT NOT NULL,
    PRIMARY KEY (doc_key, coll, item_id),
    FOREIGN KEY (doc_key) REFERENCES _docs(doc_key) ON DELETE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS _doc_ops (
    doc_key   VARCHAR(128) NOT NULL,
    version   BIGINT NOT NULL,
    ops       MEDIUMTEXT NOT NULL,
    undo      MEDIUMTEXT NOT NULL,
    client_id VARCHAR(64),
    op_id     VARCHAR(64),
    actor_id  INT,
    channel   VARCHAR(16),
    token_id  INT,
    at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (doc_key, version),
    UNIQUE KEY idx_doc_ops_op (doc_key, op_id),
    FOREIGN KEY (doc_key) REFERENCES _docs(doc_key) ON DELETE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS _login_attempts (
    username     VARCHAR(255) PRIMARY KEY,
    failed_count INT NOT NULL DEFAULT 0,
    locked_until INT
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS _migrations (
    name       VARCHAR(255) PRIMARY KEY,
    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB;
