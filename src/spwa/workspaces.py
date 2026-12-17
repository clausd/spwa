"""spwa.workspaces — who may touch which resources, and on whose behalf.

The model, kept small on purpose:

- A resource belongs to a workspace: the app's table carries a workspace_id.
- A member holds one role per workspace: owner > editor > viewer.
  viewer reads, editor also writes, owner also manages members and deletes.
- Every user can have one personal workspace (personal(db, user_id)), made on
  first use and never shared — single-user apps need nothing else.
- An API token always acts as its user and can only be narrower: a token made
  for one workspace sees no other, a read token is a viewer everywhere, and no
  token is ever more than an editor. Who has access, and deleting things, is
  for a signed-in person (as with spwa.tokens and make_require_session).

No per-resource ACLs: when something needs a different audience, it goes in a
different workspace.

In app code:

    from spwa import workspaces

    @app.put("/lists/{list_id}")
    def rename(list_id: int, body=Depends(web.json_body),
               user=Depends(get_current_user), db=Depends(get_db)):
        row = spwa.db.get_row(db, "lists", {"id": list_id})
        workspaces.require(db, user, row and row["workspace_id"], "editor")   # 404 / 403
        ...

    @app.get("/lists")
    def lists(user=Depends(get_current_user), db=Depends(get_db)):
        ids = workspaces.ids(db, user)                     # where this user/token may read
        ...  WHERE workspace_id = ANY(:ids)   (Postgres)

require raises HTTPException; inside an MCP tool its message reaches the agent.

Router:
    from spwa import workspaces
    app.include_router(workspaces.router(get_db))

    GET    /workspaces                          → [{id, name, role, personal}]
    POST   /workspaces {name}                   → {id, name, role: "owner", personal: false}  (201)
    PATCH  /workspaces/{id} {name}              → {ok: 1}            owner
    DELETE /workspaces/{id}                     → {ok: 1}            owner
    GET    /workspaces/{id}/members             → [{user_id, username, email, role}]   any member
    POST   /workspaces/{id}/members {email, role}           → {ok: 1}  (201)  owner
    PATCH  /workspaces/{id}/members/{user_id} {role}        → {ok: 1}         owner
    DELETE /workspaces/{id}/members/{user_id}               → {ok: 1}         owner, or yourself

Everything but the two GETs needs a session: an API token cannot grant access
to anyone, so a leaked one cannot let its holder in. A workspace always keeps
at least one owner. Members are added by the email of an existing account;
there are no invitations yet.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.engine import Connection

from spwa.auth import make_get_current_user, make_require_session, normalize_email
from spwa.web import json_body

ROLES = ("viewer", "editor", "owner")
RANK = {r: i for i, r in enumerate(ROLES, start=1)}
TOKEN_MAX_ROLE = "editor"
PERSONAL_NAME = "Personal"


class LastOwner(ValueError):
    """Raised when a change would leave a workspace with no owner."""


def _lesser(a: str, b: str) -> str:
    return a if RANK[a] <= RANK[b] else b


# ── Roles ─────────────────────────────────────────────────────────────────────

def member_role(conn: Connection, workspace_id: int, user_id: int) -> str | None:
    """The role user_id holds in workspace_id, ignoring how they authenticated."""
    return conn.execute(
        text("SELECT role FROM _workspace_members WHERE workspace_id = :ws AND user_id = :uid"),
        {"ws": workspace_id, "uid": user_id},
    ).scalar()


def _as_token(user: dict, workspace_id: int, role: str | None) -> str | None:
    """Narrow a member's role to what the request's credential allows."""
    tok = user.get("_token") or {}
    if role is None or tok.get("kind") != "api_token":
        return role
    if tok.get("workspace_id") not in (None, workspace_id):
        return None
    return _lesser(role, TOKEN_MAX_ROLE if tok.get("scope") == "write" else "viewer")


def role(conn: Connection, user: dict, workspace_id: int | None) -> str | None:
    """The role this request acts with in workspace_id: the member's role, cut
    down by the token if one is in use. None means no access at all."""
    if workspace_id is None:
        return None
    return _as_token(user, workspace_id, member_role(conn, workspace_id, user["id"]))


def can(conn: Connection, user: dict, workspace_id: int | None, need: str = "editor") -> bool:
    found = role(conn, user, workspace_id)
    return found is not None and RANK[found] >= RANK[need]


def require(conn: Connection, user: dict, workspace_id: int | None, need: str = "editor") -> str:
    """Return the request's role in workspace_id, or raise: 404 when it has no
    access (so a stranger can't probe which workspaces exist), 403 when its
    role is too low. Pass None for a resource that wasn't found: that's a 404 too."""
    if need not in RANK:
        raise ValueError(f"need must be one of {', '.join(ROLES)}")
    found = role(conn, user, workspace_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Not found")
    if RANK[found] < RANK[need]:
        member = member_role(conn, workspace_id, user["id"])
        if member and RANK[member] >= RANK[need]:
            raise HTTPException(status_code=403,
                                detail=f"This API token can act as {found} at most; {need} needed")
        raise HTTPException(status_code=403, detail=f"Needs {need} access; you are a {found}")
    return found


def ids(conn: Connection, user: dict, need: str = "viewer") -> list[int]:
    """The workspaces where this request has at least `need`, for list queries."""
    rows = conn.execute(
        text("SELECT workspace_id, role FROM _workspace_members WHERE user_id = :uid"),
        {"uid": user["id"]},
    ).all()
    out = []
    for ws, r in rows:
        r = _as_token(user, ws, r)
        if r is not None and RANK[r] >= RANK[need]:
            out.append(ws)
    return sorted(out)


def list_for(conn: Connection, user: dict) -> list[dict]:
    """The workspaces this request can see, with its role in each."""
    rows = conn.execute(
        text("""
            SELECT w.id, w.name, w.personal_for, m.role
            FROM   _workspace_members m
            JOIN   _workspaces w ON w.id = m.workspace_id
            WHERE  m.user_id = :uid
            ORDER  BY w.personal_for IS NULL, w.name, w.id
        """),
        {"uid": user["id"]},
    ).mappings().all()
    out = []
    for r in rows:
        acting = _as_token(user, r["id"], r["role"])
        if acting is not None:
            out.append({"id": r["id"], "name": r["name"], "role": acting,
                        "personal": r["personal_for"] is not None})
    return out


# ── Changing workspaces ──────────────────────────────────────────────────────

def _insert_ignore(conn: Connection, table_and_values: str, params: dict, conflict: str) -> None:
    if conn.dialect.name == "postgresql":
        conn.execute(text(f"INSERT INTO {table_and_values} ON CONFLICT ({conflict}) DO NOTHING"), params)
    else:
        conn.execute(text(f"INSERT IGNORE INTO {table_and_values}"), params)


def create(conn: Connection, user_id: int, name: str) -> int:
    """A new workspace with user_id as its owner; returns its id."""
    name = (name or "").strip()
    if not name:
        raise ValueError("A workspace needs a name")
    if conn.dialect.name == "postgresql":
        ws = conn.execute(text("INSERT INTO _workspaces (name) VALUES (:n) RETURNING id"),
                          {"n": name[:255]}).scalar()
    else:
        ws = conn.execute(text("INSERT INTO _workspaces (name) VALUES (:n)"), {"n": name[:255]}).lastrowid
    conn.execute(text("INSERT INTO _workspace_members (workspace_id, user_id, role) "
                      "VALUES (:ws, :uid, 'owner')"), {"ws": ws, "uid": user_id})
    return ws


def personal(conn: Connection, user_id: int) -> int:
    """The user's personal workspace, made on first call. Safe to race."""
    _insert_ignore(conn, "_workspaces (name, personal_for) VALUES (:n, :uid)",
                   {"n": PERSONAL_NAME, "uid": user_id}, "personal_for")
    ws = conn.execute(text("SELECT id FROM _workspaces WHERE personal_for = :uid"),
                      {"uid": user_id}).scalar()
    _insert_ignore(conn, "_workspace_members (workspace_id, user_id, role) VALUES (:ws, :uid, 'owner')",
                   {"ws": ws, "uid": user_id}, "workspace_id, user_id")
    return ws


def is_personal(conn: Connection, workspace_id: int) -> bool:
    return conn.execute(text("SELECT personal_for FROM _workspaces WHERE id = :ws"),
                        {"ws": workspace_id}).scalar() is not None


def members(conn: Connection, workspace_id: int) -> list[dict]:
    rows = conn.execute(
        text("""
            SELECT m.user_id, u.username, u.email, m.role
            FROM   _workspace_members m
            JOIN   _auth u ON u.id = m.user_id
            WHERE  m.workspace_id = :ws
            ORDER  BY m.created_at, m.user_id
        """),
        {"ws": workspace_id},
    ).mappings().all()
    return [dict(r) for r in rows]


def _check_keeps_owner(conn: Connection, workspace_id: int, user_id: int) -> None:
    if member_role(conn, workspace_id, user_id) != "owner":
        return
    owners = conn.execute(
        text("SELECT COUNT(*) FROM _workspace_members WHERE workspace_id = :ws AND role = 'owner'"),
        {"ws": workspace_id},
    ).scalar()
    if owners <= 1:
        raise LastOwner("A workspace needs an owner; make someone else owner first")


def add_member(conn: Connection, workspace_id: int, user_id: int, role: str) -> bool:
    """Add user_id with role; False if they're already a member."""
    if role not in RANK:
        raise ValueError(f"role must be one of {', '.join(ROLES)}")
    if member_role(conn, workspace_id, user_id) is not None:
        return False
    conn.execute(text("INSERT INTO _workspace_members (workspace_id, user_id, role) "
                      "VALUES (:ws, :uid, :role)"), {"ws": workspace_id, "uid": user_id, "role": role})
    return True


def set_role(conn: Connection, workspace_id: int, user_id: int, role: str) -> bool:
    """Change a member's role; False if they aren't a member. Raises LastOwner."""
    if role not in RANK:
        raise ValueError(f"role must be one of {', '.join(ROLES)}")
    if role != "owner":
        _check_keeps_owner(conn, workspace_id, user_id)
    return conn.execute(
        text("UPDATE _workspace_members SET role = :role WHERE workspace_id = :ws AND user_id = :uid"),
        {"ws": workspace_id, "uid": user_id, "role": role},
    ).rowcount == 1


def remove_member(conn: Connection, workspace_id: int, user_id: int) -> bool:
    """Remove a member; False if they weren't one. Raises LastOwner."""
    _check_keeps_owner(conn, workspace_id, user_id)
    return conn.execute(
        text("DELETE FROM _workspace_members WHERE workspace_id = :ws AND user_id = :uid"),
        {"ws": workspace_id, "uid": user_id},
    ).rowcount == 1


# ── Router ────────────────────────────────────────────────────────────────────

def router(get_db) -> APIRouter:
    r = APIRouter(tags=["workspaces"])
    get_user = make_get_current_user(get_db)
    session_user = make_require_session(get_user)

    def _err(msg: str, status: int = 400) -> JSONResponse:
        return JSONResponse({"error": msg}, status_code=status)

    def _role_arg(body: dict) -> str | None:
        value = body.get("role")
        return value if value in RANK else None

    @r.get("/workspaces")
    def list_workspaces(user: dict = Depends(get_user), db: Connection = Depends(get_db)):
        return list_for(db, user)

    @r.post("/workspaces", status_code=201)
    def create_workspace(body: dict | None = Depends(json_body),
                         user: dict = Depends(session_user), db: Connection = Depends(get_db)):
        name = ((body or {}).get("name") or "").strip()
        if not name:
            return _err("name is required")
        ws = create(db, user["id"], name)
        return JSONResponse({"id": ws, "name": name[:255], "role": "owner", "personal": False},
                            status_code=201)

    @r.patch("/workspaces/{workspace_id}")
    def rename_workspace(workspace_id: int, body: dict | None = Depends(json_body),
                         user: dict = Depends(session_user), db: Connection = Depends(get_db)):
        require(db, user, workspace_id, "owner")
        name = ((body or {}).get("name") or "").strip()
        if not name:
            return _err("name is required")
        db.execute(text("UPDATE _workspaces SET name = :n WHERE id = :ws"),
                   {"n": name[:255], "ws": workspace_id})
        return {"ok": 1}

    @r.delete("/workspaces/{workspace_id}")
    def delete_workspace(workspace_id: int,
                         user: dict = Depends(session_user), db: Connection = Depends(get_db)):
        require(db, user, workspace_id, "owner")
        if is_personal(db, workspace_id):
            return _err("A personal workspace can't be deleted", 409)
        db.execute(text("DELETE FROM _workspaces WHERE id = :ws"), {"ws": workspace_id})
        return {"ok": 1}

    @r.get("/workspaces/{workspace_id}/members")
    def list_members(workspace_id: int,
                     user: dict = Depends(get_user), db: Connection = Depends(get_db)):
        require(db, user, workspace_id, "viewer")
        return members(db, workspace_id)

    @r.post("/workspaces/{workspace_id}/members", status_code=201)
    def add(workspace_id: int, body: dict | None = Depends(json_body),
            user: dict = Depends(session_user), db: Connection = Depends(get_db)):
        require(db, user, workspace_id, "owner")
        body = body or {}
        role_ = _role_arg(body)
        if role_ is None:
            return _err(f"role must be one of {', '.join(ROLES)}")
        if is_personal(db, workspace_id):
            return _err("A personal workspace isn't shared; create a workspace for that", 409)
        uid = db.execute(text("SELECT id FROM _auth WHERE email = :e"),
                         {"e": normalize_email(body.get("email") or "")}).scalar()
        if uid is None:
            return _err("No account with that email; they need to sign up first", 404)
        if not add_member(db, workspace_id, uid, role_):
            return _err("Already a member; change their role instead", 409)
        return JSONResponse({"ok": 1}, status_code=201)

    @r.patch("/workspaces/{workspace_id}/members/{user_id}")
    def change_role(workspace_id: int, user_id: int, body: dict | None = Depends(json_body),
                    user: dict = Depends(session_user), db: Connection = Depends(get_db)):
        require(db, user, workspace_id, "owner")
        role_ = _role_arg(body or {})
        if role_ is None:
            return _err(f"role must be one of {', '.join(ROLES)}")
        try:
            changed = set_role(db, workspace_id, user_id, role_)
        except LastOwner as e:
            return _err(str(e), 409)
        return {"ok": 1} if changed else _err("Not a member", 404)

    @r.delete("/workspaces/{workspace_id}/members/{user_id}")
    def remove(workspace_id: int, user_id: int,
               user: dict = Depends(session_user), db: Connection = Depends(get_db)):
        require(db, user, workspace_id, "viewer" if user_id == user["id"] else "owner")
        try:
            removed = remove_member(db, workspace_id, user_id)
        except LastOwner as e:
            return _err(str(e), 409)
        return {"ok": 1} if removed else _err("Not a member", 404)

    return r
