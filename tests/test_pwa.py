"""spwa.pwa — manifest and service worker are served from the root, uncached."""
import json
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from spwa import pwa  # noqa: E402


def client(**kw):
    app = FastAPI()
    app.include_router(pwa.router("Snack Bar", **kw))
    return TestClient(app)


def test_manifest_is_installable_shape():
    r = client(short_name="Snack").get("/manifest.webmanifest")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/manifest+json")
    m = json.loads(r.text)
    assert m["name"] == "Snack Bar"
    assert m["short_name"] == "Snack"
    assert m["display"] == "standalone"
    assert m["start_url"] == "/"
    sizes = {i["sizes"] for i in m["icons"]}
    assert {"192x192", "512x512"} <= sizes


def test_short_name_defaults_to_name():
    m = client().get("/manifest.webmanifest").json()
    assert m["short_name"] == "Snack Bar"


def test_worker_served_from_root_and_never_stale():
    c = client()
    for path in ("/sw.js", "/manifest.webmanifest"):
        assert c.get(path).headers["cache-control"] == "no-cache"
    r = c.get("/sw.js")
    assert r.headers["content-type"].startswith("text/javascript")
    assert 'const NAME = "Snack Bar";' in r.text


def test_worker_does_not_intercept_fetches():
    """A caching worker would strand users on old unhashed app code."""
    assert "'fetch'" not in client().get("/sw.js").text
