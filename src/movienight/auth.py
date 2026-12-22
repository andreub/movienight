"""Login: with the Plex account the app belongs to (default), a Jellyfin user (Quick Connect code)
and/or an OpenID Connect provider (e.g. Pocket ID: public client + PKCE).

With a login method on, everything except the health check and the login pages needs a
session. If OIDC is the only method and its client id is missing, the app answers 503: it
never runs open by accident.

The session is an HMAC-signed cookie. Its key lives in the database, so a restart or a
redeploy does not sign everyone out. Each cookie carries a session id (revoked on logout,
so a copied cookie stops working too) and the session epoch (raised when the owner changes,
which voids every session signed before).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
import urllib.parse
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx
import jwt

from .config import login_key

SESSION_COOKIE = "movienight_session"
SESSION_DAYS = 30
PENDING_SECONDS = 900
MAX_PENDING = 200
PUBLIC_PATHS = {"/healthz", "/login", "/login/oidc", "/login/callback", "/login/plex",
                "/login/plex/callback", "/login/plex/tv", "/login/plex/code", "/login/jellyfin",
                "/login/jellyfin/code", "/logout", "/logged-out", "/static/favicon.svg",
                "/manifest.webmanifest", "/sw.js", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"}
PUBLIC_PREFIXES = ("/login/plex/code/", "/login/jellyfin/code/", "/static/icons/")   # app icons: the install prompt needs them
CODE_COOKIE = "movienight_code"         # binds a TV code to the browser that asked for it
CODE_SECONDS = 600                      # a TV code lives at most this long (plex.tv may say less)
CODE_POLL_SECONDS = 1.5                 # plex.tv is asked about a code at most this often
CODE_STARTS_PER_MINUTE = 20             # new TV codes per minute, all clients together
CODE_STARTS_PER_CLIENT = 5              # ... and per client address, so one client cannot use them all up
MAX_REVOKED = 1000                      # revoked session ids kept (until their cookie expires anyway)
NAME_MAX = 80                           # a display name is kept in the session cookie up to this length

log = logging.getLogger(__name__)


class LoginError(Exception):
    """The login could not be completed; the message is safe to show."""


class CodeExpired(LoginError):
    """The TV code is unknown or past its time; the client should ask for a new one."""


class TooManyCodes(LoginError):
    """Too many TV codes were asked for in the last minute."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def safe_next(path: str | None) -> str:
    """Only same-site paths: never an absolute or protocol-relative URL (open redirect)."""
    if not path or not path.startswith("/") or path.startswith("//") or "\\" in path:
        return "/"
    return path


@dataclass
class Session:
    sub: str            # "plex:<account id>", "jellyfin:<user id>" or "oidc:<sub claim>"
    name: str
    sid: str = ""       # this sign-in (cookies signed before session ids existed have none)
    exp: float = 0.0


