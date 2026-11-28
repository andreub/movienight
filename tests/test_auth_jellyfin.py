"""Sign in with Jellyfin Quick Connect: a fake Jellyfin server behind httpx.MockTransport (no network)."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from test_jellyfin import BASE, SERVER_ID, USER_ID, FakeJellyfin, jf_cfg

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
        client.app.state.jellyfin_login.allowed = set()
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
    cfg = Config(media_server="jellyfin", login="jellyfin", jellyfin_url=BASE, jellyfin_user="Viewer")
    assert cfg.login_methods == {"jellyfin"} and cfg.login_required and cfg.jellyfin_login_users == {"viewer"}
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
    login = auth.JellyfinLogin(base, None, set(), None)
    assert (login.approve_url == base + "/web/#/quickconnect") is link


def test_code_page_without_link_for_an_internal_url(tmp_path, monkeypatch):
    client, _, _ = make(tmp_path, monkeypatch)
    with client:
        client.app.state.jellyfin_login.base = "http://jellyfin:8096"
        page = client.get("/login/jellyfin").text
        assert "open Settings › Quick Connect and enter this code" in page and "jellyfin:8096" not in page


@pytest.mark.parametrize("base", ["http://jellyfin:8096", BASE])
def test_public_url_is_the_approve_link(base):
    login = auth.JellyfinLogin(base, None, set(), None, public_url="https://media.example.org/")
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
    assert auth.JellyfinLogin(base, None, set(), None).approve_url is None


def test_allowed_ids_match_with_or_without_dashes():
    from movienight.config import login_key
    dashed = "3F2504E0-4F89-11D3-9A0C-0305E82C3301"
    plain = "3f2504e04f8911d39a0c0305e82c3301"
    assert login_key(dashed) == plain and login_key("Some-Name") == "some-name"
    cfg = Config(jellyfin_allowed_users=f"{dashed}, Viewer")
    assert cfg.jellyfin_login_users == {plain, "viewer"}
    login = auth.JellyfinLogin(BASE, None, cfg.jellyfin_login_users, None)
    assert login.allows(plain, "x") and login.allows(dashed, "x") and login.allows("zz", "viewer")
    assert not login.allows("3f2504e04f8911d39a0c0305e82c3302", "other")


def test_code_page_placeholder_has_six_digits_for_jellyfin(tmp_path, monkeypatch):
    client, _, _ = make(tmp_path, monkeypatch)
    with client:
        assert 'BLANK="······"' in client.get("/login/jellyfin").text
