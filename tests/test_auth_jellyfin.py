"""Sign in with Jellyfin Quick Connect: a fake Jellyfin server behind httpx.MockTransport (no network)."""
import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from test_jellyfin import BASE, PASSWORD, SERVER_ID, USER_ID, FakeJellyfin, jf_cfg

from movienight import auth, db
from movienight.app import create_app
from movienight.config import Config

APP = "https://app.example.test"
OTHER_ID = "u-77"


def device_of(request) -> str:
    for part in request.headers.get("Authorization", "").removeprefix("MediaBrowser ").split(", "):
        k, _, v = part.partition("=")
        if k == "DeviceId":
            return v.strip('"')
    return ""


class QuickConnectJellyfin(FakeJellyfin):
    def __init__(self):
        super().__init__()
        self.enabled = True
        self.legacy_initiate = False     # Jellyfin 10.8: Initiate is a GET
        self.requests: dict[str, dict] = {}   # secret -> {"device", "user"}; user None = not approved yet
        self.logged_out: list[str] = []
        self.qc_devices: list[str] = []
        self.connect_failures: list = []     # served (an int = HTTP status, else raised) before the real answer
        self.sign_in_failures: list = []     # the same, for AuthenticateWithQuickConnect
        self.info_failures: list = []        # the same, for /System/Info/Public
        self.on_items = None                 # called before each /Items answer (a change mid-sync)

    @staticmethod
    def _failure(queue, request):
        f = queue.pop(0)
        if isinstance(f, int):
            return httpx.Response(f)
        raise f("fake failure", request=request) if isinstance(f, type) else f

    def approve(self, user=(USER_ID, "Viewer")):
        for r in self.requests.values():
            r["user"] = user

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if path == "/System/Info/Public" and self.info_failures:
            self.calls.append(request)
            return self._failure(self.info_failures, request)
        if path == "/Items" and self.on_items:
            self.on_items()
        if path == "/QuickConnect/Initiate":
            self.calls.append(request)
            if self.legacy_initiate and method == "POST":
                return httpx.Response(405)
            if not self.enabled:
                return httpx.Response(401)
            assert "Token=" not in request.headers["Authorization"]
            secret = f"sec-{len(self.requests) + 1}"
            self.requests[secret] = {"device": device_of(request), "user": None}
            return httpx.Response(200, json={"Secret": secret, "Code": f"12345{len(self.requests)}",
                                             "DeviceId": device_of(request), "Authenticated": False})
        if path == "/QuickConnect/Connect":
            self.calls.append(request)
            if self.connect_failures:
                return self._failure(self.connect_failures, request)
            r = self.requests.get(request.url.params.get("secret", ""))
            return httpx.Response(200, json={"Authenticated": r["user"] is not None}) if r else httpx.Response(404)
        if path == "/Users/AuthenticateWithQuickConnect" and method == "POST":
            self.calls.append(request)
            if self.sign_in_failures:
                return self._failure(self.sign_in_failures, request)
            r = self.requests.pop(json.loads(request.content).get("Secret", ""), None)
            if not r or r["user"] is None:
                return httpx.Response(400)
            self.qc_devices.append(device_of(request))
            token = f"QC-{len(self.qc_devices)}"
            self.tokens.add(token)
            uid, name = r["user"]
            return httpx.Response(200, json={"AccessToken": token, "ServerId": SERVER_ID,
                                             "User": {"Id": uid, "Name": name, "ServerId": SERVER_ID}})
        if path == "/Sessions/Logout" and method == "POST":
            self.calls.append(request)
            token = self.token_of(request)
            self.tokens.discard(token)
            self.logged_out.append(token)
            return httpx.Response(204)
        return super().__call__(request)


def make(tmp_path, monkeypatch, **over):
    monkeypatch.setattr(auth, "CODE_POLL_SECONDS", 0)
    fake = QuickConnectJellyfin()
    cfg = jf_cfg(tmp_path, **{"login": "jellyfin", "public_url": APP, **over})
    client = TestClient(create_app(cfg, transport=httpx.MockTransport(fake)), base_url=APP, follow_redirects=False)
    return client, fake, cfg


def start_code(client, next_path="/#/browse"):
    r = client.post("/login/jellyfin/code", params={"next": next_path})
    assert r.status_code == 200 and auth.CODE_COOKIE in r.headers["set-cookie"], r.text
    return r.json()


def test_quick_connect_pending_then_ok_sets_the_session(tmp_path, monkeypatch):
    client, fake, cfg = make(tmp_path, monkeypatch)
    with client:
        assert client.get("/api/status").status_code == 401
        page = client.get("/login").text
        assert "Sign in with Jellyfin (Quick Connect)" in page and "Plex" not in page
        code_page = client.get("/login/jellyfin")
        assert code_page.status_code == 200 and f"{BASE}/web/#/quickconnect" in code_page.text
        assert "/login/jellyfin/code" in code_page.text and "/login/plex/code" not in code_page.text

        d = start_code(client)
        assert d["code"] == "123451" and d["expires_at"] > 0 and "sec-" not in json.dumps(d)   # the secret stays here
        r = client.get(f"/login/jellyfin/code/{d['id']}")
        assert r.json() == {"status": "pending"} and "set-cookie" not in r.headers

        fake.approve()
        r = client.get(f"/login/jellyfin/code/{d['id']}")
        assert r.status_code == 200 and r.json() == {"status": "ok", "next": "/#/browse"}
        assert auth.SESSION_COOKIE in r.headers["set-cookie"]
        assert client.get("/api/me").json() == {"auth": True, "name": "Viewer"}
        assert client.get("/api/status").status_code == 200
        assert client.get(f"/login/jellyfin/code/{d['id']}").status_code == 410         # single use

        # its own DeviceId (never the library's, which Jellyfin would sign out), and its token is ended at once
        with db.session(cfg.db_path) as c:
            library_device = db.client_id(c)
        assert fake.qc_devices[0].startswith("movienight-login-") and fake.qc_devices[0] != library_device
        assert fake.logged_out == ["QC-1"] and "QC-1" not in fake.tokens


