"""Installable web app: manifest, service worker and icons are served, and reachable without a session."""
import json
import struct

from movienight.app import STATIC_DIR
from test_auth import make
from test_auth_plex import make as make_plex

ICONS = {  # served path -> pixel size; the manifest must list the first three
    "/static/icons/icon-192.png": 192,
    "/static/icons/icon-512.png": 512,
    "/static/icons/icon-512-maskable.png": 512,
    "/static/icons/apple-touch-icon.png": 180,
    "/apple-touch-icon.png": 180,               # iOS asks for these two at the root
    "/apple-touch-icon-precomposed.png": 180,
}


def png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", data[16:24])


def test_manifest_is_valid_and_lists_existing_icons(client):
    r = client.get("/manifest.webmanifest")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/manifest+json")
    m = json.loads(r.text)
    assert m["name"] and m["short_name"] and m["start_url"] == "/" and m["scope"] == "/"
    assert m["display"] == "standalone"
    assert m["background_color"] == m["theme_color"] == "#1b1530"   # same ink as the CSS and index.html
    purposes = {(i["src"], i["purpose"]) for i in m["icons"]}
    assert {("/static/icons/icon-192.png", "any"), ("/static/icons/icon-512.png", "any"),
            ("/static/icons/icon-512-maskable.png", "maskable")} <= purposes
    for icon in m["icons"]:
        assert icon["type"] == "image/png"
        assert (STATIC_DIR / icon["src"].removeprefix("/static/")).is_file()
        w, h = (int(x) for x in icon["sizes"].split("x"))
        assert (w, h) == png_size((STATIC_DIR / icon["src"].removeprefix("/static/")).read_bytes())


def test_icons_are_png_of_the_declared_size(client):
    for path, size in ICONS.items():
        r = client.get(path)
        assert r.status_code == 200, path
        assert r.headers["content-type"] == "image/png", path
        assert png_size(r.content) == (size, size), path


def test_service_worker_is_served_at_root(client):
    r = client.get("/sw.js")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/javascript")
    assert r.headers["cache-control"] == "no-cache"
    assert "addEventListener('fetch'" not in r.text and "caches." not in r.text   # no fetch handler, no Cache API


def test_index_links_the_app_files(client):
    html = client.get("/").text
    assert '<link rel="manifest" href="/manifest.webmanifest">' in html
    assert 'rel="apple-touch-icon" sizes="180x180" href="/static/icons/apple-touch-icon.png"' in html
    assert 'name="theme-color" content="#1b1530"' in html
    assert 'name="apple-mobile-web-app-capable" content="yes"' in html
    assert "navigator.serviceWorker.register('/sw.js')" in (STATIC_DIR / "js" / "main.js").read_text()


def test_install_files_answer_without_a_session(tmp_path):
    client, _ = make(tmp_path)
    with client:
        assert client.get("/").status_code == 303                # the app itself still needs a sign-in
        for path in ("/manifest.webmanifest", "/sw.js", *ICONS):
            r = client.get(path)
            assert r.status_code == 200, path


def test_sign_in_pages_link_the_app_icon_and_manifest(tmp_path):
    """Added to the home screen from the sign-in page, iOS showed a plain letter instead of the icon."""
    client, *_ = make_plex(tmp_path)
    with client:
        for path in ("/login", "/logged-out", "/login/plex/tv"):
            r = client.get(path)
            assert r.status_code == 200, path
            assert "rel=apple-touch-icon sizes=180x180 href='/static/icons/apple-touch-icon.png'" in r.text, path
            assert "rel=manifest href='/manifest.webmanifest'" in r.text, path
