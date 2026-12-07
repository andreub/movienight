"""Jellyfin: sign in with a user name and password or with Quick Connect (the app login, whose token also
reads the library when no password is configured), read the movie
library, mark items played, fetch images, and start a movie on another Jellyfin client (remote control).
Mirrors plex.py and returns the same normalised item dict. Tokens and passwords are never logged and never
put in a URL (they travel in the Authorization header only).

Endpoints (Jellyfin 12.4 API, also present in 10.8-10.11 unless noted):
  GET    /System/Info/Public                      server id, name, version (no auth)
  POST   /Users/AuthenticateByName                {"Username", "Pw"} -> AccessToken, User.Id, ServerId
  POST   /QuickConnect/Initiate                   -> {Secret, Code} (no token; GET on 10.8; 401 = turned off)
  GET    /QuickConnect/Connect?secret=...         -> {Authenticated}; 404 = unknown or expired
  POST   /Users/AuthenticateWithQuickConnect      {"Secret"} -> same answer as AuthenticateByName
  POST   /Sessions/Logout                         ends the session of the token that calls it
  GET    /Items?userId=...&includeItemTypes=Movie&recursive=true&fields=...   paged with startIndex/limit
  POST   /UserPlayedItems/{itemId}?userId=...     mark played (10.9+); DELETE = unplayed
  POST   /Users/{userId}/PlayedItems/{itemId}     same on 10.8 (kept, obsolete, on newer servers)
  GET    /Items/{itemId}/Images/{Primary|Backdrop}?maxWidth=&maxHeight=&quality=
  GET    /Sessions?controllableByUserId=...       open clients this user may remote-control
  POST   /Sessions/{sessionId}/Playing?playCommand=PlayNow&itemIds=...   start a movie there (204 = queued)
  web:   <base>/web/#/details?id=<itemId>&serverId=<serverId>
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote

import httpx

API_TIMEOUT = httpx.Timeout(20.0, connect=5.0)
PLAYED_TIMEOUT = httpx.Timeout(10.0, connect=4.0)
SESSION_TIMEOUT = httpx.Timeout(8.0, connect=4.0)
PLAY_CONFIRM_SECONDS = 8.0      # how long to wait for the client to report the new item (else: "sent")
PLAY_POLL_SECONDS = 1.0
PAGE_SIZE = 200
SERVER_PREFIX = "jf:"          # media_servers.id = "jf:<ServerId>"
FIELDS = ",".join(["ProviderIds", "OriginalTitle", "Overview", "Taglines", "Genres", "People",
                   "ProductionLocations", "DateCreated", "MediaStreams"])


class AuthError(Exception):
    """The server refused the configured user name or password (the message is safe to show)."""


def _quote_value(v: str) -> str:
    return str(v).replace("\\", "").replace('"', "")


def auth_header(device_id: str, token: str | None = None) -> dict:
    """The `Authorization: MediaBrowser ...` header every Jellyfin request carries."""
    parts = {"Client": "MovieNight", "Device": "MovieNight", "DeviceId": device_id, "Version": "1.0"}
    if token:
        parts["Token"] = token
    value = "MediaBrowser " + ", ".join(f'{k}="{_quote_value(v)}"' for k, v in parts.items())
    return {"Authorization": value, "Accept": "application/json"}


def server_key(server_id: str) -> str:
    return SERVER_PREFIX + server_id


def raw_server_id(server_key_: str) -> str:
    return server_key_[len(SERVER_PREFIX):] if server_key_.startswith(SERVER_PREFIX) else server_key_


async def server_info(client: httpx.AsyncClient, base: str) -> dict:
    """{"id", "name", "version"} from the public system info (no credentials sent)."""
    r = await client.get(base + "/System/Info/Public", headers={"Accept": "application/json"}, timeout=API_TIMEOUT)
    r.raise_for_status()
    d = r.json()
    return {"id": str(d.get("Id") or ""), "name": d.get("ServerName") or "Jellyfin", "version": d.get("Version") or ""}


async def authenticate(client: httpx.AsyncClient, base: str, device_id: str, user: str, password: str) -> dict:
    """Sign in; returns {"token", "user_id", "name", "server_id"}. Raises AuthError on bad credentials."""
    r = await client.post(base + "/Users/AuthenticateByName", json={"Username": user, "Pw": password},
                          headers=auth_header(device_id), timeout=API_TIMEOUT)
    if r.status_code in (400, 401, 403):
        raise AuthError("Jellyfin rejected the user name or password (MOVIENIGHT_JELLYFIN_USER/PASSWORD)")
    r.raise_for_status()
    return _signed_in(r.json(), user)


def _signed_in(d: dict, fallback_name: str = "") -> dict:
    """An AuthenticationResult -> {"token", "user_id", "name", "server_id"}."""
    u = d.get("User") or {}
    token = d.get("AccessToken") or ""
    if not token or not u.get("Id"):
        raise AuthError("Jellyfin answered the sign-in without a token")
    return {"token": token, "user_id": str(u["Id"]), "name": u.get("Name") or fallback_name,
            "server_id": str(d.get("ServerId") or u.get("ServerId") or "")}


# --------------------------------------------------------------------------- Quick Connect (app login)
# The secret is the one credential here that travels in a URL (the API takes it as a query parameter);
# it is short-lived, single use, and httpx request logging is turned off (app.py).

class QuickConnectOff(AuthError):
    """Quick Connect is turned off on the Jellyfin server (Dashboard > General)."""


async def quick_connect_initiate(client: httpx.AsyncClient, base: str, device_id: str) -> dict:
    """A new request: {"secret", "code"}. The code is what the user types in Jellyfin; the secret stays here."""
    h = auth_header(device_id)
    r = await client.post(base + "/QuickConnect/Initiate", headers=h, timeout=API_TIMEOUT)
    if r.status_code in (404, 405):                 # Jellyfin 10.8: GET
        r = await client.get(base + "/QuickConnect/Initiate", headers=h, timeout=API_TIMEOUT)
    if r.status_code in (401, 403):
        raise QuickConnectOff("Quick Connect is turned off on the Jellyfin server")
    r.raise_for_status()
    d = r.json()
    secret, code = str(d.get("Secret") or ""), str(d.get("Code") or "")
    if not secret or not code:
        raise AuthError("Jellyfin answered Quick Connect without a code")
    return {"secret": secret, "code": code}


async def quick_connect_approved(client: httpx.AsyncClient, base: str, device_id: str, secret: str) -> bool:
    """Whether the user entered the code yet. Raises httpx.HTTPStatusError (404 = unknown or expired)."""
    r = await client.get(base + "/QuickConnect/Connect", params={"secret": secret},
                         headers=auth_header(device_id), timeout=API_TIMEOUT)
    r.raise_for_status()
    return bool(r.json().get("Authenticated"))


async def quick_connect_sign_in(client: httpx.AsyncClient, base: str, device_id: str, secret: str) -> dict:
    """Trade an approved secret for a session: same answer as `authenticate`. Raises AuthError if refused."""
    r = await client.post(base + "/Users/AuthenticateWithQuickConnect", json={"Secret": secret},
                          headers=auth_header(device_id), timeout=API_TIMEOUT)
    if r.status_code in (400, 401, 403, 404):
        raise AuthError("Jellyfin did not accept the Quick Connect code")
    r.raise_for_status()
    return _signed_in(r.json())


async def logout(client: httpx.AsyncClient, base: str, device_id: str, token: str) -> None:
    """End this token's session on the server (so a login leaves no device behind)."""
    r = await client.post(base + "/Sessions/Logout", headers=auth_header(device_id, token), timeout=API_TIMEOUT)
    r.raise_for_status()