def test_each_attempt_gets_its_own_device(tmp_path, monkeypatch):
    client, fake, _ = make(tmp_path, monkeypatch)
    with client:
        start_code(client)
        start_code(client)
        devices = [r["device"] for r in fake.requests.values()]
        assert len(set(devices)) == 2


def test_other_jellyfin_users_are_refused(tmp_path, monkeypatch):
    client, fake, _ = make(tmp_path, monkeypatch)
    with client:
        d = start_code(client)
        fake.approve((OTHER_ID, "Guest"))
        r = client.get(f"/login/jellyfin/code/{d['id']}")
        assert r.status_code == 403 and r.json()["status"] == "denied"
        assert auth.SESSION_COOKIE not in r.headers.get("set-cookie", "")
        assert fake.logged_out == ["QC-1"]                   # refused or not, nothing stays signed in
        assert client.get("/api/status").status_code == 401


def test_allowed_users_by_name_or_id(tmp_path, monkeypatch):
    client, fake, _ = make(tmp_path, monkeypatch, jellyfin_allowed_users=f"{OTHER_ID}, Viewer")
    with client:
        for user, name in (((OTHER_ID, "Guest")), ((USER_ID, "VIEWER"))):
            other = TestClient(client.app, base_url=APP, follow_redirects=False)
            d = start_code(other)
            fake.approve((user, name))
            assert other.get(f"/login/jellyfin/code/{d['id']}").json()["status"] == "ok"
            assert other.get("/api/me").json()["name"] == name

        # taken off the list (a restart with another MOVIENIGHT_JELLYFIN_ALLOWED_USERS): the session stops working
        client.app.state.jellyfin_login.allowed = {"viewer"}
        assert other.get("/api/status").status_code == 200   # the last one signed in as VIEWER
        client.app.state.jellyfin_login.allowed = {"someone-else"}
        assert other.get("/api/status").status_code == 401


def test_quick_connect_turned_off(tmp_path, monkeypatch):
    client, fake, _ = make(tmp_path, monkeypatch)
    fake.enabled = False
    with client:
        r = client.post("/login/jellyfin/code")
        assert r.status_code == 403 and "Quick Connect is turned off" in r.json()["detail"]
        r = client.post("/login/jellyfin/code", headers={"Accept-Language": "es-ES"})
        assert "conexión rápida está desactivada" in r.json()["detail"]


def test_jellyfin_10_8_initiates_with_get(tmp_path, monkeypatch):
    client, fake, _ = make(tmp_path, monkeypatch)
    fake.legacy_initiate = True
    with client:
        assert start_code(client)["code"] == "123451"
        assert [m for m, p in fake.paths("/QuickConnect/Initiate")] == ["POST", "GET"]


def test_code_forgotten_by_jellyfin_expires(tmp_path, monkeypatch):
    client, fake, _ = make(tmp_path, monkeypatch)
    with client:
        d = start_code(client)
        fake.requests.clear()
        r = client.get(f"/login/jellyfin/code/{d['id']}")
        assert r.status_code == 410 and r.json()["status"] == "expired"
        assert client.get("/login/jellyfin/code/made-up").status_code == 410


def test_code_cannot_be_polled_by_another_client(tmp_path, monkeypatch):
    client, fake, _ = make(tmp_path, monkeypatch)
    with client:
        d = start_code(client)
        fake.approve()
        other = TestClient(client.app, base_url=APP, follow_redirects=False)
        r = other.get(f"/login/jellyfin/code/{d['id']}")
        assert r.status_code == 403 and auth.SESSION_COOKIE not in r.headers.get("set-cookie", "")
        assert client.get(f"/login/jellyfin/code/{d['id']}").json()["status"] == "ok"


def test_codes_are_rate_limited(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "CODE_STARTS_PER_MINUTE", 2)
    client, _, _ = make(tmp_path, monkeypatch)
    with client:
        start_code(client)
        start_code(client)
        assert client.post("/login/jellyfin/code").status_code == 429


def test_server_unreachable(tmp_path, monkeypatch):
    def down(request):
        raise httpx.ConnectError("down")

    cfg = jf_cfg(tmp_path, login="jellyfin", public_url=APP)
    with TestClient(create_app(cfg, transport=httpx.MockTransport(down)), base_url=APP) as client:
        r = client.post("/login/jellyfin/code")
        assert r.status_code == 502 and "could not be reached" in r.json()["detail"]


