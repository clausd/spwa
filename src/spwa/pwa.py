"""spwa.pwa — make an app installable: web app manifest + a root service worker.

Usage:
    from spwa import pwa
    app.include_router(pwa.router(name="My App", short_name="MyApp"))

and in index.html:
    <link rel="manifest" href="/manifest.webmanifest">
    <script>if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js');</script>

Provides:
    GET /manifest.webmanifest
    GET /sw.js

The service worker is served from the site root because a worker's scope is
the directory it is served from — under /static/ it could not see the app.

It deliberately has no fetch handler and caches nothing. spwa apps ship
unhashed files with no build step, so a caching worker is the classic way to
strand users on old code; browsers no longer require a fetch handler for
installability. What it does handle is push and notification clicks, so an
installed app can receive notifications without replacing its worker later.
A push payload is JSON: {"title", "body", "url", "tag"} — all optional.
"""
from __future__ import annotations

import json

from fastapi import APIRouter
from fastapi.responses import Response

DEFAULT_ICONS = (
    {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
    {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
    {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png",
     "purpose": "maskable"},
)

SERVICE_WORKER = """\
// Served by spwa.pwa. No fetch handler on purpose: nothing is cached here.
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));

self.addEventListener('push', (event) => {
    let data = {};
    try { data = event.data ? event.data.json() : {}; }
    catch { data = { body: event.data ? event.data.text() : '' }; }
    event.waitUntil(self.registration.showNotification(data.title || NAME, {
        body: data.body || '',
        tag: data.tag,
        icon: ICON,
        badge: ICON,
        data: { url: data.url || '/' },
    }));
});

self.addEventListener('notificationclick', (event) => {
    event.notification.close();
    const url = new URL(event.notification.data?.url || '/', self.location.origin).href;
    event.waitUntil((async () => {
        const wins = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
        for (const w of wins) {
            if (w.url === url && 'focus' in w) return w.focus();
        }
        if (wins.length && 'navigate' in wins[0]) {
            await wins[0].navigate(url);
            return wins[0].focus();
        }
        return self.clients.openWindow(url);
    })());
});
"""

# Revalidate every time, like app JS under /static (see nginx-site.conf.j2):
# a stale manifest or worker is exactly the "deploy is invisible" bug.
NO_CACHE = {"Cache-Control": "no-cache"}


def router(name: str, *,
           short_name: str | None = None,
           description: str = "",
           start_url: str = "/",
           display: str = "standalone",
           theme_color: str = "#222222",
           background_color: str = "#ffffff",
           icons: list[dict] | tuple[dict, ...] = DEFAULT_ICONS) -> APIRouter:
    """Build a router serving /manifest.webmanifest and /sw.js.

    Icons default to /static/icons/icon-192.png and icon-512.png — put those
    files in the app's static/icons/ (the 512 one doubles as the maskable icon,
    so keep its artwork inside the central 80%)."""
    r = APIRouter(tags=["pwa"])

    manifest = {
        "name": name,
        "short_name": short_name or name,
        "description": description,
        "start_url": start_url,
        "scope": "/",
        "display": display,
        "theme_color": theme_color,
        "background_color": background_color,
        "icons": list(icons),
    }
    manifest_body = json.dumps(manifest, indent=2)

    icon = icons[0]["src"] if icons else ""
    worker_body = (
        f"const NAME = {json.dumps(name)};\nconst ICON = {json.dumps(icon)};\n" + SERVICE_WORKER
    )

    @r.get("/manifest.webmanifest", include_in_schema=False)
    async def web_manifest():
        return Response(manifest_body, media_type="application/manifest+json", headers=NO_CACHE)

    @r.get("/sw.js", include_in_schema=False)
    async def service_worker():
        return Response(worker_body, media_type="text/javascript", headers=NO_CACHE)

    return r
