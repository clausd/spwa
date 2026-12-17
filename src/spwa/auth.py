"""
auth.py — Password hashing, token handling, magic links, and login rate limiting.

The default password scheme mirrors CrudApp.pm exactly so that the Perl and
Python backends stay interchangeable: a token minted by Perl is valid on Python
and vice versa.  A stronger scheme is available opt-in — see hash_password().
"""
import hashlib
import os
import re
import time
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.engine import Connection

from spwa import history


# ── Password helpers ──────────────────────────────────────────────────────────

DEFAULT_PASSWORD_ALGO = "sha256"
SUPPORTED_PASSWORD_ALGOS = ("sha256", "argon2id")


def _argon2_hasher():
    """Import argon2-cffi lazily so the base install stays dependency-light."""
    try:
        from argon2 import PasswordHasher
    except ImportError as exc:  # pragma: no cover - depends on install extras
        raise RuntimeError(
            "password_algo 'argon2id' requires the argon2 extra: "
            "pip install 'spwa[argon2]'"
        ) from exc
    return PasswordHasher()


def configured_password_algo() -> str:
    """
    The algorithm used for NEW hashes, from SPWA_IDENTITY_PASSWORD_ALGO.

    Defaults to sha256 so existing apps are unaffected.  Fails loudly rather
    than silently downgrading if an unsupported value is configured.
    """
    algo = (os.environ.get("SPWA_IDENTITY_PASSWORD_ALGO") or DEFAULT_PASSWORD_ALGO).strip()
    if algo not in SUPPORTED_PASSWORD_ALGOS:
        raise RuntimeError(
            f"SPWA_IDENTITY_PASSWORD_ALGO={algo!r} is not supported "
            f"(choose one of {', '.join(SUPPORTED_PASSWORD_ALGOS)})"
        )
    if algo == "argon2id":
        _argon2_hasher()  # surface a missing extra at startup, not at first login
    return algo


def hash_password(salt: str, password: str, algo: str = DEFAULT_PASSWORD_ALGO) -> str:
    """
    Hash a password with the named algorithm.

    'sha256'   → SHA256(salt + password), identical to Perl's
                 sha256_hex($salt . $password).  The salt is meaningful.
    'argon2id' → argon2id; the returned PHC string embeds its own salt, so the
                 `salt` argument is ignored (the _auth.password_salt column is
                 still written, it just isn't used for verification).
    """
    if algo == "argon2id":
        return _argon2_hasher().hash(password)
    return hashlib.sha256((salt + password).encode()).hexdigest()


def verify_password(password: str, user: dict) -> bool:
    """
    Check a password against an _auth row.

    Dispatches on the row's own password_algo — never on the configured one.
    That is what lets a table hold a mix of schemes while users migrate.
    Rows predating the column (missing key, or NULL) are treated as sha256.
    """
    algo = (user.get("password_algo") or DEFAULT_PASSWORD_ALGO) if user else DEFAULT_PASSWORD_ALGO
    stored = (user or {}).get("password_hash") or ""

    if algo == "argon2id":
        hasher = _argon2_hasher()   # outside the try: a missing extra must raise, not read as a bad password
        try:
            return hasher.verify(stored, password)
        except Exception:
            return False            # mismatch, malformed hash, wrong scheme — all just "no"

    salt = (user or {}).get("password_salt") or "0" * 32
    return hashlib.sha256((salt + password).encode()).hexdigest() == stored


def upgrade_password_hash(conn: Connection, user: dict, password: str) -> None:
    """
    Opportunistically re-hash on successful login when the row's algorithm is
    behind the configured one.  The plaintext is in hand at exactly this moment
    and nowhere else, so this is the only place a migration can happen without
    invalidating anyone's password.
    """
    target = configured_password_algo()
    current = (user.get("password_algo") or DEFAULT_PASSWORD_ALGO)
    if current == target:
        return

    salt = generate_salt()
    conn.execute(
        text("""
            UPDATE _auth
            SET    password_salt = :salt, password_hash = :hash, password_algo = :algo
            WHERE  id = :uid
        """),
        {"salt": salt, "hash": hash_password(salt, password, target),
         "algo": target, "uid": user["id"]},
    )