def test_config():
    with pytest.raises(ValueError, match="MOVIENIGHT_LOGIN=jellyfin needs"):
        Config(login="jellyfin")
    cfg = Config(media_server="jellyfin", login="jellyfin", jellyfin_url=BASE, jellyfin_user="Viewer",
                 jellyfin_password=PASSWORD)
    assert cfg.login_methods == {"jellyfin"} and cfg.login_required and cfg.jellyfin_login_users == {"viewer"}
    for half in ({"jellyfin_user": "Viewer"}, {"jellyfin_password": PASSWORD}):     # both or neither, as with Plex
        with pytest.raises(ValueError, match="both MOVIENIGHT_JELLYFIN_USER and MOVIENIGHT_JELLYFIN_PASSWORD"):
            Config(media_server="jellyfin", login="jellyfin", jellyfin_url=BASE, **half)
    assert Config(login="plex", jellyfin_user="Viewer").media_server == "plex"         # ignored with Plex
    assert Config(media_server="jellyfin", login="jellyfin").login_methods == set()     # no URL: fails closed (503)
    assert Config(media_server="jellyfin", login="jellyfin").login_required


def test_off_unless_asked(tmp_path, monkeypatch):
    client, _, _ = make(tmp_path, monkeypatch, login="none")
    with client:
        assert client.app.state.jellyfin_login is None
        assert client.get("/login/jellyfin").headers["location"] == "/login"


# --------------------------------------------------------------------------- review fixes (#99)

def test_long_names_stay_signed_in(tmp_path, monkeypatch):
    long_name = "A" * 120
    client, fake, _ = make(tmp_path, monkeypatch, jellyfin_allowed_users=long_name)
    with client:
        d = start_code(client)
        fake.approve((OTHER_ID, long_name))
        assert client.get(f"/login/jellyfin/code/{d['id']}").json()["status"] == "ok"
        assert client.get("/api/status").status_code == 200        # no loop back to /login
        assert client.get("/api/me").json()["name"] == long_name[:auth.NAME_MAX]


@pytest.mark.parametrize("failure", [503, httpx.ConnectTimeout])
def test_a_passing_error_while_waiting_keeps_the_code(tmp_path, monkeypatch, failure):
    client, fake, _ = make(tmp_path, monkeypatch)
    with client:
        d = start_code(client)
        fake.connect_failures = [failure]
        r = client.get(f"/login/jellyfin/code/{d['id']}")
        assert r.status_code == 200 and r.json() == {"status": "pending"}
        fake.approve()
        assert client.get(f"/login/jellyfin/code/{d['id']}").json()["status"] == "ok"


@pytest.mark.parametrize("failure", [502, 503])
def test_an_approval_survives_a_failed_exchange(tmp_path, monkeypatch, failure):
    client, fake, _ = make(tmp_path, monkeypatch)
    with client:
        d = start_code(client)
        fake.approve()
        fake.sign_in_failures = [failure]
        r = client.get(f"/login/jellyfin/code/{d['id']}")
        assert r.status_code == 200 and r.json() == {"status": "pending"}
        r = client.get(f"/login/jellyfin/code/{d['id']}")           # the approval is still there
        assert r.json()["status"] == "ok" and client.get("/api/me").json()["name"] == "Viewer"


def test_a_refused_exchange_ends_the_code(tmp_path, monkeypatch):
    client, fake, _ = make(tmp_path, monkeypatch)
    with client:
        d = start_code(client)
        fake.approve()
        fake.sign_in_failures = [401]
        r = client.get(f"/login/jellyfin/code/{d['id']}")
        assert r.status_code == 403 and r.json()["status"] == "denied"
        assert client.get(f"/login/jellyfin/code/{d['id']}").status_code == 410


def test_quick_connect_turned_off_while_waiting(tmp_path, monkeypatch):
    client, fake, _ = make(tmp_path, monkeypatch)
    with client:
        d = start_code(client)
        fake.connect_failures = [403]
        r = client.get(f"/login/jellyfin/code/{d['id']}")
        assert r.status_code == 403 and "Quick Connect is turned off" in r.json()["detail"]


@pytest.mark.parametrize("base, link", [
    ("https://jf.example.test", True), ("http://192.168.1.20:8096", True), ("http://[fd00::5]:8096", True),
    ("http://jellyfin:8096", False), ("http://localhost:8096", False), ("http://127.0.0.1:8096", False),
])
def test_approve_link_only_for_reachable_hosts(base, link):
    login = auth.JellyfinLogin(base, None, set(), None, owner=str, adopt=None)
    assert (login.approve_url == base + "/web/#/quickconnect") is link


def test_code_page_without_link_for_an_internal_url(tmp_path, monkeypatch):
    client, _, _ = make(tmp_path, monkeypatch)
    with client:
        client.app.state.jellyfin_login.base = "http://jellyfin:8096"
        page = client.get("/login/jellyfin").text
        assert "open Settings › Quick Connect and enter this code" in page and "jellyfin:8096" not in page


@pytest.mark.parametrize("base", ["http://jellyfin:8096", BASE])
def test_public_url_is_the_approve_link(base):
    login = auth.JellyfinLogin(base, None, set(), None, owner=str, adopt=None, public_url="https://media.example.org/")
    assert login.approve_url == "https://media.example.org/web/#/quickconnect"
    assert login.base == base                                  # the API calls still go here


def test_code_page_links_to_the_public_url(tmp_path, monkeypatch):
    client, fake, _ = make(tmp_path, monkeypatch, jellyfin_public_url="https://media.example.org")
    with client:
        page = client.get("/login/jellyfin").text
        assert "https://media.example.org/web/#/quickconnect" in page
        d = start_code(client)
        fake.approve()
        assert client.get(f"/login/jellyfin/code/{d['id']}").json()["status"] == "ok"
        assert {r.url.host for r in fake.calls} == {"jf.example.test"}