# --------------------------------------------------------------------------- library

def _resolution(it: dict) -> str | None:
    w = h = 0
    for s in it.get("MediaStreams") or []:
        if s.get("Type") == "Video":
            w, h = max(w, int(s.get("Width") or 0)), max(h, int(s.get("Height") or 0))
    if not (w or h):
        w, h = int(it.get("Width") or 0), int(it.get("Height") or 0)
    if not (w or h):
        return None
    if w >= 3200 or h >= 2000:
        return "4k"
    if w >= 1800 or h >= 1000:
        return "1080"
    if w >= 1200 or h >= 700:
        return "720"
    return "sd"


_ISO_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})")


def _iso(value) -> str | None:
    m = _ISO_RE.match(str(value or ""))
    return m.group(1) + "Z" if m else None


def parse_item(it: dict) -> dict:
    """A Jellyfin BaseItemDto (movie) -> the same dict as plex.parse_item."""
    item_id = str(it.get("Id") or "")
    ids = {str(k).lower(): str(v) for k, v in (it.get("ProviderIds") or {}).items() if v}
    tmdb = ids.get("tmdb")
    imdb = ids.get("imdb") or None
    ud = it.get("UserData") or {}
    views = int(ud.get("PlayCount") or 0)
    if ud.get("Played") and views == 0:
        views = 1
    ticks = it.get("RunTimeTicks")
    rating = it.get("CommunityRating")
    people = it.get("People") or []
    image_tags = it.get("ImageTags") or {}
    return {
        "rating_key": item_id,
        "title": it.get("Name") or "",
        "original_title": it.get("OriginalTitle") or it.get("Name") or "",
        "year": it.get("ProductionYear"),
        "tmdb_id": int(tmdb) if tmdb and tmdb.isdigit() else None,
        "imdb_id": imdb,
        "summary": it.get("Overview") or "",
        "tagline": (it.get("Taglines") or [""])[0] or "",
        "duration_min": round(ticks / 600_000_000) if isinstance(ticks, (int, float)) and ticks else None,
        "rating": float(rating) if isinstance(rating, (int, float)) else None,
        "view_count": views,
        "last_viewed_at": _iso(ud.get("LastPlayedDate")) if views > 0 else None,
        "added_at": _iso(it.get("DateCreated")),
        "thumb": f"/Items/{quote(item_id, safe='')}/Images/Primary" if image_tags.get("Primary") else None,
        "art": f"/Items/{quote(item_id, safe='')}/Images/Backdrop" if it.get("BackdropImageTags") else None,
        "genres": [g for g in it.get("Genres") or [] if g],
        "directors": [p["Name"] for p in people if p.get("Type") == "Director" and p.get("Name")],
        "roles": [p["Name"] for p in people if p.get("Type") == "Actor" and p.get("Name")][:12],
        "countries": [c for c in it.get("ProductionLocations") or [] if c],
        "resolution": _resolution(it),
        "guid": None,                        # Plex-only (same item shape)
    }