class Sessions:
    """Signs and checks the session cookie. `epoch` and `revoked` ({session id: expiry}) are kept by the caller
    (in the database): `persist(epoch, revoked)` is called whenever they change."""

    def __init__(self, key: bytes, secure: bool, epoch: int = 0, revoked: dict[str, float] | None = None,
                 persist=None):
        self.key = key
        self.secure = secure
        self.epoch = epoch
        self.revoked = dict(revoked or {})
        self._persist = persist

    def _mac(self, payload: str) -> str:
        return _b64(hmac.new(self.key, payload.encode(), hashlib.sha256).digest())

    def sign(self, sub: str, name: str = "") -> str:
        data = {"sub": sub, "name": name, "exp": int(time.time()) + SESSION_DAYS * 86400,
                "sid": secrets.token_urlsafe(12), "ep": self.epoch}
        payload = _b64(json.dumps(data).encode())
        return f"{payload}.{self._mac(payload)}"

    def check(self, cookie_value: str | None) -> Session | None:
        try:
            payload, mac = (cookie_value or "").split(".")
            if not hmac.compare_digest(mac, self._mac(payload)):
                return None
            data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            if data["exp"] <= time.time() or data.get("ep", 0) != self.epoch:
                return None
            sid = str(data.get("sid") or "")
            if sid and sid in self.revoked:
                return None
            return Session(str(data["sub"]), data.get("name", ""), sid, float(data["exp"]))
        except Exception:  # noqa: BLE001
            return None

    def revoke(self, session: Session) -> None:
        """Sign out this session for good: its cookie, even a copy of it, is refused from now on."""
        if not session.sid:          # an old cookie without an id: only a new epoch can void it
            self.revoke_all()
            return
        now = time.time()
        live = {k: v for k, v in self.revoked.items() if v > now}
        while len(live) >= MAX_REVOKED:                      # drop the one that expires first
            live.pop(min(live, key=live.get))
        live[session.sid] = session.exp
        self.revoked = live
        self._save()

    def revoke_all(self) -> None:
        """Void every session signed so far (e.g. the owner changed)."""
        self.epoch += 1
        self.revoked = {}
        self._save()

    def _save(self) -> None:
        if self._persist:
            self._persist(self.epoch, self.revoked)

    def cookie_kwargs(self) -> dict:
        return {"httponly": True, "secure": self.secure, "samesite": "lax", "path": "/"}


class Pending:
    """Logins that were started and not finished yet: state -> data, short-lived and bounded."""

    def __init__(self):
        self._items: dict[str, tuple[tuple, float]] = {}

    def add(self, *data) -> str:
        now = time.time()
        live = {k: v for k, v in self._items.items() if v[1] > now - PENDING_SECONDS}
        while len(live) >= MAX_PENDING:                      # drop the oldest
            live.pop(min(live, key=lambda k: live[k][1]))
        state = secrets.token_urlsafe(24)
        live[state] = (data, now)
        self._items = live
        return state

    def pop(self, state: str) -> tuple:
        item = self._items.pop(state, None)
        if not item or item[1] < time.time() - PENDING_SECONDS:
            raise LoginError("This login expired. Try again.")
        return item[0]


class OIDC:
    def __init__(self, issuer: str, client_id: str, public_url: str, allowed_subs: str,
                 http: httpx.AsyncClient):
        self.issuer = issuer.rstrip("/")
        self.client_id = client_id
        self.redirect_uri = public_url.rstrip("/") + "/login/callback"
        self.allowed = {s.strip() for s in allowed_subs.split(",") if s.strip()}
        self.http = http
        self._pending = Pending()                            # verifier, nonce, next
        self._meta: dict | None = None
        self._lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return bool(self.client_id)

    # --- discovery ---------------------------------------------------------------------
    async def meta(self) -> dict:
        async with self._lock:
            if self._meta is None:
                r = await self.http.get(f"{self.issuer}/.well-known/openid-configuration")
                r.raise_for_status()
                meta = r.json()
                if meta.get("issuer", "").rstrip("/") != self.issuer:
                    raise LoginError("The login provider's issuer does not match the configuration")
                self._meta = meta
            return self._meta

    async def _signing_key(self, id_token: str):
        meta = await self.meta()
        r = await self.http.get(meta["jwks_uri"])
        r.raise_for_status()
        kid = jwt.get_unverified_header(id_token).get("kid")
        for k in jwt.PyJWKSet.from_dict(r.json()).keys:
            if kid is None or k.key_id == kid:
                return k.key
        raise LoginError("The login provider signed with an unknown key")

    # --- login flow --------------------------------------------------------------------
    async def login_url(self, next_path: str | None) -> str:
        verifier = secrets.token_urlsafe(48)
        nonce = secrets.token_urlsafe(24)
        state = self._pending.add(verifier, nonce, safe_next(next_path))
        q = {"response_type": "code", "client_id": self.client_id, "redirect_uri": self.redirect_uri,
             "scope": "openid profile", "state": state, "nonce": nonce,
             "code_challenge": _b64(hashlib.sha256(verifier.encode()).digest()),
             "code_challenge_method": "S256"}
        return (await self.meta())["authorization_endpoint"] + "?" + urllib.parse.urlencode(q)

    async def finish(self, state: str, code: str) -> tuple[Session, str]:
        """Returns (who signed in, next path). Raises LoginError if not allowed."""
        verifier, nonce, next_path = self._pending.pop(state)
        meta = await self.meta()
        r = await self.http.post(meta["token_endpoint"], data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
            "client_id": self.client_id, "code_verifier": verifier})
        if r.status_code != 200:
            raise LoginError("The login provider rejected the sign-in")
        id_token = r.json().get("id_token")
        if not id_token:
            raise LoginError("The login provider sent no identity")
        try:
            claims = jwt.decode(id_token, await self._signing_key(id_token),
                                algorithms=["RS256", "ES256", "EdDSA"],
                                audience=self.client_id, issuer=self.issuer,
                                options={"require": ["exp", "iat", "sub"]})
        except jwt.PyJWTError as e:
            raise LoginError("The identity sent by the login provider is not valid") from e
        if not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
            raise LoginError("This login does not match the one that was started")
        if not self.allows(claims["sub"]):
            raise LoginError("This account is not allowed to use MovieNight")
        name = str(claims.get("name") or claims.get("preferred_username") or "")[:80]
        return Session("oidc:" + claims["sub"], name), next_path

    def allows(self, sub: str) -> bool:
        return not self.allowed or sub in self.allowed

    async def logout_url(self, fallback: str) -> str:
        """Also end the provider's own session when it has a logout page."""
        try:
            end = (await self.meta()).get("end_session_endpoint")
        except Exception:  # noqa: BLE001
            end = None
        return end + "?" + urllib.parse.urlencode({"client_id": self.client_id}) if end else fallback