@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.ConnectError])
def test_no_answer_during_the_exchange_ends_the_code_with_a_clear_error(tmp_path, monkeypatch, failure):
    client, fake, _ = make(tmp_path, monkeypatch)
    with client:
        d = start_code(client)
        fake.approve()
        fake.sign_in_failures = [failure]
        r = client.get(f"/login/jellyfin/code/{d['id']}")
        assert r.status_code == 403 and r.json()["status"] == "denied"
        assert "new code" in r.json()["detail"] and "expired" not in r.json()["detail"]
        assert client.get(f"/login/jellyfin/code/{d['id']}").status_code == 410


@pytest.mark.parametrize("base", [
    "http://0.0.0.0:8096", "http://host.docker.internal:8096", "http://jf.internal:8096",
    "http://nas.local:8096", "http://jellyfin.media.svc.cluster.local:8096", "http://jellyfin.media.svc:8096",
])
def test_more_internal_hosts_have_no_approve_link(base):
    assert auth.JellyfinLogin(base, None, set(), None, owner=str, adopt=None).approve_url is None


def test_allowed_ids_match_with_or_without_dashes():
    from movienight.config import login_key
    dashed = "3F2504E0-4F89-11D3-9A0C-0305E82C3301"
    plain = "3f2504e04f8911d39a0c0305e82c3301"
    assert login_key(dashed) == plain and login_key("Some-Name") == "some-name"
    cfg = Config(jellyfin_allowed_users=f"{dashed}, Viewer")
    assert cfg.jellyfin_login_users == {plain, "viewer"}
    login = auth.JellyfinLogin(BASE, None, cfg.jellyfin_login_users, None, owner=str, adopt=None)
    assert login.allows(plain, "x") and login.allows(dashed, "x") and login.allows("zz", "viewer")
    assert not login.allows("3f2504e04f8911d39a0c0305e82c3302", "other")


def test_code_page_placeholder_has_six_digits_for_jellyfin(tmp_path, monkeypatch):
    client, _, _ = make(tmp_path, monkeypatch)
    with client:
        assert 'BLANK="······"' in client.get("/login/jellyfin").text


# --------------------------------------------------------------------------- without user and password: Quick Connect connects the library


def make_nocreds(tmp_path, monkeypatch, **over):
    return make(tmp_path, monkeypatch, jellyfin_user="", jellyfin_password="", **over)


def sign_in(client, fake, user):
    d = start_code(client)
    fake.approve(user)
    return client.get(f"/login/jellyfin/code/{d['id']}")


def stored(cfg):
    with db.session(cfg.db_path) as c:
        row = c.execute("SELECT access_token FROM media_servers WHERE id LIKE 'jf:%'").fetchone()
        return row[0] if row else None, db.get_meta(c, "jellyfin_user_id")


def wait_sync(client):
    if client.app.state.sync._task:
        client.portal.call(client.app.state.sync.wait)


def other_client(client):
    return TestClient(client.app, base_url=client.base_url, follow_redirects=False)


def test_first_sign_in_becomes_the_library_account(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch)
    with client:
        r = sign_in(client, fake, (USER_ID, "Viewer"))
        assert r.status_code == 200 and r.json()["status"] == "ok"
        assert client.get("/api/me").json() == {"auth": True, "name": "Viewer"}
        assert fake.logged_out == [] and "QC-1" in fake.tokens
        assert stored(cfg) == ("QC-1", USER_ID)
        wait_sync(client)
        jf = client.get("/api/status").json()["jellyfin"]
        assert jf["connected"] is True and jf["movies"] == 5 and jf["problem_code"] is None


