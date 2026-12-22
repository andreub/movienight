"""Overseerr / Jellyseerr ("Seerr", same API v1): request films missing from the library, as each user.

There is no API key. Every signed-in user connects their own Seerr account through Plex: MovieNight asks plex.tv
for a PIN, the user approves it at app.plex.tv, and the Plex token that comes back is handed straight to Seerr
(`POST /auth/plex`). Only Seerr's session cookie (`connect.sid`) is kept, per user; the Plex token is never
stored. Requests and statuses then go to Seerr with that cookie, so Seerr applies the user's own permissions.

With Jellyfin the Quick Connect sign-in to MovieNight also signs the user in to Seerr with the same secret
(`POST /auth/jellyfin/quickconnect/authenticate`), so no second code. Otherwise, or to reconnect, Setup shows a
Quick Connect code that Seerr starts on its own Jellyfin. The Jellyfin user must exist in Seerr, and Seerr only
stores the Jellyfin token it gets back; here too only the session cookie is kept, and the secret never leaves
the server.

Statuses: one paged read of `GET /media` (films only), cached per user for an hour. Cookie values are never
logged.
"""
from __future__ import annotations

import asyncio
import http.cookiejar
import logging
import secrets
import time
from pathlib import Path

import httpx

from . import db, plex
from .util import now_iso

log = logging.getLogger("movienight.seerr")
PLEX_BASE = "https://plex.tv"   # overridable (tests)
TIMEOUT = httpx.Timeout(8.0, connect=3.0)
_TRANSIENT = frozenset({"seerr.timeout", "seerr.unreachable", "seerr.error"})   # the JS keeps polling on these
PIN_SECONDS = 600.0             # a connect attempt must come back within this long
CACHE_SECONDS = 3600.0          # a user's statuses
PAGE_SIZE = 100
MAX_PAGES = 200                 # 20 000 media items, a safety stop
COOKIE = "connect.sid"

# The app's states, from Seerr's MediaStatus: 1 unknown, 2 pending, 3 processing, 4 partially available,
# 5 available (6 blocklisted / 7 deleted in Jellyseerr count as nothing).
NONE, REQUESTED, AVAILABLE = "none", "requested", "available"
STATES = (NONE, REQUESTED, AVAILABLE)
# Per-film results of a bulk request (request_many)
SKIPPED_REQUESTED, SKIPPED_AVAILABLE, ERROR, NOT_ATTEMPTED = "skipped_already_requested", "skipped_available", "error", "not_attempted"
MAX_BULK = 100                  # films per bulk request
_MEDIA = {2: REQUESTED, 3: REQUESTED, 4: AVAILABLE, 5: AVAILABLE}


class SeerrError(RuntimeError):
    """A clean, user-facing message (never the URL or the cookie)."""

    def __init__(self, message: str, status: int = 502, code: str = "seerr.failed", **params):
        super().__init__(message)
        self.status = status
        self.code = code            # the web UI words the message itself (catalogue `apiError.<code>`)
        self.params = params


class SessionExpired(SeerrError):
    def __init__(self):
        super().__init__("Your Seerr session expired. Reconnect Seerr in Setup.", 409, "seerr.expired")


class CannotRequest(SeerrError):
    def __init__(self):
        super().__init__("Your Seerr account can't request movies", 403, "seerr.cannotRequest")


class NotConnected(SeerrError):
    def __init__(self):
        super().__init__("Connect your Seerr account first (Setup)", 409, "seerr.notConnected")


class _NoCookies(http.cookiejar.CookieJar):
    """The Seerr client keeps no cookies of its own: each call carries one user's cookie explicitly, so one
    user's session can never leak into another user's call."""

    def extract_cookies(self, response, request):  # noqa: D102
        return None

    def set_cookie(self, cookie):  # noqa: D102
        return None


def new_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=transport, follow_redirects=False, timeout=TIMEOUT,
                             cookies=_NoCookies())


def state_of(status) -> str:
    return _MEDIA.get(status, NONE)


def _name(user: dict) -> str:
    for k in ("displayName", "plexUsername", "username", "jellyfinUsername"):
        v = user.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()[:80]
    return "Seerr user"


def _plex_headers(client_id: str) -> dict:
    return {"X-Plex-Product": "MovieNight", "X-Plex-Client-Identifier": client_id, "Accept": "application/json"}