def generate_token() -> str:
    """SHA256(32 random bytes) — identical to Perl's generate_token()."""
    return hashlib.sha256(os.urandom(32)).hexdigest()


def generate_salt() -> str:
    """First 32 hex chars of a token — matches Perl's substr(generate_token, 0, 32)."""
    return generate_token()[:32]


def set_password(conn: Connection, user_id: int, password: str) -> None:
    """Replace a user's password, hashed with the configured algorithm."""
    salt = generate_salt()
    algo = configured_password_algo()
    conn.execute(
        text("""
            UPDATE _auth
            SET    password_salt = :salt, password_hash = :hash, password_algo = :algo
            WHERE  id = :uid
        """),
        {"salt": salt, "hash": hash_password(salt, password, algo), "algo": algo, "uid": user_id},
    )


# ── Sessions ──────────────────────────────────────────────────────────────────

SESSION_TTL = 86400 * 7
SESSION_VIA = ("password", "magic")


def create_session(conn: Connection, dialect, user_id: int, *,
                   via: str = "password", ttl: int = SESSION_TTL) -> tuple[str, int]:
    """Start a session and return (token, expires_unix). via records how the
    user proved who they are: "password" or "magic" (an emailed link)."""
    if via not in SESSION_VIA:
        raise ValueError(f"via must be one of {', '.join(SESSION_VIA)}")
    token = generate_token()
    expires = int(time.time()) + ttl
    conn.execute(
        text(f"""
            INSERT INTO _sessions (token, user_id, expires_at, via)
            VALUES (:token, :user_id, {dialect.from_unixtime(':expires')}, :via)
        """),
        {"token": token, "user_id": user_id, "expires": expires, "via": via},
    )
    return token, expires


def is_recent_magic_session(conn: Connection, dialect, token: str, within: int) -> bool:
    """True if this session came from a magic link less than `within` seconds ago."""
    return conn.execute(
        text(f"""
            SELECT 1 FROM _sessions
            WHERE  token = :t AND via = 'magic'
              AND  created_at > {dialect.from_unixtime(':since')}
        """),
        {"t": token, "since": int(time.time()) - within},
    ).first() is not None


def end_other_sessions(conn: Connection, user_id: int, keep_token: str) -> None:
    """Sign the user out everywhere except the session in hand."""
    conn.execute(
        text("DELETE FROM _sessions WHERE user_id = :uid AND token <> :t"),
        {"uid": user_id, "t": keep_token},
    )


# ── Bearer token extraction ───────────────────────────────────────────────────

def extract_bearer_token(authorization: str | None) -> str | None:
    """Parse 'Bearer <token>' from the Authorization header value."""
    if not authorization:
        return None
    parts = authorization.split()
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1]
    return None


# ── Personal API tokens ──────────────────────────────────────────────────────
# Long-lived tokens for agents and scripts. Unlike session tokens they are
# stored hashed: they live for months and get pasted into config files, so a
# leaked database must not hand them out. The recognisable prefix lets secret
# scanners spot one committed by mistake, and lets get_current_user tell the
# two kinds apart without a second lookup.

API_TOKEN_PREFIX = "spwa_pat_"
API_TOKEN_SCOPES = ("read", "write")
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def hash_api_token(token: str) -> str:
    """SHA-256 of the full token. No salt needed: the token is 256 random bits."""
    return hashlib.sha256(token.encode()).hexdigest()


def api_token_prefix(token: str) -> str:
    """The non-secret leading part shown in token lists, e.g. 'spwa_pat_1a2b3c4d'."""
    return token[:len(API_TOKEN_PREFIX) + 8]


