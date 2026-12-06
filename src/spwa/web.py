"""spwa.web — small FastAPI helpers that keep synchronous db work off the event loop.

spwa's db access is synchronous SQLAlchemy. Inside an `async def` route it runs
on the event loop and stalls every other request until the query returns.
Routes that touch the db should be plain `def`, which FastAPI runs in its
thread pool.

    from spwa import web

    @app.post("/things")
    def make_thing(body: dict | None = Depends(web.json_body),
                   db: Connection = Depends(get_db)):
        if body is None:
            return JSONResponse({"error": "POST with JSON body required"}, status_code=400)
        ...

    # at the end of main.py, once every router is included:
    web.warn_async_db_routes(app, get_db)
"""
from __future__ import annotations

import inspect
import logging

from fastapi import Request
from fastapi.routing import APIRoute

log = logging.getLogger("spwa.web")


async def json_body(request: Request) -> dict | None:
    """The request's JSON object, or None if the body is missing, malformed or
    not an object. It's an async dependency, so a plain `def` route can read the
    body without itself being async."""
    try:
        body = await request.json()
    except Exception:
        return None
    return body if isinstance(body, dict) else None


def _routes(routes):
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        inner = getattr(route, "original_router", None)  # newer FastAPI keeps included routers whole
        if inner is not None:
            yield from _routes(inner.routes)


def _uses(dependant, dep) -> bool:
    return any(d.call is dep or _uses(d, dep) for d in dependant.dependencies)


def async_db_routes(app, get_db) -> list[APIRoute]:
    """Routes whose endpoint is `async def` and that depend on get_db, directly
    or through another dependency such as get_current_user."""
    return [r for r in _routes(app.routes)
            if inspect.iscoroutinefunction(r.endpoint) and _uses(r.dependant, get_db)]


def warn_async_db_routes(app, get_db) -> list[APIRoute]:
    """Log a warning for each route async_db_routes finds, and return them."""
    found = async_db_routes(app, get_db)
    for r in found:
        log.warning(
            "%s %s (%s.%s) is async def but uses the db: its queries block the event "
            "loop and every other request. Make it a plain def.",
            ",".join(sorted(r.methods or ())), r.path,
            r.endpoint.__module__, r.endpoint.__qualname__,
        )
    return found