class PlexLogin:
    """Sign in with Plex: a PIN that plex.tv sends back to us through `forwardUrl`.

    Only the Plex account this MovieNight belongs to gets in. `owner()` returns its account
    id (or None while nobody owns it yet: the first sign-in then becomes the owner)."""

    def __init__(self, public_url: str, http: httpx.AsyncClient, client_id: str, plex_api):
        self.callback = public_url.rstrip("/") + "/login/plex/callback"
        self.http = http
        self.client_id = client_id
        self.plex = plex_api
        self._pending = Pending()                            # pin id, next
        self._codes: dict[str, dict] = {}                    # TV codes: handle -> pin, nonce, next, expires
        self._code_starts: list[float] = []
        self._client_starts: dict[str, list[float]] = {}     # the same, per client address

    async def login_url(self, next_path: str | None) -> str:
        pin = await self.plex.create_pin(self.http, self.client_id)
        state = self._pending.add(pin["id"], safe_next(next_path))
        forward = self.callback + "?" + urllib.parse.urlencode({"state": state})
        return self.plex.auth_url(self.client_id, pin["code"], forward)

    async def finish(self, state: str) -> tuple[dict, str, str]:
        """Returns (Plex account {"id", "name", "email"}, its token, next path)."""
        pin_id, next_path = self._pending.pop(state)
        token = await self.plex.check_pin(self.http, self.client_id, pin_id)
        if not token:
            raise LoginError("Plex did not confirm the sign-in. Try again.")
        account = await self.plex.account(self.http, self.client_id, token)
        if not account or not account["id"]:
            raise LoginError("Plex did not say which account signed in. Try again.")
        return account, token, next_path

    # --- TV-style sign-in: a 4-character code typed at plex.tv/link on a signed-in phone ---------
    async def start_code(self, next_path: str | None, client: str = "") -> dict:
        """{"id": opaque handle, "code", "expires_at", "nonce"}; the nonce goes in a cookie, never to plex.tv.
        `client`: the caller's address; each gets its own share of the per-minute quota."""
        now = time.time()
        self._code_starts = [t for t in self._code_starts if t > now - 60]
        self._client_starts = {k: kept for k, v in self._client_starts.items()
                               if (kept := [t for t in v if t > now - 60])}
        mine = self._client_starts.get(client, [])
        if len(mine) >= CODE_STARTS_PER_CLIENT or len(self._code_starts) >= CODE_STARTS_PER_MINUTE:
            raise TooManyCodes("Too many sign-in codes right now. Wait a minute and try again.")
        self._code_starts.append(now)
        self._client_starts[client] = mine + [now]
        pin = await self.plex.create_pin(self.http, self.client_id, strong=False)
        ttl = min(int(pin.get("expires_in") or CODE_SECONDS), CODE_SECONDS)
        live = {k: v for k, v in self._codes.items() if v["expires"] > now}
        while len(live) >= MAX_PENDING:                      # drop the oldest
            live.pop(min(live, key=lambda k: live[k]["expires"]))
        handle, nonce = secrets.token_urlsafe(18), secrets.token_urlsafe(24)
        live[handle] = {"pin": pin["id"], "nonce": nonce, "next": safe_next(next_path),
                        "expires": now + ttl, "checked": 0.0}
        self._codes = live
        return {"id": handle, "code": pin["code"], "expires_at": int(now + ttl), "nonce": nonce}

    async def poll_code(self, handle: str, nonce: str | None) -> tuple[dict, str, str] | None:
        """None while the code is not approved yet; then (account, token, next path), once."""
        item = self._codes.get(handle)
        now = time.time()
        if not item or item["expires"] <= now:
            self._codes.pop(handle, None)
            raise CodeExpired("This code expired. Get a new one.")
        if not nonce or not hmac.compare_digest(nonce, item["nonce"]):
            raise LoginError("This code belongs to another sign-in")
        if now - item["checked"] < CODE_POLL_SECONDS:
            return None
        item["checked"] = now
        try:
            token = await self.plex.check_pin(self.http, self.client_id, item["pin"])
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:                # plex.tv already forgot it
                self._codes.pop(handle, None)
                raise CodeExpired("This code expired. Get a new one.") from e
            raise
        if not token:
            return None
        self._codes.pop(handle, None)                        # single use
        account = await self.plex.account(self.http, self.client_id, token)
        if not account or not account["id"]:
            raise LoginError("Plex did not say which account signed in. Try again.")
        return account, token, item["next"]