def create_api_token(conn: Connection, dialect, user_id: int, name: str, *,
                     scope: str = "write", ttl: int | None = None,
                     workspace_id: int | None = None) -> tuple[str, int]:
    """
    Mint a token for user_id and return (raw_token, row_id).

    The raw token is not stored anywhere — show it to the user once.
    ttl is in seconds; None means the token never expires. workspace_id
    narrows the token to that one workspace (see spwa.workspaces); the
    caller checks the user is a member.
    """
    name = (name or "").strip()
    if not name:
        raise ValueError("A token needs a name")
    if scope not in API_TOKEN_SCOPES:
        raise ValueError(f"scope must be one of {', '.join(API_TOKEN_SCOPES)}")

    token = API_TOKEN_PREFIX + generate_token()
    expires = dialect.from_unixtime(":exp") if ttl else "NULL"
    conn.execute(
        text(f"""
            INSERT INTO _api_tokens (user_id, name, token_hash, prefix, scope, expires_at, workspace_id)
            VALUES (:uid, :name, :hash, :prefix, :scope, {expires}, :ws)
        """),
        {"uid": user_id, "name": name[:255], "hash": hash_api_token(token),
         "prefix": api_token_prefix(token), "scope": scope, "ws": workspace_id,
         "exp": int(time.time()) + ttl if ttl else None},
    )
    row_id = conn.execute(
        text("SELECT id FROM _api_tokens WHERE token_hash = :h"),
        {"h": hash_api_token(token)},
    ).scalar()
    return token, row_id


def list_api_tokens(conn: Connection, user_id: int) -> list[dict]:
    """A user's tokens, newest first. Never includes the hash."""
    rows = conn.execute(
        text("""
            SELECT id, name, prefix, scope, workspace_id, expires_at, last_used_at, created_at
            FROM   _api_tokens
            WHERE  user_id = :uid
            ORDER  BY created_at DESC, id DESC
        """),
        {"uid": user_id},
    ).mappings().all()
    return [dict(r) for r in rows]


def revoke_api_token(conn: Connection, user_id: int, token_id: int) -> bool:
    """Delete one of the user's tokens. False if it isn't theirs or doesn't exist."""
    result = conn.execute(
        text("DELETE FROM _api_tokens WHERE id = :id AND user_id = :uid"),
        {"id": token_id, "uid": user_id},
    )
    return result.rowcount == 1


def resolve_api_token(conn: Connection, token: str) -> tuple[dict, dict] | None:
    """
    Look up a raw API token. Returns (user_row, token_row) or None if the
    token is unknown or expired. Records last_used_at as a side effect.
    """
    tok = conn.execute(
        text("""
            SELECT id, user_id, scope, workspace_id
            FROM   _api_tokens
            WHERE  token_hash = :h
              AND  (expires_at IS NULL OR expires_at > CURRENT_TIMESTAMP)
        """),
        {"h": hash_api_token(token)},
    ).mappings().first()
    if not tok:
        return None

    user = conn.execute(
        text("SELECT * FROM _auth WHERE id = :uid"), {"uid": tok["user_id"]}
    ).mappings().first()
    if not user:
        return None

    conn.execute(
        text("UPDATE _api_tokens SET last_used_at = CURRENT_TIMESTAMP WHERE id = :id"),
        {"id": tok["id"]},
    )
    return dict(user), dict(tok)


def token_info(tok: dict) -> dict:
    """The "_token" entry a user row carries when an API token resolved it."""
    return {"kind": "api_token", "id": tok["id"], "scope": tok["scope"],
            "workspace_id": tok["workspace_id"]}


# ── Current-user dependency factory ──────────────────────────────────────────

