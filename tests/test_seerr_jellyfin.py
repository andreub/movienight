"""Seerr with Jellyfin: the Quick Connect sign-in to MovieNight also signs the user in to Seerr with the same
approved secret (no second code), best effort. The Plex connect routes do not exist with Jellyfin.
Jellyfin and Seerr are mock transports."""
import asyncio
import json
import logging
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

from movienight import auth, db, seerr
from movienight.app import create_app
from movienight.config import Config

from conftest import no_network
from test_auth_jellyfin import APP, OTHER_ID, QuickConnectJellyfin
from test_jellyfin import USER_ID, jf_cfg

SEERR = "https://seerr.example.test/api/v1"
COOKIE = "s%3Ajf-session.signature"
SECRET = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
JELLYFIN = "https://jf.example.test"


class Fake:
    """Seerr's Quick Connect authenticate route, with a log of calls and a switchable answer."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.auth_answer = (200, {"id": 3, "jellyfinUsername": "viewer", "displayName": "Viewer"}, COOKIE)
        self.auth_bodies: list[dict] = []
        self.initiate_answer = (200, {"code": "123456", "secret": SECRET})
        self.approved = False
        self.check_status = 200
        self.check_secrets: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != "seerr.example.test":
            return no_network(request)
        self.calls.append((request.method, request.url.path))
        path = request.url.path
        if request.method == "POST" and path == "/api/v1/auth/jellyfin/quickconnect/initiate":
            code, body = self.initiate_answer
            return httpx.Response(code, json=body)
        if request.method == "GET" and path == "/api/v1/auth/jellyfin/quickconnect/check":
            self.check_secrets.append(request.url.params["secret"])
            if self.check_status != 200:
                return httpx.Response(self.check_status, json={"message": "nope"})
            return httpx.Response(200, json={"authenticated": self.approved})
        if request.method == "POST" and path == "/api/v1/auth/jellyfin/quickconnect/authenticate":
            self.auth_bodies.append(json.loads(request.content))
            code, body, cookie = self.auth_answer
            headers = {"set-cookie": f"connect.sid={cookie}; Path=/; HttpOnly"} if cookie else {}
            return httpx.Response(code, json=body, headers=headers)
        return httpx.Response(404)


@pytest.fixture
def fake():
    return Fake()


def row(c, user):
    with db.session(c.app.state.cfg.db_path) as conn:
        return conn.execute("SELECT * FROM seerr_sessions WHERE user_id=?", (user,)).fetchone()


def sign_in_app(tmp_path, monkeypatch, seerr_fake, **over):
    """MovieNight with the Jellyfin login and Seerr: the fake Jellyfin of the login tests plus the Seerr fake."""
    monkeypatch.setattr(auth, "CODE_POLL_SECONDS", 0)
    jf = QuickConnectJellyfin()
    seen_tokens: list[set] = []

    def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "seerr.example.test":
            seen_tokens.append(set(jf.tokens))       # Jellyfin's live tokens when Seerr is asked
            return seerr_fake(request)
        return jf(request)

    cfg = jf_cfg(tmp_path, login="jellyfin", public_url=APP, seerr_url=SEERR, **over)
    client = TestClient(create_app(cfg, transport=httpx.MockTransport(route)), base_url=APP, follow_redirects=False)
    return client, jf, seen_tokens


def sign_in(client, jf):
    r = client.post("/login/jellyfin/code", params={"next": "/"})
    assert r.status_code == 200, r.text
    jf.approve()
    r = client.get(f"/login/jellyfin/code/{r.json()['id']}")
    assert r.json()["status"] == "ok", r.text


def test_sign_in_also_connects_seerr(tmp_path, monkeypatch, fake):
    client, jf, seen_tokens = sign_in_app(tmp_path, monkeypatch, fake)
    with client:
        sign_in(client, jf)
        assert fake.auth_bodies == [{"secret": "sec-1"}]          # the login's own secret, no second code
        assert "QC-1" in seen_tokens[0] and jf.logged_out == ["QC-1"]   # asked before the login token is ended
        assert row(client, f"jellyfin:{USER_ID}")["cookie"] == COOKIE
        assert client.get("/api/seerr/status").json()["connected"] is True


def test_sign_in_works_when_seerr_refuses(tmp_path, monkeypatch, fake):
    fake.auth_answer = (403, {"message": "Access denied."}, None)  # the Jellyfin user is not imported in Seerr
    client, jf, _ = sign_in_app(tmp_path, monkeypatch, fake)
    with client:
        sign_in(client, jf)
        assert client.get("/api/me").json()["auth"] is True
        assert client.get("/api/seerr/status").json()["connected"] is False


# ---- the sign-in never depends on Seerr

def never_blocks(client, jf):
    with client:
        sign_in(client, jf)
        assert client.get("/api/me").json()["auth"] is True
        assert client.get("/api/seerr/status").json()["connected"] is False


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout])
def test_sign_in_works_when_seerr_is_unreachable(tmp_path, monkeypatch, failure):
    def down(request):
        raise failure("down", request=request)
    never_blocks(*sign_in_app(tmp_path, monkeypatch, down)[:2])


def test_sign_in_works_when_storing_fails(tmp_path, monkeypatch, fake):
    def locked(self, user, r):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(seerr.Accounts, "_store", locked)
    never_blocks(*sign_in_app(tmp_path, monkeypatch, fake)[:2])


def test_sign_in_works_when_seerr_sets_no_cookie(tmp_path, monkeypatch, fake):
    fake.auth_answer = (200, {"id": 3}, None)
    never_blocks(*sign_in_app(tmp_path, monkeypatch, fake)[:2])


def test_refused_user_never_reaches_seerr(tmp_path, monkeypatch, fake):
    client, jf, _ = sign_in_app(tmp_path, monkeypatch, fake)
    with client:
        r = client.post("/login/jellyfin/code", params={"next": "/"})
        jf.approve((OTHER_ID, "Guest"))
        r = client.get(f"/login/jellyfin/code/{r.json()['id']}")
        assert r.status_code == 403 and r.json()["status"] == "denied"
        assert fake.calls == []


# ---- connecting by hand with a Quick Connect code (any MOVIENIGHT_LOGIN): Setup -> Connect Seerr

@pytest.fixture
def sc(tmp_path, fake):
    cfg = jf_cfg(tmp_path, seerr_url=SEERR, jellyfin_url=JELLYFIN)          # login="none": the user is "local"
    with TestClient(create_app(cfg, transport=httpx.MockTransport(fake)), follow_redirects=False) as c:
        yield c


def start(c):
    r = c.post("/api/seerr/connect")
    assert r.status_code == 200, r.text
    return r.json()


def test_connect_shows_the_code_never_the_secret(sc):
    body = start(sc)
    assert body["code"] == "123456" and body["id"] and body["url"] == JELLYFIN + "/web/#/quickconnect"
    assert SECRET not in json.dumps(body)


def test_pending_then_connected(sc, fake):
    handle = start(sc)["id"]
    assert sc.get(f"/api/seerr/connect/{handle}").json() == {"status": "pending"}
    assert row(sc, "local") is None
    fake.approved = True
    assert sc.get(f"/api/seerr/connect/{handle}").json() == {"status": "connected", "name": "Viewer"}
    assert fake.check_secrets == [SECRET, SECRET] and fake.auth_bodies == [{"secret": SECRET}]
    assert row(sc, "local")["cookie"] == COOKIE
    assert sc.get("/api/seerr/status").json()["connected"] is True
    assert sc.get(f"/api/seerr/connect/{handle}").status_code == 400          # single use


def test_expired_and_unknown_attempts(sc, fake):
    handle = start(sc)["id"]
    fake.check_status = 404
    r = sc.get(f"/api/seerr/connect/{handle}")
    assert r.status_code == 400 and r.json()["code"] == "seerr.attemptExpired"
    r = sc.get("/api/seerr/connect/nope")
    assert r.status_code == 400 and r.json()["code"] == "seerr.badAttempt"


def test_user_not_imported_in_seerr(sc, fake):
    fake.approved = True
    fake.auth_answer = (403, {"message": "Access denied."}, None)
    r = sc.get(f"/api/seerr/connect/{start(sc)['id']}")
    assert r.status_code == 403 and r.json()["code"] == "seerr.notImported"
    assert row(sc, "local") is None


def test_quick_connect_off_in_seerr(sc, fake):
    fake.initiate_answer = (404, {"message": "Failed to initiate quick connect."})
    r = sc.post("/api/seerr/connect")
    assert r.status_code == 502 and r.json()["code"] == "seerr.quickConnectOff"


def test_no_plex_callback_with_jellyfin(sc):
    assert sc.get("/api/seerr/callback", params={"pin": 1}).status_code == 404


def test_attempts_are_per_user_and_expire(sc):
    now = [0.0]
    accounts = seerr.Accounts(sc.app.state.seerr.client, SEERR, sc.app.state.cfg.db_path, clock=lambda: now[0],
                              pin_ttl=60)

    async def run():
        handle, code = await accounts.start_jellyfin("jellyfin:alice")
        assert code == "123456"
        with pytest.raises(seerr.SeerrError) as e:
            await accounts.poll_jellyfin("jellyfin:bob", handle)                # someone else's attempt
        assert e.value.code == "seerr.badAttempt"
        assert await accounts.poll_jellyfin("jellyfin:alice", handle) is None   # still alice's, still pending
        newer, _ = await accounts.start_jellyfin("jellyfin:alice")             # a new code replaces the older one
        with pytest.raises(seerr.SeerrError):
            await accounts.poll_jellyfin("jellyfin:alice", handle)
        now[0] = 61
        with pytest.raises(seerr.SeerrError) as e:
            await accounts.poll_jellyfin("jellyfin:alice", newer)
        assert e.value.code == "seerr.attemptExpired"

    asyncio.run(run())


def test_two_polls_sign_in_once(sc, fake):
    fake.approved = True

    async def run():
        accounts = sc.app.state.seerr
        handle, _ = await accounts.start_jellyfin("local")
        send = accounts._seerr

        async def yielding(*a, **kw):                  # a real network call suspends: let the other poll run
            await asyncio.sleep(0)
            return await send(*a, **kw)

        accounts._seerr = yielding
        return await asyncio.gather(accounts.poll_jellyfin("local", handle), accounts.poll_jellyfin("local", handle))

    got = sc.portal.call(run)
    assert sorted(g or "" for g in got) == ["", "Viewer"]
    assert fake.auth_bodies == [{"secret": SECRET}]


def test_a_failing_check_keeps_the_attempt(sc, fake):
    handle = start(sc)["id"]
    fake.check_status = 500
    r = sc.get(f"/api/seerr/connect/{handle}")
    assert r.status_code == 502 and r.json()["code"] == "seerr.error"
    fake.check_status, fake.approved = 200, True
    assert sc.get(f"/api/seerr/connect/{handle}").json()["status"] == "connected"


def test_plex_has_no_jellyfin_poll(tmp_path):
    def route(request: httpx.Request) -> httpx.Response:
        if request.url.host == "plex.tv" and request.method == "POST":
            return httpx.Response(200, json={"id": 1, "code": "ABCD"})
        return no_network(request)

    cfg = Config(data_dir=tmp_path / "data", letterboxd_dir=tmp_path / "nolb", sync_on_start=False,
                 seerr_url=SEERR, media_server="plex", login="none")
    with TestClient(create_app(cfg, transport=httpx.MockTransport(route)), follow_redirects=False) as c:
        assert c.get("/api/seerr/connect/x").status_code == 404
        r = c.post("/api/seerr/connect")
        assert r.status_code == 200 and r.json()["url"].startswith("https://app.plex.tv/")


def test_the_secret_is_never_logged(sc, fake, caplog):
    caplog.set_level(logging.DEBUG)
    handle = start(sc)["id"]
    sc.get(f"/api/seerr/connect/{handle}")
    fake.approved = True
    assert sc.get(f"/api/seerr/connect/{handle}").json()["status"] == "connected"
    assert caplog.records and all(SECRET not in r.getMessage() for r in caplog.records)


# ---- transient failures keep the attempt; other failures end it

def run_poll(sc, fn):
    async def go():
        return await fn(sc.app.state.seerr)
    return sc.portal.call(go)


@pytest.mark.parametrize("status", [500, 502])
def test_poll_retries_after_a_server_error(sc, fake, status):
    fake.approved = True
    handle = start(sc)["id"]
    fake.auth_answer, ok = (status, {"message": "boom"}, None), fake.auth_answer
    r = sc.get(f"/api/seerr/connect/{handle}")
    assert r.status_code == 502 and r.json()["code"] == "seerr.error"
    fake.auth_answer = ok
    assert sc.get(f"/api/seerr/connect/{handle}").json() == {"status": "connected", "name": "Viewer"}


def test_poll_retries_after_a_timeout(sc, fake):
    fake.approved = True
    handle = start(sc)["id"]
    calls = []

    def slow(request):
        if request.url.path.endswith("/authenticate") and not calls:
            calls.append(1)
            raise httpx.ReadTimeout("slow", request=request)
        return fake(request)

    sc.app.state.seerr.client._transport = httpx.MockTransport(slow)
    r = sc.get(f"/api/seerr/connect/{handle}")
    assert r.status_code == 504 and r.json()["code"] == "seerr.timeout"
    assert sc.get(f"/api/seerr/connect/{handle}").json() == {"status": "connected", "name": "Viewer"}


def test_poll_drops_the_attempt_when_not_imported(sc, fake):
    fake.approved = True
    handle = start(sc)["id"]
    fake.auth_answer = (403, {"message": "Access denied."}, None)
    assert sc.get(f"/api/seerr/connect/{handle}").json()["code"] == "seerr.notImported"
    r = sc.get(f"/api/seerr/connect/{handle}")
    assert r.status_code == 400 and r.json()["code"] == "seerr.badAttempt"


def test_poll_does_not_revive_an_attempt_replaced_meanwhile(sc, fake):
    fake.approved = True

    async def run(accounts):
        old, _ = await accounts.start_jellyfin("local")
        send = accounts._seerr

        async def failing(method, path, **kw):
            if path.endswith("/authenticate"):
                await accounts.start_jellyfin("local")          # the user began a new attempt meanwhile
                return httpx.Response(500, json={})
            return await send(method, path, **kw)

        accounts._seerr = failing
        with pytest.raises(seerr.SeerrError) as e:
            await accounts.poll_jellyfin("local", old)
        return e.value.code, old, dict(accounts.qc)

    code, old, qc = run_poll(sc, run)
    assert code == "seerr.error" and old not in qc and len(qc) == 1


def test_start_with_seerr_failing_or_quick_connect_off(sc, fake):
    fake.initiate_answer = (500, {"message": "x"})
    r = sc.post("/api/seerr/connect")
    assert r.status_code == 502 and r.json()["code"] == "seerr.error"
    fake.initiate_answer = (404, {"message": "x"})
    r = sc.post("/api/seerr/connect")
    assert r.status_code == 502 and r.json()["code"] == "seerr.quickConnectOff"


def test_slow_seerr_does_not_delay_the_sign_in(tmp_path, monkeypatch, fake):
    import movienight.app as app_mod
    monkeypatch.setattr(app_mod, "SEERR_AT_SIGN_IN_TIMEOUT", 0.05)

    async def hang(request):
        await asyncio.sleep(5)
        return fake(request)

    client, jf, _ = sign_in_app(tmp_path, monkeypatch, hang)
    with client:
        sign_in(client, jf)
        assert client.get("/api/me").json()["auth"] is True
        assert client.get("/api/seerr/status").json()["connected"] is False