def quick_connect_url(base: str, public_url: str = "") -> str | None:
    """Where a signed-in user enters a Quick Connect code in Jellyfin Web: the public URL when set; else the
    server URL, unless it looks reachable from the backend only (localhost, a compose service name): None."""
    if public_url:
        return public_url.rstrip("/") + "/web/#/quickconnect"
    base = base.rstrip("/")
    host = (urllib.parse.urlsplit(base).hostname or "").lower()
    if (host in ("localhost", "0.0.0.0", "::", "::1", "host.docker.internal") or host.startswith("127.")
            or host.endswith((".internal", ".local", ".localhost", ".svc", ".cluster.local"))
            or "." not in host and ":" not in host):
        return None
    return base + "/web/#/quickconnect"


class JellyfinLogin:
    """Sign in with Jellyfin Quick Connect: MovieNight shows a code, the user enters it in a Jellyfin app
    where they are already signed in (Settings > Quick Connect), and MovieNight polls until it is approved.

    Each sign-in uses its own DeviceId: Jellyfin drops the older tokens of a DeviceId when it signs it in
    again, and the library sync's token must survive. The token Quick Connect hands over is logged out at
    once (only who signed in is needed), unless `adopt` keeps it for the library.

    `allowed`: lower-cased Jellyfin user names or ids. When it is empty, `owner()` names the one user let in
    (the library's account); with no owner yet, the first sign-in is let in and `adopt` makes it the owner.
    `adopt(user)`: called once a sign-in is let in; True when it kept the token for the library (not logged out).
    `signed_in(subject, secret)`: called for a user let in, with the approved secret and before the token is logged
    out (Seerr signs in with the same secret). It must not raise: the sign-in does not depend on it."""

    def __init__(self, base: str, http: httpx.AsyncClient, allowed: set[str], jf_api, *,
                 owner: Callable[[], str], adopt: Callable[[dict], Awaitable[bool]], public_url: str = "",
                 signed_in: Callable[[str, str], Awaitable[None]] | None = None):
        self.base = base.rstrip("/")
        self.public_url = public_url.rstrip("/")             # MOVIENIGHT_JELLYFIN_PUBLIC_URL, for the link only
        self.http = http
        self.allowed = {login_key(a)[:NAME_MAX] for a in allowed}       # names are compared as the session keeps them
        self.jf = jf_api
        self.owner = owner
        self.adopt = adopt
        self.signed_in = signed_in
        self._codes: dict[str, dict] = {}                    # handle -> secret, device, nonce, next, expires
        self._code_starts: list[float] = []
        self._client_starts: dict[str, list[float]] = {}     # the same, per client address

    @property
    def approve_url(self) -> str | None:
        return quick_connect_url(self.base, self.public_url)

    def allows(self, user_id: str, name: str) -> bool:
        if self.allowed:
            return bool({login_key(user_id), name[:NAME_MAX].lower()} & self.allowed)
        owner = self.owner()
        return bool(owner) and login_key(user_id) == login_key(owner)

    def _unclaimed(self) -> bool:
        """No allow-list and no owner yet: the first sign-in becomes the owner (through `adopt`)."""
        return not self.allowed and not self.owner()

    def _take_start(self, client: str) -> None:
        now = time.time()
        self._code_starts = [t for t in self._code_starts if t > now - 60]
        self._client_starts = {k: kept for k, v in self._client_starts.items()
                               if (kept := [t for t in v if t > now - 60])}
        mine = self._client_starts.get(client, [])
        if len(mine) >= CODE_STARTS_PER_CLIENT or len(self._code_starts) >= CODE_STARTS_PER_MINUTE:
            raise TooManyCodes("Too many sign-in codes right now. Wait a minute and try again.")
        self._code_starts.append(now)
        self._client_starts[client] = mine + [now]

    async def start_code(self, next_path: str | None, client: str = "") -> dict:
        """{"id": opaque handle, "code", "expires_at", "nonce"}; the nonce goes in a cookie, the secret stays here.
        Raises LoginError when Quick Connect is off on the server."""
        self._take_start(client)
        device = "movienight-login-" + secrets.token_hex(8)
        try:
            started = await self.jf.quick_connect_initiate(self.http, self.base, device)
        except self.jf.QuickConnectOff as e:
            raise LoginError("Quick Connect is turned off on the Jellyfin server") from e
        now = time.time()
        live = {k: v for k, v in self._codes.items() if v["expires"] > now}
        while len(live) >= MAX_PENDING:                      # drop the oldest
            live.pop(min(live, key=lambda k: live[k]["expires"]))
        handle, nonce = secrets.token_urlsafe(18), secrets.token_urlsafe(24)
        live[handle] = {"secret": started["secret"], "device": device, "nonce": nonce,
                        "next": safe_next(next_path), "expires": now + CODE_SECONDS, "checked": 0.0}
        self._codes = live
        return {"id": handle, "code": started["code"], "expires_at": int(now + CODE_SECONDS), "nonce": nonce}

    async def poll_code(self, handle: str, nonce: str | None) -> tuple[Session, str] | None:
        """None while the code is not approved yet; then (who signed in, next path), once.
        Raises CodeExpired, or LoginError when the user is not allowed."""
        item = self._codes.get(handle)
        now = time.time()
        if not item or item["expires"] <= now:
            self._codes.pop(handle, None)
            raise CodeExpired("This code expired. Get a new one.")
        if not nonce or not hmac.compare_digest(nonce, item["nonce"]):
            raise LoginError("This code belongs to another sign-in")
        if item.get("busy") or now - item["checked"] < CODE_POLL_SECONDS:
            return None
        item["checked"] = now
        item["busy"] = True
        try:
            return await self._poll_checked(handle, item)
        finally:
            item["busy"] = False

    async def _poll_checked(self, handle: str, item: dict) -> tuple[Session, str] | None:
        # A passing failure (Jellyfin restarting, a timeout, a 5xx) keeps the code pending: the user may
        # approve it meanwhile, and the code's own expiry still ends the wait.
        try:
            approved = await self.jf.quick_connect_approved(self.http, self.base, item["device"], item["secret"])
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            if status == 404:                                # Jellyfin already forgot it
                self._codes.pop(handle, None)
                raise CodeExpired("This code expired. Get a new one.") from e
            if status in (401, 403):                         # turned off since the code was given
                self._codes.pop(handle, None)
                raise LoginError("Quick Connect is turned off on the Jellyfin server") from e
            log.warning("Jellyfin Quick Connect check failed (HTTP %s); still waiting", status)
            return None
        except httpx.TransportError as e:
            log.warning("Jellyfin Quick Connect check failed (%s); still waiting", type(e).__name__)
            return None
        if not approved:
            return None
        try:
            user = await self.jf.quick_connect_sign_in(self.http, self.base, item["device"], item["secret"])
        except self.jf.AuthError as e:                       # a definite no: the code is done
            self._codes.pop(handle, None)
            raise LoginError("Jellyfin did not confirm the sign-in. Try again.") from e
        except httpx.HTTPStatusError as e:                   # the server answered with an error: nothing issued
            log.warning("Jellyfin Quick Connect sign-in failed (HTTP %s); will retry", e.response.status_code)
            return None                                      # keep the approval: the next poll retries
        except httpx.TransportError as e:
            # No answer: the server may have issued a token and used the secret up, so a retry would only get a
            # 404. End the code with an honest message (that token stays under Dashboard > Devices).
            self._codes.pop(handle, None)
            log.warning("Jellyfin Quick Connect sign-in got no answer (%s); the code is done", type(e).__name__)
            raise LoginError("Jellyfin did not answer while signing you in. Try again with a new code.") from e
        self._codes.pop(handle, None)                        # single use
        name = user["name"][:NAME_MAX]                       # what the session keeps, and _session_ok checks
        let_in = self.allows(user["user_id"], name) or self._unclaimed()
        kept = adopt_failed = False
        try:
            if let_in:
                try:
                    kept = await self.adopt({**user, "name": name})
                except httpx.HTTPError as e:
                    log.warning("could not set up the Jellyfin library at sign-in: %s", type(e).__name__)
                    adopt_failed = True
            # Runs inside the sign-in poll: a slow Seerr delays it by at most SEERR_AT_SIGN_IN_TIMEOUT (3 s, app.py).
            if self.signed_in and self.allows(user["user_id"], name):
                await self.signed_in("jellyfin:" + user["user_id"], item["secret"])
        finally:
            if not kept:
                await self._end(item["device"], user["token"])
        if not self.allows(user["user_id"], name):           # first sign-in: adopt has made it the owner
            if adopt_failed:
                raise LoginError("Jellyfin did not answer while signing you in. Try again with a new code.")
            raise LoginError("This Jellyfin user is not allowed to use MovieNight")
        return Session("jellyfin:" + user["user_id"], name), item["next"]

    async def _end(self, device: str, token: str) -> None:
        try:
            await self.jf.logout(self.http, self.base, device, token)
        except httpx.HTTPError as e:                         # harmless: it shows up under Dashboard > Devices
            log.warning("could not end the Jellyfin login session: %s", type(e).__name__)


def is_owner(account: dict, owner: str) -> bool:
    """`owner` is a Plex account id, username or email (case-insensitive)."""
    want = owner.strip().lower()
    return bool(want) and want in {str(account.get(k) or "").lower() for k in ("id", "name", "email")}