async def fetch_movies(client: httpx.AsyncClient, base: str, device_id: str, token: str, user_id: str,
                       progress=None) -> list[dict]:
    """Every movie the user can see, with their played state. Raises httpx errors (401 = token gone)."""
    items: list[dict] = []
    start = 0
    while True:
        r = await client.get(base + "/Items", params={
            "userId": user_id, "includeItemTypes": "Movie", "recursive": "true", "fields": FIELDS,
            "enableUserData": "true", "enableImageTypes": "Primary,Backdrop", "imageTypeLimit": 1,
            "sortBy": "SortName", "sortOrder": "Ascending", "startIndex": start, "limit": PAGE_SIZE,
            "enableTotalRecordCount": "true",
        }, headers=auth_header(device_id, token), timeout=API_TIMEOUT)
        r.raise_for_status()
        d = r.json()
        batch = d.get("Items") or []
        items.extend(parse_item(m) for m in batch
                     if m.get("Id") and m.get("Type", "Movie") == "Movie" and m.get("LocationType") != "Virtual")
        total = int(d.get("TotalRecordCount") or 0)
        start += len(batch)
        if progress:
            progress(len(items), max(total, len(items)))
        if not batch or start >= total:
            break
    return items


async def _played(client: httpx.AsyncClient, method: str, base: str, device_id: str, token: str,
                  user_id: str, item_id: str) -> None:
    h = auth_header(device_id, token)
    item = quote(str(item_id), safe="")
    r = await client.request(method, f"{base}/UserPlayedItems/{item}", params={"userId": user_id} if user_id else None,
                             headers=h, timeout=PLAYED_TIMEOUT)
    if r.status_code == 404 and user_id:      # Jellyfin 10.8 and older: the user id is in the path
        r = await client.request(method, f"{base}/Users/{quote(user_id, safe='')}/PlayedItems/{item}",
                                 headers=h, timeout=PLAYED_TIMEOUT)
    r.raise_for_status()


async def mark_played(client: httpx.AsyncClient, base: str, device_id: str, token: str, user_id: str,
                      item_id: str) -> None:
    await _played(client, "POST", base, device_id, token, user_id, item_id)


async def mark_unplayed(client: httpx.AsyncClient, base: str, device_id: str, token: str, user_id: str,
                        item_id: str) -> None:
    await _played(client, "DELETE", base, device_id, token, user_id, item_id)


def web_url(base: str, server_id: str, item_id: str) -> str:
    return (f"{base.rstrip('/')}/web/#/details?id={quote(str(item_id), safe='')}"
            f"&serverId={quote(raw_server_id(server_id), safe='')}")


async def fetch_image(client: httpx.AsyncClient, base: str, token: str, device_id: str,
                      path: str, width: int, height: int) -> tuple[bytes, str] | None:
    if not path.startswith("/Items/"):
        return None
    try:
        r = await client.get(base + path, params={"maxWidth": width, "maxHeight": height, "quality": 90},
                             headers=auth_header(device_id, token), timeout=API_TIMEOUT)
    except httpx.HTTPError:
        return None
    ctype = r.headers.get("content-type", "")
    if r.status_code == 200 and ctype.startswith("image/") and r.content:
        return r.content, ctype.split(";")[0]
    return None