def make_get_current_user(get_db):
    """
    Returns a FastAPI dependency that resolves the bearer token to a user row.
    Raises 401 if no valid token.  Call once at app startup, pass result to Depends().

    Accepts both session tokens (from /login) and personal API tokens
    (spwa_pat_…). The returned row carries a "_token" key saying which:
    {"kind": "session"} or {"kind": "api_token", "id": …, "scope": "read"|"write",
    "workspace_id": … or None}.
    A read-scoped API token is refused (403) on anything but GET/HEAD/OPTIONS,
    so existing routes need no changes to respect it.

    It also attributes the request's writes to the user (spwa.history), so
    tables an app tracks record who changed them and whether by session or token.
    """
    def get_current_user(
        request: Request,
        authorization: Annotated[str | None, Header()] = None,
        db: Connection = Depends(get_db),
    ) -> dict:
        token = extract_bearer_token(authorization)
        if not token:
            raise HTTPException(status_code=401, detail="Unauthorized")

        if token.startswith(API_TOKEN_PREFIX):
            found = resolve_api_token(db, token)
            if not found:
                raise HTTPException(status_code=401, detail="Unauthorized")
            user, tok = found
            if tok["scope"] != "write" and request.method not in SAFE_METHODS:
                raise HTTPException(status_code=403, detail="This API token is read-only")
            user["_token"] = token_info(tok)
            history.set_actor(db, user)
            return user

        row = db.execute(
            text("""
                SELECT u.*
                FROM   _auth u
                JOIN   _sessions s ON s.user_id = u.id
                WHERE  s.token = :token
                  AND  s.expires_at > CURRENT_TIMESTAMP
            """),
            {"token": token},
        ).mappings().first()

        if not row:
            raise HTTPException(status_code=401, detail="Unauthorized")

        user = {**row, "_token": {"kind": "session"}}
        history.set_actor(db, user)
        return user

    return get_current_user


def make_require_session(get_current_user):
    """
    Wrap get_current_user into a dependency that refuses API tokens (403).

    For routes an agent must never reach however its token is scoped:
    deleting an account or a user's content, and managing tokens themselves.
    Deletion is something a person does while signed in, not an API call.
    """
    def require_session(user: dict = Depends(get_current_user)) -> dict:
        if user["_token"]["kind"] != "session":
            raise HTTPException(status_code=403, detail="Sign in to do this; API tokens can't")
        return user

    return require_session


# ── Rate limiting (mirrors Perl _check/_record/_clear_login_failures) ─────────

def check_rate_limit(conn: Connection, username: str) -> str | None:
    """
    Return an error string if the account is locked, or None if login is allowed.
    _login_attempts.locked_until is a Unix timestamp INTEGER — compare with time().
    """
    row = conn.execute(
        text("SELECT failed_count, locked_until FROM _login_attempts WHERE username = :u"),
        {"u": username},
    ).mappings().first()

    if not row or not row["locked_until"]:
        return None

    wait = int(row["locked_until"]) - int(time.time())
    if wait <= 0:
        return None

    if wait >= 3600:
        return f"Too many failed login attempts. Try again in {wait // 3600} hour(s)."
    if wait >= 60:
        return f"Too many failed login attempts. Try again in {wait // 60} minute(s)."
    return f"Too many failed login attempts. Try again in {wait}s."


def record_login_failure(conn: Connection, username: str) -> None:
    """
    Exponential backoff: penalty = 2^(count-1) seconds, capped at 86400.
    Matches Perl's _record_login_failure() exactly.
    """
    row = conn.execute(
        text("SELECT failed_count FROM _login_attempts WHERE username = :u"),
        {"u": username},
    ).mappings().first()

    current = row["failed_count"] if row else 0
    count = current + 1
    penalty = min(2 ** (count - 1), 86400)
    locked_until = int(time.time()) + penalty

    if row:
        conn.execute(
            text("""
                UPDATE _login_attempts
                SET    failed_count = :count, locked_until = :lu
                WHERE  username = :u
            """),
            {"count": count, "lu": locked_until, "u": username},
        )
    else:
        conn.execute(
            text("""
                INSERT INTO _login_attempts (username, failed_count, locked_until)
                VALUES (:u, :count, :lu)
            """),
            {"u": username, "count": count, "lu": locked_until},
        )


def clear_login_failures(conn: Connection, username: str) -> None:
    """Delete the rate-limit record on successful login."""
    conn.execute(
        text("DELETE FROM _login_attempts WHERE username = :u"),
        {"u": username},
    )