def test_other_user_denied_and_owner_again_is_logged_out(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
        r = sign_in(other_client(client), fake, (OTHER_ID, "Guest"))
        assert r.status_code == 403 and r.json()["status"] == "denied"
        assert fake.logged_out == ["QC-2"]
        r = sign_in(other_client(client), fake, (USER_ID, "Viewer"))
        assert r.status_code == 200 and r.json()["status"] == "ok"
        assert fake.logged_out == ["QC-2", "QC-3"]
        assert stored(cfg) == ("QC-1", USER_ID) and "QC-1" in fake.tokens


def test_stage_without_any_token_asks_to_sign_in(tmp_path, monkeypatch):
    client, _, _ = make_nocreds(tmp_path, monkeypatch)
    with client:
        sync = client.app.state.sync
        with pytest.raises(RuntimeError):
            client.portal.call(sync.stage_jellyfin)
        assert sync.jellyfin_problem_code[0] == "jellyfin.signIn"


def test_rejected_token_is_cleared_until_the_owner_signs_in_again(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
        fake.tokens.discard("QC-1")
        sync = client.app.state.sync
        with pytest.raises(RuntimeError):
            client.portal.call(sync.stage_jellyfin)
        assert sync.jellyfin_problem_code[0] == "jellyfin.signIn"
        assert stored(cfg)[0] == ""
        r = sign_in(other_client(client), fake, (USER_ID, "Viewer"))
        assert r.status_code == 200 and r.json()["status"] == "ok"
        assert stored(cfg) == ("QC-2", USER_ID)
        assert "QC-2" in fake.tokens and "QC-2" not in fake.logged_out


def test_allowed_users_pick_the_library_account(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch, jellyfin_allowed_users=OTHER_ID)
    with client:
        r = sign_in(client, fake, (USER_ID, "Viewer"))
        assert r.status_code == 403 and r.json()["status"] == "denied"
        assert stored(cfg)[0] in (None, "")
        r = sign_in(other_client(client), fake, (OTHER_ID, "Guest"))
        assert r.status_code == 200 and r.json()["status"] == "ok"
        token, owner = stored(cfg)
        assert token == "QC-2" and owner == OTHER_ID and "QC-2" not in fake.logged_out


def test_config_configured_without_password():
    cfg = Config(media_server="jellyfin", login="jellyfin", jellyfin_url=BASE)
    assert cfg.jellyfin_configured is True and cfg.jellyfin_has_password is False
    assert Config(media_server="jellyfin", login="none", jellyfin_url=BASE).jellyfin_configured is True
    assert Config(media_server="jellyfin").jellyfin_configured is False


def test_renew_token_needs_a_password(tmp_path, monkeypatch):
    client, _, _ = make_nocreds(tmp_path, monkeypatch)
    with client:
        assert client.portal.call(client.app.state.sync.renew_jellyfin_token, "srv") is None


def connect_from_settings(client, fake, user=(USER_ID, "Viewer")):
    r = client.post("/api/jellyfin/code")
    assert r.status_code == 200, r.text
    d = r.json()
    assert client.get(f"/api/jellyfin/code/{d['id']}").json() == {"authorized": False}
    fake.approve(user)
    return d, client.get(f"/api/jellyfin/code/{d['id']}")


def test_quick_connect_flag_only_without_credentials(tmp_path, monkeypatch):
    client, fake, _ = make_nocreds(tmp_path, monkeypatch)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
        assert client.get("/api/status").json()["jellyfin"]["quick_connect"] is True
    (tmp_path / "creds").mkdir()
    client, fake, _ = make(tmp_path / "creds", monkeypatch)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        assert client.get("/api/status").json()["jellyfin"]["quick_connect"] is False
        assert client.post("/api/jellyfin/code").status_code == 404


def test_disconnect_then_reconnect_from_settings(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
        assert client.post("/api/jellyfin/logout").json() == {"ok": True}
        assert fake.logged_out == ["QC-1"]
        assert stored(cfg) == (None, USER_ID)
        jf = client.get("/api/status").json()["jellyfin"]
        assert jf["connected"] is False and jf["problem_code"] == "jellyfin.signIn"
        assert client.get("/api/me").json()["auth"] is True
        _, r = connect_from_settings(client, fake)
        assert r.json() == {"authorized": True}
        assert fake.qc_devices[-1].startswith("movienight-library-")
        token = stored(cfg)[0]
        assert token and token not in fake.logged_out
        wait_sync(client)
        assert client.get("/api/status").json()["jellyfin"]["movies"] == 5


def test_settings_code_refused_while_connected(tmp_path, monkeypatch):
    client, fake, _ = make_nocreds(tmp_path, monkeypatch)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
        r = client.post("/api/jellyfin/code")
        assert r.status_code == 409 and r.json()["code"] == "jellyfin.connected"


def test_settings_code_approved_by_another_account_is_refused(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
        client.post("/api/jellyfin/logout")
        _, r = connect_from_settings(client, fake, (OTHER_ID, "Guest"))
        assert r.status_code == 403 and r.json()["code"] == "jellyfin.otherAccount"
        assert r.json()["params"]["account"] == "Viewer"
        assert fake.logged_out[-1] == "QC-2" and stored(cfg)[0] is None
        assert client.get("/api/status").json()["jellyfin"]["connected"] is False


def test_settings_unknown_code_is_expired(tmp_path, monkeypatch):
    client, fake, _ = make_nocreds(tmp_path, monkeypatch)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        r = client.get("/api/jellyfin/code/nope")
        assert r.status_code == 404 and r.json()["code"] == "jellyfin.codeExpired"


def test_settings_connect_with_login_none_and_no_credentials(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch, login="none")
    with client:
        r = client.get("/api/status")
        assert r.status_code == 200 and r.json()["jellyfin"]["quick_connect"] is True
        _, r = connect_from_settings(client, fake)
        assert r.json() == {"authorized": True}
        token = stored(cfg)[0]
        assert token and token not in fake.logged_out
        wait_sync(client)
        assert client.get("/api/status").json()["jellyfin"]["movies"] == 5


def test_settings_connect_with_login_none_accepts_any_account_after_disconnect(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch, login="none")
    with client:
        _, r = connect_from_settings(client, fake)
        assert r.json() == {"authorized": True}
        wait_sync(client)
        assert client.post("/api/jellyfin/logout").json() == {"ok": True}
        _, r = connect_from_settings(client, fake, (OTHER_ID, "Guest"))
        assert r.json() == {"authorized": True}
        token, user_id = stored(cfg)
        assert token and user_id == OTHER_ID


# --------------------------------------------------------------------------- review fixes: adopt results, races, owner


def library_token(cfg, token):
    with db.session(cfg.db_path) as c:
        c.execute("UPDATE media_servers SET access_token=? WHERE id LIKE 'jf:%'", (token,))


def library_rows(cfg):
    with db.session(cfg.db_path) as c:
        return (c.execute("SELECT COUNT(*) FROM media_servers").fetchone()[0],
                c.execute("SELECT COUNT(*) FROM media_items").fetchone()[0])


def test_settings_connect_with_the_server_down_signs_the_token_out(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch, login="none")
    with client:
        d = client.post("/api/jellyfin/code").json()
        fake.approve()
        fake.info_failures = [httpx.ConnectError]
        r = client.get(f"/api/jellyfin/code/{d['id']}")
        assert r.status_code == 502 and r.json()["code"] == "jellyfin.unreachable"
        assert fake.logged_out == ["QC-1"] and stored(cfg)[0] is None


def test_password_library_does_not_own_the_app_without_credentials(tmp_path, monkeypatch):
    client, fake, cfg = make(tmp_path, monkeypatch, login="none")
    with client:
        client.portal.call(client.app.state.sync.stage_jellyfin)
        with db.session(cfg.db_path) as c:
            assert db.get_meta(c, "jellyfin_user_id") == USER_ID and db.get_meta(c, "jellyfin_base") == BASE
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch)
    with client:
        r = sign_in(client, fake, (OTHER_ID, "Guest"))
        assert r.status_code == 200 and r.json()["status"] == "ok"
        assert stored(cfg)[1] == OTHER_ID


def test_library_of_another_url_does_not_own_the_app(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
    with db.session(cfg.db_path) as c:
        db.set_meta(c, "jellyfin_base", "https://old.example.test")
        db.set_meta(c, "jellyfin_server", "jf:another-server")
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch)
    with client:
        r = sign_in(client, fake, (OTHER_ID, "Guest"))
        assert r.status_code == 200 and r.json()["status"] == "ok"
        assert stored(cfg)[1] == OTHER_ID


def test_stage_drops_results_when_the_token_changed_meanwhile(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
        assert library_rows(cfg)[1] == 5
        fake.items = fake.items[:2]
        fake.on_items = lambda: (library_token(cfg, "QC-NEW"), setattr(fake, "on_items", None))
        client.portal.call(client.app.state.sync.stage_jellyfin)
        assert stored(cfg)[0] == "QC-NEW" and library_rows(cfg)[1] == 5       # nothing of the old fetch landed
        assert client.app.state.sync.jellyfin_problem is None


def test_stage_does_not_bring_the_library_back_after_a_disconnect(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)

        def disconnect():
            fake.on_items = None
            with db.session(cfg.db_path) as c:
                c.execute("DELETE FROM media_items")
                c.execute("DELETE FROM media_servers")

        fake.on_items = disconnect
        client.portal.call(client.app.state.sync.stage_jellyfin)
        assert library_rows(cfg) == (0, 0)


def test_adopt_while_a_sync_runs_is_queued(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch, login="none")
    with client:
        sync = client.app.state.sync
        fake.tokens.add("QC-X")
        user = {"token": "QC-X", "user_id": USER_ID, "name": "Viewer", "server_id": SERVER_ID}

        async def go():
            gate = asyncio.Event()

            async def slow():
                await gate.wait()

            sync.stage_letterboxd = slow
            assert sync.start("letterboxd")
            await asyncio.sleep(0)
            assert await sync.adopt_jellyfin_token(user) == "adopted"
            assert sync._queued == "jellyfin"
            gate.set()
            await sync.wait()

        client.portal.call(go)
        assert sync._queued is None and library_rows(cfg)[1] == 5


def test_rejected_token_outside_a_sync_is_forgotten(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
        sync = client.app.state.sync
        with db.session(cfg.db_path) as c:
            server_id = c.execute("SELECT id FROM media_servers WHERE id LIKE 'jf:%'").fetchone()[0]
        assert client.portal.call(sync.renew_jellyfin_token, server_id, "some-other-token") is None
        assert stored(cfg)[0] == "QC-1"                       # only the rejected token goes
        assert client.portal.call(sync.renew_jellyfin_token, server_id, "QC-1") is None
        assert stored(cfg)[0] == ""
        assert client.get("/api/status").json()["jellyfin"]["connected"] is False
        assert client.post("/api/jellyfin/code").status_code == 200


def test_only_the_library_account_disconnects_with_the_jellyfin_login(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch, jellyfin_allowed_users=f"{USER_ID}, {OTHER_ID}")
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
        guest = other_client(client)
        assert sign_in(guest, fake, (OTHER_ID, "Guest")).json()["status"] == "ok"
        r = guest.post("/api/jellyfin/logout")
        assert r.status_code == 403 and r.json()["code"] == "jellyfin.notOwner"
        assert stored(cfg)[0] == "QC-1"
        assert client.post("/api/jellyfin/logout").json() == {"ok": True}
        assert stored(cfg)[0] is None


def test_anyone_disconnects_without_the_jellyfin_login(tmp_path, monkeypatch):
    client, fake, _ = make_nocreds(tmp_path, monkeypatch, login="none")
    with client:
        _, r = connect_from_settings(client, fake)
        assert r.json() == {"authorized": True}
        wait_sync(client)
        assert client.post("/api/jellyfin/logout").json() == {"ok": True}


def test_second_code_approved_while_connected_is_signed_out(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch, login="none")
    with client:
        first, second = client.post("/api/jellyfin/code").json(), client.post("/api/jellyfin/code").json()
        fake.approve()
        assert client.get(f"/api/jellyfin/code/{first['id']}").json() == {"authorized": True}
        wait_sync(client)
        assert client.get(f"/api/jellyfin/code/{second['id']}").json() == {"authorized": True}
        assert fake.logged_out == ["QC-2"] and stored(cfg)[0] == "QC-1" and "QC-1" in fake.tokens


def test_settings_code_check_survives_passing_failures(tmp_path, monkeypatch):
    client, fake, _ = make_nocreds(tmp_path, monkeypatch, login="none")
    with client:
        d = client.post("/api/jellyfin/code").json()
        for failure in ([500], [httpx.ConnectError]):
            fake.connect_failures = failure
            assert client.get(f"/api/jellyfin/code/{d['id']}").json() == {"authorized": False}
        fake.approve()
        fake.sign_in_failures = [500]
        assert client.get(f"/api/jellyfin/code/{d['id']}").json() == {"authorized": False}   # code kept
        assert client.get(f"/api/jellyfin/code/{d['id']}").json() == {"authorized": True}


def test_settings_code_check_quick_connect_turned_off_midway(tmp_path, monkeypatch):
    client, fake, _ = make_nocreds(tmp_path, monkeypatch, login="none")
    with client:
        d = client.post("/api/jellyfin/code").json()
        fake.connect_failures = [401]
        r = client.get(f"/api/jellyfin/code/{d['id']}")
        assert r.status_code == 403 and r.json()["code"] == "jellyfin.quickConnectOff"
        assert client.get(f"/api/jellyfin/code/{d['id']}").status_code == 404


def test_settings_code_check_no_answer_while_signing_in(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch, login="none")
    with client:
        d = client.post("/api/jellyfin/code").json()
        fake.approve()
        fake.sign_in_failures = [httpx.ConnectError]
        r = client.get(f"/api/jellyfin/code/{d['id']}")
        assert r.status_code == 502 and r.json()["code"] == "jellyfin.noAnswer"
        assert client.get(f"/api/jellyfin/code/{d['id']}").status_code == 404
        assert stored(cfg)[0] is None


def test_settings_code_has_the_approve_link_without_the_jellyfin_login(tmp_path, monkeypatch):
    client, _, _ = make_nocreds(tmp_path, monkeypatch, login="none")
    with client:
        assert client.post("/api/jellyfin/code").json()["approve_url"] == f"{BASE}/web/#/quickconnect"


# --------------------------------------------------------------------------- the owner belongs to the server, not the URL string


class TwoHostJellyfin(QuickConnectJellyfin):
    """The same server under a second host name."""

    def __call__(self, request):
        if request.url.host == "jf2.example.test":
            request.url = request.url.copy_with(host="jf.example.test")
        return super().__call__(request)


def make_two_hosts(tmp_path, monkeypatch, fake, url):
    monkeypatch.setattr(auth, "CODE_POLL_SECONDS", 0)
    cfg = jf_cfg(tmp_path, login="jellyfin", public_url=APP, jellyfin_user="", jellyfin_password="",
                 jellyfin_url=url)
    return TestClient(create_app(cfg, transport=httpx.MockTransport(fake)), base_url=APP,
                      follow_redirects=False), cfg


def test_upgrade_from_password_mode_logs_the_old_token_out(tmp_path, monkeypatch):
    client, fake, cfg = make(tmp_path, monkeypatch)
    with client:
        client.portal.call(client.app.state.sync.stage_jellyfin)
        token1 = stored(cfg)[0]
        assert token1 and token1 in fake.tokens
    with db.session(cfg.db_path) as c:     # what the code before the owner meta left behind
        db.set_meta(c, "jellyfin_base", None)
        db.set_meta(c, "jellyfin_server", None)
    client, cfg = make_two_hosts(tmp_path, monkeypatch, fake, BASE)
    with client:
        r = sign_in(client, fake, (OTHER_ID, "Guest"))
        assert r.status_code == 200 and r.json()["status"] == "ok"
        assert token1 in fake.logged_out and token1 not in fake.tokens
        assert stored(cfg) == ("QC-1", OTHER_ID) and "QC-1" in fake.tokens


def test_owner_survives_a_url_change_to_the_same_server(tmp_path, monkeypatch):
    fake = TwoHostJellyfin()
    client, cfg = make_two_hosts(tmp_path, monkeypatch, fake, BASE)
    with client:
        r = sign_in(client, fake, (USER_ID, "Viewer"))
        assert r.status_code == 200
        wait_sync(client)
        cookies = dict(client.cookies)
    with db.session(cfg.db_path) as c:
        assert db.get_meta(c, "jellyfin_server") == "jf:" + SERVER_ID
    client, cfg = make_two_hosts(tmp_path, monkeypatch, fake, "https://jf2.example.test")
    with client:
        client.cookies.update(cookies)
        sync = client.app.state.sync
        client.portal.call(sync.refresh_jellyfin_server)
        assert client.app.state.jellyfin_login.allows(USER_ID, "Viewer")
        assert client.get("/api/status").status_code == 200
        assert not client.app.state.jellyfin_login.allows(OTHER_ID, "Guest")


def test_library_token_survives_a_url_change_to_the_same_server(tmp_path, monkeypatch):
    fake = TwoHostJellyfin()
    client, cfg = make_two_hosts(tmp_path, monkeypatch, fake, BASE)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
    client, cfg = make_two_hosts(tmp_path, monkeypatch, fake, "https://jf2.example.test")
    with client:
        client.portal.call(client.app.state.sync.stage_jellyfin)
        assert fake.logged_out == [] and stored(cfg)[0] == "QC-1"          # still the library token
        assert library_rows(cfg)[1] == 5
        with db.session(cfg.db_path) as c:
            assert db.get_meta(c, "jellyfin_base") == "https://jf2.example.test"


def test_other_user_is_denied_after_a_url_change_even_before_a_refresh(tmp_path, monkeypatch):
    fake = TwoHostJellyfin()
    client, cfg = make_two_hosts(tmp_path, monkeypatch, fake, BASE)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
    client, cfg = make_two_hosts(tmp_path, monkeypatch, fake, "https://jf2.example.test")
    with client:
        client.app.state.sync.jellyfin_server_key = ""      # the startup refresh has not answered yet
        r = sign_in(client, fake, (OTHER_ID, "Guest"))
        assert r.status_code == 403 and r.json()["status"] == "denied"
        assert stored(cfg)[1] == USER_ID


# ---- review fixes: owner from persisted state, adopt failures, busy checks, queued syncs

def test_owner_stands_after_a_url_change_while_the_server_is_unknown(tmp_path, monkeypatch):
    fake = TwoHostJellyfin()
    client, cfg = make_two_hosts(tmp_path, monkeypatch, fake, BASE)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
        cookies = dict(client.cookies)
    client, cfg = make_two_hosts(tmp_path, monkeypatch, fake, "https://jf2.example.test")
    with client:
        client.cookies.update(cookies)
        client.app.state.sync.jellyfin_server_key = ""      # not identified yet
        fake.info_failures = [httpx.ConnectError] * 5
        assert client.get("/api/me").status_code == 200
        r = sign_in(other_client(client), fake, (OTHER_ID, "Guest"))
        assert r.status_code == 403 and r.json()["status"] == "denied"
        assert stored(cfg)[1] == USER_ID


def test_a_proven_other_server_unclaims_the_library(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
        sync = client.app.state.sync
        with db.session(cfg.db_path) as c:
            db.set_meta(c, "jellyfin_base", "https://old.example.test")
            sync.jellyfin_server_key = ""
            assert sync.library_account(c) == USER_ID           # unknown: the stored owner stands
            sync.jellyfin_server_key = "jf:another-server"
            assert sync.library_account(c) == ""                # proven to be another server
            sync.jellyfin_server_key = "jf:" + SERVER_ID
            assert sync.library_account(c) == USER_ID


def test_allowed_owner_is_let_in_when_the_library_setup_gets_no_answer(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch)
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
        fake.info_failures = [httpx.ConnectError]
        r = sign_in(other_client(client), fake, (USER_ID, "Viewer"))
        assert r.status_code == 200 and r.json()["status"] == "ok"
        assert fake.logged_out == ["QC-2"] and stored(cfg) == ("QC-1", USER_ID)


def test_unclaimed_first_sign_in_without_an_answer_says_to_try_again(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch)
    with client:
        fake.info_failures = [httpx.ConnectError]
        r = sign_in(client, fake, (USER_ID, "Viewer"))
        assert r.status_code != 200
        assert "did not answer while signing you in" in r.text
        assert fake.logged_out == ["QC-1"] and stored(cfg)[0] is None


def test_status_has_token_while_the_server_is_unreachable(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch, login="none")
    with client:
        connect_from_settings(client, fake)
        wait_sync(client)
        with db.session(cfg.db_path) as c:
            c.execute("UPDATE media_servers SET reachable=0")
        jf = client.get("/api/status").json()["jellyfin"]
        assert jf["has_token"] is True and jf["connected"] is False


def test_non_owner_cannot_disconnect_while_the_server_is_unknown(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch, jellyfin_allowed_users=f"{USER_ID}, {OTHER_ID}")
    with client:
        sign_in(client, fake, (USER_ID, "Viewer"))
        wait_sync(client)
        guest = other_client(client)
        assert sign_in(guest, fake, (OTHER_ID, "Guest")).json()["status"] == "ok"
        with db.session(cfg.db_path) as c:
            db.set_meta(c, "jellyfin_base", "https://old.example.test")
        client.app.state.sync.jellyfin_server_key = "jf:another-server"   # the owner reads as ""
        r = guest.post("/api/jellyfin/logout")
        assert r.status_code == 403 and r.json()["code"] == "jellyfin.notOwner"
        assert stored(cfg)[0] == "QC-1"


def test_two_overlapping_checks_of_one_settings_code_sign_in_once(tmp_path, monkeypatch):
    from movienight import jellyfin as jf_mod
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch, login="none")
    calls = []
    real = jf_mod.quick_connect_sign_in

    async def slow(*a, **kw):
        calls.append(1)
        await asyncio.sleep(0.2)
        return await real(*a, **kw)

    monkeypatch.setattr(jf_mod, "quick_connect_sign_in", slow)
    with client:
        d = client.post("/api/jellyfin/code").json()
        fake.approve()

        async def both():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app),
                                         base_url=APP) as ac:
                return await asyncio.gather(*[ac.get(f"/api/jellyfin/code/{d['id']}") for _ in range(2)])

        rs = client.portal.call(both)
        assert sorted(r.json().get("authorized") for r in rs if r.status_code == 200) == [False, True]
        assert len(calls) == 1


def test_queued_syncs_merge_to_all(tmp_path, monkeypatch):
    client, fake, cfg = make_nocreds(tmp_path, monkeypatch, login="none")
    with client:
        sync = client.app.state.sync
        sync.state["running"] = True
        try:
            sync.start_or_queue("all")
            sync.start_or_queue("jellyfin")
            assert sync._queued == "all"
            sync._queued = None
            sync.start_or_queue("jellyfin")
            sync.start_or_queue("jellyfin")
            assert sync._queued == "jellyfin"
        finally:
            sync._queued = None
            sync.state["running"] = False