# --------------------------------------------------------------------------- remote play

@dataclass(frozen=True, slots=True)
class Session:
    """An open Jellyfin client that can be told to play a movie. `device_id` is stable across reconnects
    (the session `id` is not), so it is the id the web UI sees."""
    id: str
    device_id: str
    name: str
    product: str


def parse_session(s: dict, own_device_id: str) -> Session | None:
    """A SessionInfoDto -> Session when the client accepts remote commands and plays video, else None.
    A suspended client (e.g. the Tizen app left in the background) stays listed without those capabilities."""
    sid, device_id = str(s.get("Id") or ""), str(s.get("DeviceId") or "")
    if not sid or not device_id or device_id == own_device_id:
        return None
    if not s.get("SupportsRemoteControl") or "Video" not in (s.get("PlayableMediaTypes") or []):
        return None
    product = str(s.get("Client") or "Jellyfin")
    return Session(id=sid, device_id=device_id, name=str(s.get("DeviceName") or product), product=product)


async def _sessions_raw(client: httpx.AsyncClient, base: str, device_id: str, token: str, user_id: str) -> list[dict]:
    r = await client.get(base + "/Sessions", params={"controllableByUserId": user_id},
                         headers=auth_header(device_id, token), timeout=SESSION_TIMEOUT)
    r.raise_for_status()
    body = r.json()
    return body if isinstance(body, list) else []


async def get_sessions(client: httpx.AsyncClient, base: str, device_id: str, token: str,
                       user_id: str) -> list[Session]:
    """Clients the user can start a movie on, one per device (its most recently active session), sorted by
    name. Raises httpx errors (401 = token gone)."""
    raw = await _sessions_raw(client, base, device_id, token, user_id)
    by_device: dict[str, Session] = {}
    for s in sorted(raw, key=lambda s: str(s.get("LastActivityDate") or ""), reverse=True):
        session = parse_session(s, device_id)
        if session and session.device_id not in by_device:
            by_device[session.device_id] = session
    return sorted(by_device.values(), key=lambda s: s.name.lower())


def _now_playing(sessions: list[dict], session_id: str) -> tuple[str, int, bool] | None:
    """(item id, position ticks, paused) the session is playing, or None."""
    s = next((s for s in sessions if s.get("Id") == session_id), None)
    item = (s or {}).get("NowPlayingItem") or {}
    if not item.get("Id"):
        return None
    state = (s or {}).get("PlayState") or {}
    return str(item["Id"]), int(state.get("PositionTicks") or 0), bool(state.get("IsPaused"))


def _started(before: tuple[str, int, bool] | None, after: tuple[str, int, bool] | None) -> bool:
    """Whether the session is playing something new: another item (a server with cinema intros plays a
    preroll first), the same one from an earlier position (it restarted), or the same one that was paused
    or still at the very start and is now running."""
    if after is None:
        return False
    if before is None or after[0] != before[0]:
        return True
    if after[1] < before[1]:
        return True
    return (before[2] or before[1] == 0) and not after[2] and after[1] > before[1]


async def play_now(client: httpx.AsyncClient, base: str, device_id: str, token: str, user_id: str,
                   session: Session, item_id: str) -> Literal["playing", "sent"]:
    """Tell the client to play the movie. "playing" once it reports something new playing; "sent" when the
    server accepted the command but the client has not confirmed yet (a cold TV app can be slow). Raises httpx
    errors from the PlayNow call (401 = token gone, 404 = session gone)."""
    before = _now_playing(await _sessions_raw(client, base, device_id, token, user_id), session.id)
    r = await client.post(f"{base}/Sessions/{quote(session.id, safe='')}/Playing",
                          params={"playCommand": "PlayNow", "itemIds": item_id},
                          headers=auth_header(device_id, token), timeout=SESSION_TIMEOUT)
    r.raise_for_status()
    deadline = time.monotonic() + PLAY_CONFIRM_SECONDS
    while (left := deadline - time.monotonic()) > 0:
        await asyncio.sleep(min(PLAY_POLL_SECONDS, left))
        left = deadline - time.monotonic()
        if left <= 0:
            break
        try:                                    # one slow poll must not stretch the overall wait
            sessions = await asyncio.wait_for(_sessions_raw(client, base, device_id, token, user_id), left)
        except (httpx.HTTPError, TimeoutError):
            continue
        if _started(before, _now_playing(sessions, session.id)):
            return "playing"
    return "sent"