# ── Magic links (passwordless sign-in) ───────────────────────────────────────

EMAIL_RE = re.compile(r"\A[^@\s]+@[^@\s]+\.[^@\s]+\Z")


def normalize_email(email: str) -> str:
    """
    Lowercase and trim.  Deliberately does NOT strip gmail dots or +tags —
    that is an application-level anti-abuse policy, not a framework concern.
    """
    return (email or "").strip().lower()


def create_magic_link(conn: Connection, dialect, email: str, *,
                      ttl: int = 900, purpose: str = "login") -> str:
    """
    Mint a single-use sign-in token for an email address.

    Returns the raw token — the caller emails it.  The _auth row need not
    exist yet; consume_magic_link() creates it on first use.
    """
    email = normalize_email(email)
    if not EMAIL_RE.match(email):
        raise ValueError("Invalid email address")

    user = conn.execute(
        text("SELECT id FROM _auth WHERE email = :e"), {"e": email}
    ).mappings().first()

    token = generate_token()
    conn.execute(
        text(f"""
            INSERT INTO _magic_links (token, email, user_id, purpose, expires_at)
            VALUES (:token, :email, :uid, :purpose, {dialect.from_unixtime(':exp')})
        """),
        {"token": token, "email": email,
         "uid": user["id"] if user else None,
         "purpose": purpose, "exp": int(time.time()) + ttl},
    )
    return token


def consume_magic_link(conn: Connection, dialect, token: str,
                       *, purpose: str = "login") -> dict | None:
    """
    Redeem a magic link and return the _auth row, or None if the token is
    unknown, expired, or already used.

    Single-use is enforced by the UPDATE's own WHERE clause rather than a
    read-then-write, so two concurrent redemptions cannot both succeed.
    Creates the account if the email has never been seen, and marks the
    address verified — clicking the link *is* proof of control.
    """
    claimed = conn.execute(
        text(f"""
            UPDATE _magic_links
            SET    consumed_at = {dialect.now()}
            WHERE  token = :token
              AND  purpose = :purpose
              AND  consumed_at IS NULL
              AND  expires_at > {dialect.now()}
        """),
        {"token": token, "purpose": purpose},
    )
    # The WHERE clause is the lock: whichever transaction flips consumed_at
    # first makes the predicate false for everyone else, so rowcount==1 is
    # the single winner. Portable across both dialects, unlike RETURNING.
    if claimed.rowcount != 1:
        return None

    row = conn.execute(
        text("SELECT email, user_id FROM _magic_links WHERE token = :t"),
        {"t": token},
    ).mappings().first()
    email, user_id = row["email"], row["user_id"]

    if user_id is None:
        user_id = _provision_passwordless_user(conn, email)

    conn.execute(
        text("UPDATE _auth SET email_verified = 1 WHERE id = :uid"), {"uid": user_id}
    )
    return dict(
        conn.execute(text("SELECT * FROM _auth WHERE id = :uid"),
                     {"uid": user_id}).mappings().first()
    )


def _provision_passwordless_user(conn: Connection, email: str) -> int:
    """
    Create an _auth row for someone who has only ever used a magic link.

    The password hash is deliberately unusable: a random salt over a random
    secret nobody holds, so /login can never succeed for this account until
    the user actively sets a password.
    """
    username = email
    if conn.execute(text("SELECT id FROM _auth WHERE username = :u"),
                    {"u": username}).first():
        username = f"{email}#{generate_token()[:8]}"

    salt = generate_salt()
    conn.execute(
        text("""
            INSERT INTO _auth
                (username, password_salt, password_hash, password_algo,
                 access_rules, email, email_verified)
            VALUES (:username, :salt, :hash, 'sha256', '{}', :email, 1)
        """),
        {"username": username, "salt": salt,
         "hash": hash_password(salt, generate_token()), "email": email},
    )
    return conn.execute(
        text("SELECT id FROM _auth WHERE email = :e"), {"e": email}
    ).scalar()