class Accounts:
    """Per-user Seerr sessions: the connect flow, statuses and requests."""

    def __init__(self, client: httpx.AsyncClient, url: str, db_path: Path | str, clock=time.monotonic,
                 ttl: float = CACHE_SECONDS, pin_ttl: float = PIN_SECONDS):
        self.client = client
        self.url = url.strip().rstrip("/")
        self.db_path = db_path
        self.clock = clock
        self.ttl = ttl
        self.pin_ttl = pin_ttl
        self.pins: dict[int, tuple[str, str, float]] = {}          # pin id -> (user id, client id, created)
        self.qc: dict[str, tuple[str, str, float]] = {}            # handle -> (user id, Quick Connect secret, created)
        self._cache: dict[str, tuple[dict[int, str], float]] = {}   # user id -> ({tmdb: state}, expires)
        self._locks: dict[str, asyncio.Lock] = {}

    # ---- stored sessions
    def _row(self, user: str):
        with db.session(self.db_path) as c:
            return c.execute("SELECT cookie, seerr_name, expired FROM seerr_sessions WHERE user_id=?",
                             (user,)).fetchone()

    def status(self, user: str) -> dict:
        row = self._row(user)
        return {"enabled": True, "connected": bool(row) and not row["expired"], "expired": bool(row and row["expired"]),
                "name": row["seerr_name"] if row else None}

    def _expire(self, user: str) -> None:
        with db.session(self.db_path) as c:
            c.execute("UPDATE seerr_sessions SET expired=1 WHERE user_id=?", (user,))
        self.invalidate(user)
        log.info("Seerr: a stored session was refused; the user is asked to reconnect")

    def invalidate(self, user: str) -> None:
        self._cache.pop(user, None)

    def _cookie(self, user: str) -> str:
        row = self._row(user)
        if not row:
            raise NotConnected()
        if row["expired"]:
            raise SessionExpired()
        return row["cookie"]

    async def _seerr(self, method: str, path: str, cookie: str | None = None, **kw) -> httpx.Response:
        headers = {"Accept": "application/json"}
        if cookie:
            headers["Cookie"] = f"{COOKIE}={cookie}"
        try:
            return await self.client.request(method, self.url + path, headers=headers, **kw)
        except httpx.TimeoutException:
            raise SeerrError("Seerr did not answer in time", 504, "seerr.timeout") from None
        except httpx.HTTPError:
            raise SeerrError("Could not reach Seerr", 502, "seerr.unreachable") from None

    # ---- connect (Plex PIN -> Seerr session)
    def _prune(self) -> None:
        now = self.clock()
        for pid in [p for p, (_, _, at) in self.pins.items() if now - at > self.pin_ttl]:
            self.pins.pop(pid, None)
        for handle in [h for h, (_, _, at) in self.qc.items() if now - at > self.pin_ttl]:
            self.qc.pop(handle, None)

    async def start(self, user: str, origin: str) -> str:
        """A new Plex PIN for this user; returns the app.plex.tv URL that sends them back to the callback."""
        self._prune()
        client_id = secrets.token_hex(16)
        try:
            r = await self.client.post(f"{PLEX_BASE}/api/v2/pins", params={"strong": "true"},
                                       headers=_plex_headers(client_id))
            r.raise_for_status()
            pin = r.json()
            pin_id, code = int(pin["id"]), str(pin["code"])
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise SeerrError("plex.tv could not be reached. Try again in a moment.", 502, "plex.unreachable") from None
        self.pins[pin_id] = (user, client_id, self.clock())
        forward = f"{origin.rstrip('/')}/api/seerr/callback?pin={pin_id}"
        return plex.auth_url(client_id, code, forward)

    async def finish(self, user: str, pin_id: int) -> str:
        """Completes a connect: Plex token -> Seerr session cookie, stored for this user. Returns the Seerr
        name. Raises SeerrError on any failure."""
        pending = self.pins.get(pin_id)
        if not pending or pending[0] != user:          # unknown, or someone else's: left alone
            raise SeerrError("Unknown or foreign connect attempt", 400, "seerr.badAttempt")
        self.pins.pop(pin_id, None)
        _, client_id, created = pending
        if self.clock() - created > self.pin_ttl:
            raise SeerrError("The connect attempt expired", 400, "seerr.attemptExpired")
        try:
            r = await self.client.get(f"{PLEX_BASE}/api/v2/pins/{int(pin_id)}", headers=_plex_headers(client_id))
            r.raise_for_status()
            token = r.json().get("authToken")
        except (httpx.HTTPError, ValueError, AttributeError):
            raise SeerrError("plex.tv could not be reached", 502, "plex.unreachable") from None
        if not token:
            raise SeerrError("Plex did not confirm the sign-in", 400, "seerr.plexUnconfirmed")
        r = await self._seerr("POST", "/auth/plex", json={"authToken": token})
        del token
        if r.status_code >= 400:
            raise SeerrError(f"Seerr refused the Plex sign-in ({r.status_code})", 502, "seerr.refused", http=r.status_code)
        return self._store(user, r)

    async def sign_in_jellyfin(self, user: str, secret: str) -> str:
        """Connects a user at their Jellyfin Quick Connect sign-in, with the same approved secret (Jellyfin keeps
        an approved secret's answer until it expires). Returns the Seerr name. A 403 means the Jellyfin user is
        not imported in Seerr. Raises SeerrError on any failure."""
        r = await self._seerr("POST", "/auth/jellyfin/quickconnect/authenticate", json={"secret": secret})
        if r.status_code == 403:
            raise SeerrError("Your Jellyfin user is not in Seerr yet. Ask the Seerr admin to import it.", 403,
                             "seerr.notImported")
        if r.status_code >= 500:
            raise SeerrError(f"Seerr answered with an error ({r.status_code})", 502, "seerr.error", http=r.status_code)
        if r.status_code >= 400:
            raise SeerrError(f"Seerr refused the Jellyfin sign-in ({r.status_code})", 502, "seerr.refused",
                             http=r.status_code)
        return self._store(user, r)

    async def start_jellyfin(self, user: str) -> tuple[str, str]:
        """A new Quick Connect code, started by Seerr on its own Jellyfin: returns (handle, code). The secret stays
        here; the user enters the code in a Jellyfin app and `poll_jellyfin` finishes the connect."""
        self._prune()
        r = await self._seerr("POST", "/auth/jellyfin/quickconnect/initiate")
        if r.status_code >= 500:
            raise SeerrError(f"Seerr answered with an error ({r.status_code})", 502, "seerr.error", http=r.status_code)
        if r.status_code >= 400:
            raise SeerrError("Seerr could not start Quick Connect. Is Seerr set up with Jellyfin, with Quick Connect"
                             " on?", 502, "seerr.quickConnectOff")
        try:
            body = r.json()
            code, secret = str(body["code"]), str(body["secret"])
        except (ValueError, KeyError, TypeError):
            raise SeerrError("Seerr sent an unreadable answer", 502, "seerr.unreadable") from None
        for old in [h for h, (u, _, _) in self.qc.items() if u == user]:
            self.qc.pop(old, None)
        handle = secrets.token_urlsafe(16)
        self.qc[handle] = (user, secret, self.clock())
        return handle, code

    async def poll_jellyfin(self, user: str, handle: str) -> str | None:
        """None while the code is not approved yet; once it is, signs in and returns the Seerr name."""
        pending = self.qc.get(handle)
        if not pending or pending[0] != user:          # unknown, or someone else's: left alone
            raise SeerrError("Unknown or foreign connect attempt", 400, "seerr.badAttempt")
        _, secret, created = pending
        if self.clock() - created > self.pin_ttl:
            self.qc.pop(handle, None)
            raise SeerrError("The connect attempt expired", 400, "seerr.attemptExpired")
        r = await self._seerr("GET", "/auth/jellyfin/quickconnect/check", params={"secret": secret})
        if r.status_code == 404:                        # Seerr or Jellyfin already forgot it
            self.qc.pop(handle, None)
            raise SeerrError("The connect attempt expired", 400, "seerr.attemptExpired")
        if r.status_code >= 400:
            raise SeerrError(f"Seerr answered with an error ({r.status_code})", 502, "seerr.error", http=r.status_code)
        try:
            approved = bool(r.json().get("authenticated"))
        except (ValueError, AttributeError):
            raise SeerrError("Seerr sent an unreadable answer", 502, "seerr.unreadable") from None
        if not approved:
            return None
        if self.qc.pop(handle, None) is None:           # another poll claimed it meanwhile: it signs in, not us
            return None
        try:
            return await self.sign_in_jellyfin(user, secret)
        except SeerrError as e:
            # The JS keeps polling on these codes (TRANSIENT in static/js/seerr.js): keep the attempt for the retry.
            if e.code in _TRANSIENT and not any(u == user for u, _, _ in self.qc.values()):
                self.qc[handle] = (user, secret, created)
            raise

    def _store(self, user: str, r: httpx.Response) -> str:
        """Keeps the session cookie of a successful Seerr sign-in for this user. Returns the Seerr name."""
        cookie = r.cookies.get(COOKIE)
        if not cookie:
            raise SeerrError("Seerr did not start a session", 502, "seerr.noSession")
        try:
            data = r.json()
        except ValueError:
            data = {}
        name = _name(data if isinstance(data, dict) else {})
        with db.session(self.db_path) as c:
            c.execute("INSERT INTO seerr_sessions(user_id, cookie, seerr_name, connected_at, expired) VALUES(?,?,?,?,0)"
                      " ON CONFLICT(user_id) DO UPDATE SET cookie=excluded.cookie, seerr_name=excluded.seerr_name,"
                      " connected_at=excluded.connected_at, expired=0", (user, cookie, name, now_iso()))
        self.invalidate(user)
        return name

    async def disconnect(self, user: str) -> None:
        row = self._row(user)
        with db.session(self.db_path) as c:
            c.execute("DELETE FROM seerr_sessions WHERE user_id=?", (user,))
        self.invalidate(user)
        if row and not row["expired"]:
            try:                                        # best effort: end the session on Seerr too
                await self._seerr("POST", "/auth/logout", cookie=row["cookie"])
            except SeerrError:
                pass

    # ---- statuses and requests
    async def statuses(self, user: str) -> dict[int, str]:
        """{tmdb id: requested | available} for every film Seerr knows (others are `none`), cached an hour."""
        hit = self._cache.get(user)
        if hit and hit[1] > self.clock():
            return hit[0]
        lock = self._locks.setdefault(user, asyncio.Lock())
        async with lock:
            hit = self._cache.get(user)
            if hit and hit[1] > self.clock():
                return hit[0]
            cookie = self._cookie(user)
            out: dict[int, str] = {}
            skip = 0
            for _ in range(MAX_PAGES):
                r = await self._seerr("GET", "/media", cookie=cookie,
                                      params={"take": PAGE_SIZE, "skip": skip, "filter": "all"})
                if r.status_code in (401, 403):
                    self._expire(user)
                    raise SessionExpired()
                if r.status_code >= 400:
                    raise SeerrError(f"Seerr answered with an error ({r.status_code})", 502, "seerr.error", http=r.status_code)
                try:
                    data = r.json()
                    results = data.get("results") or []
                    total = int((data.get("pageInfo") or {}).get("results") or 0)
                except (ValueError, AttributeError, TypeError):
                    raise SeerrError("Seerr sent an unreadable answer", 502, "seerr.unreadable") from None
                for m in results:
                    if not isinstance(m, dict) or m.get("mediaType") != "movie":
                        continue
                    try:
                        tid = int(m.get("tmdbId") or 0)
                    except (TypeError, ValueError):
                        continue
                    state = state_of(m.get("status"))
                    if tid > 0 and state != NONE:
                        out[tid] = state
                skip += len(results)
                if not results or skip >= total:
                    break
            self._cache[user] = (out, self.clock() + self.ttl)
            return out

    async def request(self, user: str, tmdb_id: int) -> str:
        """Ask Seerr for the film as this user. Returns the new state (409, already requested, counts as done)."""
        state, _ = await self._request(user, tmdb_id)
        return state

    async def _request(self, user: str, tmdb_id: int) -> tuple[str, bool]:
        """(new state, whether Seerr already had the request: its 409)."""
        cookie = self._cookie(user)
        r = await self._seerr("POST", "/request", cookie=cookie, json={"mediaType": "movie", "mediaId": int(tmdb_id)})
        if r.status_code == 401:
            self._expire(user)
            raise SessionExpired()
        if r.status_code == 403:
            raise CannotRequest()
        if r.status_code >= 400 and r.status_code != 409:
            raise SeerrError(f"Seerr answered with an error ({r.status_code})", 502, "seerr.error", http=r.status_code)
        self.invalidate(user)
        state = REQUESTED
        if r.status_code != 409:
            try:
                media = (r.json() or {}).get("media") or {}
                if state_of(media.get("status")) == AVAILABLE:
                    state = AVAILABLE
            except (ValueError, AttributeError):
                pass
        return state, r.status_code == 409

    async def request_many(self, user: str, tmdb_ids: list[int]) -> tuple[list[dict], str | None]:
        """Requests each film in turn as this user. Films Seerr already has requested or available are skipped
        (one statuses read decides it, before anything is sent). Stops at SessionExpired or CannotRequest: that
        film is an error and the rest stay not_attempted. Returns ([{"tmdb_id", "result", "code"?}], stop code)."""
        have = await self.statuses(user)        # raises NotConnected / SessionExpired / SeerrError before any request
        results: list[dict] = []
        stopped: str | None = None
        for tid in tmdb_ids:
            if stopped:
                results.append({"tmdb_id": tid, "result": NOT_ATTEMPTED})
                continue
            state = have.get(tid, NONE)
            if state == AVAILABLE:
                results.append({"tmdb_id": tid, "result": SKIPPED_AVAILABLE})
                continue
            if state == REQUESTED:
                results.append({"tmdb_id": tid, "result": SKIPPED_REQUESTED})
                continue
            try:
                new, already = await self._request(user, tid)
            except (SessionExpired, CannotRequest) as e:
                results.append({"tmdb_id": tid, "result": ERROR, "code": e.code})
                stopped = e.code
            except SeerrError as e:
                results.append({"tmdb_id": tid, "result": ERROR, "code": e.code})
            else:
                if already:
                    results.append({"tmdb_id": tid, "result": SKIPPED_REQUESTED})
                else:
                    results.append({"tmdb_id": tid, "result": REQUESTED, "status": new})
        return results, stopped
