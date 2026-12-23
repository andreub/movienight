"""FastAPI application: JSON API + static frontend."""
from __future__ import annotations

import asyncio
import html
import io
import json
import logging
import os
import random
import secrets
import sys
import time
import zipfile
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

import httpx
from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictInt

from . import ai_taste, auth, cast, chat, completion, db, i18n, jellyfin, letterboxd as lb, lbexport, library, plex, queries, seenpush, seerr, servers, tags as lbtags, version
from .config import Config, login_key
from .sync import JELLYFIN_SIGN_IN, JELLYFIN_UNSET, SyncManager, history_token, plex_token, tmdb_counts
from .util import now_iso, safe_error

log = logging.getLogger("movienight")
STATIC_DIR = Path(__file__).parent / "static"
SEERR_AT_SIGN_IN_TIMEOUT = 3.0     # seconds the sign-in waits for Seerr at most
_PKG_DIR = Path(__file__).parent
_APP_VERSION: str | None = None


def _app_version() -> str:
    global _APP_VERSION
    if _APP_VERSION is None:  # read the code once per process
        _APP_VERSION = version.compute_version(_PKG_DIR)
    return _APP_VERSION
MAX_UPLOAD = lb.MAX_ZIP_BYTES


class Problem(HTTPException):
    """An API error the web UI words in its own language: `code` (catalogue `apiError.<code>`) and `params`.
    `detail` stays the English text, for other clients and for pages loaded before the catalogue knew the code."""

    def __init__(self, status: int, code: str, detail: str, **params):
        super().__init__(status, detail)
        self.code = code
        self.params = params


class SyncBody(BaseModel):
    what: Literal["all", "plex", "jellyfin", "letterboxd", "tmdb"] = "all"   # plex/jellyfin = the selected server


class PlayBody(BaseModel):
    player_id: str = Field(min_length=1, max_length=200)
    server_id: str = Field(min_length=1, max_length=200)
    rating_key: str = Field(min_length=1, max_length=40)


@dataclass(frozen=True, slots=True)
class JellyfinLogin:
    """What a remote-play call to one Jellyfin server needs (from media_servers and meta)."""
    server_id: str
    base: str
    token: str
    device_id: str
    user_id: str


class DismissBody(BaseModel):
    days: int = Field(default=30, ge=0, le=3650)


def _int_vote(v):
    if type(v) is not int:      # JSON true / 1.0 / "1" equal 1, so a Literal alone (even strict) takes them
        raise ValueError("a vote is 2, 1, -1 or 0")
    return v


# 2 love (a favourite), 1 thumb up, -1 thumb down, 0 clears the vote
Vote = Annotated[Literal[2, 1, -1, 0], BeforeValidator(_int_vote)]
# a path id that fits SQLite's INTEGER (a bigger one raised OverflowError: 500); 422 outside it
Id = Annotated[int, PathParam(ge=1, le=2**63 - 1)]


class VoteBody(BaseModel):
    vote: Vote


class SeenBody(BaseModel):
    model_config = ConfigDict(strict=True)      # "seen": 1 or "yes" is not a boolean
    seen: bool
    vote: Vote | None = None    # also set (or with 0, clear) the vote in the same transaction


class SeerrRequestsBody(BaseModel):
    # TMDB ids of films to request in one go: integers only (no "603", no 603.0), 1 to seerr.MAX_BULK of them
    tmdb_ids: list[Annotated[StrictInt, Field(ge=1, le=2**63 - 1)]] = Field(min_length=1, max_length=seerr.MAX_BULK)


class ServerBody(BaseModel):
    enabled: bool


def _star(v):
    """A Letterboxd rating: 0.5 to 5 in half stars, or None (no rating). A number, not "4.5" or true."""
    if v is None:
        return None
    if type(v) not in (int, float) or not 0.5 <= v <= 5 or (v * 2) != int(v * 2):
        raise ValueError("a rating is 0.5 to 5 in half stars, or null")
    return float(v)


Star = Annotated[float | None, BeforeValidator(_star)]


class ExportSettings(BaseModel):
    """How seen marks go to Letterboxd's CSV import (lbexport). Fields left out keep their stored value."""
    model_config = ConfigDict(extra="forbid")
    mode: Literal["watched", "rate"] = "watched"
    love: Star = None
    up: Star = None
    down: Star = None


class ExportBody(ExportSettings):
    """A CSV export: `all` takes films sent before too; the settings fields are the ones the page shows, so the file
    is what the user chose there even if another tab saved others meanwhile (fields left out: the stored ones)."""
    all: bool = Field(default=False, strict=True)


class UserBody(BaseModel):
    username: str = Field(min_length=1, max_length=60, pattern=r"^[A-Za-z0-9_-]+$")


def configure_logging() -> None:
    """Let the app's own loggers (movienight.*) print INFO to stdout: uvicorn only sets up its own loggers,
    so without this `docker logs` shows no sync/push lines. MOVIENIGHT_LOG_LEVEL overrides (default INFO)."""
    level = getattr(logging, (os.environ.get("MOVIENIGHT_LOG_LEVEL") or "INFO").strip().upper(), logging.INFO)
    pkg = logging.getLogger("movienight")
    pkg.setLevel(level)
    if not logging.getLogger().handlers and not pkg.handlers:
        h = logging.StreamHandler(sys.stdout)
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        pkg.addHandler(h)
        pkg.propagate = False


def create_app(cfg: Config | None = None, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    configure_logging()
    cfg = cfg or Config.from_env()
    media = servers.backend(cfg)
    for noisy in ("httpx", "httpcore"):          # request URLs may contain credentials
        logging.getLogger(noisy).setLevel(logging.WARNING)

    owner_cache: dict = {"at": 0.0, "value": ""}

    def _invalidate_owner() -> None:
        owner_cache["at"] = 0.0

    def _jellyfin_owner() -> str:
        """The library's Jellyfin account (user id), or "" while unclaimed (or claimed for another login or
        another server). Cached for 2 s: it is asked on every request."""
        now = time.monotonic()
        if owner_cache["at"] and now - owner_cache["at"] < 2.0:
            return owner_cache["value"]
        with db.session(cfg.db_path) as c:
            owner_cache["value"] = app.state.sync.library_account(c)
        owner_cache["at"] = now
        return owner_cache["value"]

    async def _login_adopt(user: dict) -> bool:
        try:
            return await app.state.sync.adopt_jellyfin_token(user) == "adopted"
        finally:
            _invalidate_owner()

    async def _seerr_at_sign_in(subject: str, secret: str) -> None:
        try:
            await asyncio.wait_for(app.state.seerr.sign_in_jellyfin(subject, secret), SEERR_AT_SIGN_IN_TIMEOUT)
        except TimeoutError:
            log.info("Seerr not connected at sign-in: no answer within %ss", SEERR_AT_SIGN_IN_TIMEOUT)
        except seerr.SeerrError as e:                        # best effort: the sign-in itself goes on
            log.info("Seerr not connected at sign-in: %s", e)
        except Exception as e:  # noqa: BLE001 - Seerr must never block the sign-in
            log.warning("Seerr not connected at sign-in: %s", type(e).__name__)
        else:
            log.info("Seerr connected at sign-in")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        cfg.image_dir.mkdir(parents=True, exist_ok=True)
        db.migrate(cfg.db_path)
        with db.session(cfg.db_path) as c:
            wiped = db.switch_media_server(c, cfg.media_server)
        if wiped:
            log.warning("media server changed from %s to %s: library, dismissals and %s settings deleted;"
                        " seen marks, votes and Letterboxd data kept", wiped, cfg.media_server, wiped)
            for f in cfg.image_dir.glob("*.img"):     # cached by movie id, and the ids start over
                f.unlink(missing_ok=True)
        http = httpx.AsyncClient(transport=transport, follow_redirects=False,
                                 timeout=httpx.Timeout(20.0, connect=5.0))
        engine = library.Engine(lambda: db.connect(cfg.db_path), media)
        sync = SyncManager(cfg, http, engine)
        app.state.http, app.state.engine, app.state.sync = http, engine, sync
        seerr_http = seerr.new_client(transport) if cfg.seerr_configured else None   # cookie-less, see seerr.py
        app.state.seerr = seerr.Accounts(seerr_http, cfg.seerr_url, cfg.db_path) if seerr_http else None
        methods = cfg.login_methods
        app.state.sessions = app.state.oidc = app.state.plex_login = app.state.jellyfin_login = None
        if cfg.login_required:       # with Jellyfin and no OIDC this fails closed (503), never open
            with db.session(cfg.db_path) as c:
                key = db.get_meta(c, "session_key")
                if not key:
                    key = secrets.token_hex(32)
                    db.set_meta(c, "session_key", key)
                cid = db.client_id(c)
                epoch, revoked = _session_state(c)
            app.state.sessions = auth.Sessions(bytes.fromhex(key), cfg.public_url.startswith("https://"),
                                               epoch, revoked, _save_session_state)
            if "oidc" in methods:
                app.state.oidc = auth.OIDC(cfg.oidc_issuer, cfg.oidc_client_id, cfg.public_url,
                                           cfg.oidc_allowed_subs, http)
            if "plex" in methods:
                app.state.plex_login = auth.PlexLogin(cfg.public_url, http, cid, plex)
            if "jellyfin" in methods:
                # Without MOVIENIGHT_JELLYFIN_USER/PASSWORD the first Quick Connect sign-in owns the app (as with
                # Plex) and its token reads the library; with no allow-list only that account gets in.
                app.state.jellyfin_login = auth.JellyfinLogin(
                    cfg.jellyfin_url, http, cfg.jellyfin_login_users, jellyfin, public_url=cfg.jellyfin_public_url,
                    owner=_jellyfin_owner, adopt=_login_adopt,
                    signed_in=_seerr_at_sign_in if app.state.seerr else None)
        try:
            with db.session(cfg.db_path) as conn:
                lb.import_dir(conn, cfg.letterboxd_dir)
        except Exception as e:  # noqa: BLE001
            log.warning("Letterboxd folder import failed: %s", safe_error(e))
        task = asyncio.create_task(sync.scheduler())
        app.state.jellyfin_refresh = None
        if cfg.media_server == "jellyfin" and cfg.jellyfin_configured:
            app.state.jellyfin_refresh = asyncio.create_task(sync.refresh_jellyfin_server())
        try:
            yield
        finally:
            task.cancel()
            if app.state.jellyfin_refresh:
                app.state.jellyfin_refresh.cancel()
            sync.cancel_history()
            await asyncio.to_thread(cast.close_all)
            if sync._task:
                sync._task.cancel()
            await http.aclose()
            if seerr_http:
                await seerr_http.aclose()

    def _session_state(c) -> tuple[int, dict[str, float]]:
        """The session epoch and the revoked session ids, as kept in meta (see auth.Sessions)."""
        try:
            epoch = int(db.get_meta(c, "session_epoch") or 0)
            revoked = json.loads(db.get_meta(c, "revoked_sessions") or "{}")
            return epoch, {str(k): float(v) for k, v in revoked.items()}
        except (ValueError, TypeError, AttributeError):
            return 0, {}

    def _save_session_state(epoch: int, revoked: dict[str, float]) -> None:
        with db.session(cfg.db_path) as c:
            db.set_meta(c, "session_epoch", str(epoch))
            db.set_meta(c, "revoked_sessions", json.dumps(revoked))

    app = FastAPI(title="MovieNight", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.cfg = cfg      # read by routers mounted from other modules (the chat's list_completions tool)

    # ---- helpers
    def conn():
        return db.connect(cfg.db_path)

    def texts(request: Request | None, st=None):
        """TMDB text in the request's UI language (i18n.py), for the JSON views."""
        lang = i18n.request_lang(request)
        if lang == i18n.DEFAULT:
            return i18n.ENGLISH
        return i18n.texts(st or engine().get(), conn, lang)

    def engine() -> library.Engine:
        return app.state.engine

    def sync_mgr() -> SyncManager:
        return app.state.sync

    # ---- error shape: always {"detail": "..."}, plus {"code", "params"} for the errors the web UI words itself
    @app.exception_handler(Problem)
    async def _problem(_: Request, exc: Problem):
        return JSONResponse({"detail": exc.detail, "code": exc.code, "params": exc.params}, status_code=exc.status_code,
                            headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(x) for x in first.get("loc", []) if x != "body" and x != "query")
        return JSONResponse({"detail": f"Invalid {loc or 'request'}: {first.get('msg', 'bad value')}"}, status_code=422)

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception):
        log.error("unhandled error: %s", safe_error(exc))
        return JSONResponse({"detail": "Internal server error", "code": "server.internal", "params": {}}, status_code=500)

    # ---- login (see auth.py): Plex account, Jellyfin Quick Connect and/or OIDC; nothing here runs when login is off
    # Also on the sign-in pages: "Add to Home Screen" from there must get the icon and the app window too.
    _HEAD_LINKS = ("<link rel=icon href='/static/favicon.svg'>"
                   "<link rel=apple-touch-icon sizes=180x180 href='/static/icons/apple-touch-icon.png'>"
                   "<link rel=manifest href='/manifest.webmanifest'>"
                   "<meta name=apple-mobile-web-app-capable content=yes>"
                   "<meta name=apple-mobile-web-app-title content=MovieNight>")

    def _page(title: str, body: str, status: int = 200, links: list[tuple[str, str]] | None = None,
              script: str = "", lang: str = i18n.DEFAULT) -> HTMLResponse:
        buttons = "".join(
            f"<p><a style='display:inline-block;min-width:240px;padding:14px 22px;border-radius:12px;"
            f"background:#f5b942;color:#14122b;font-weight:700;text-decoration:none' href='{html.escape(href)}'>"
            f"{html.escape(label)}</a></p>" for label, href in (links if links is not None else [(i18n.page_text(lang, "signin"), "/login")]))
        return HTMLResponse(
            f"<!doctype html><html lang={lang}><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)} · MovieNight</title>{_HEAD_LINKS}"
            "<body style='font:18px system-ui;background:#14122b;color:#f3efe6;display:grid;place-items:center;"
            "min-height:90vh;text-align:center;padding:24px;margin:0'>"
            "<style>a:focus-visible,button:focus-visible{outline:4px solid #f3efe6;outline-offset:4px}</style><main>"
            f"<h1>{html.escape(title)}</h1><p>{html.escape(body)}</p>{buttons}</main>"
            + (f"<script>{script}</script>" if script else ""),
            status_code=status, headers={"Cache-Control": "no-store"})

    # In the Android TV app (its WebView's user agent says MovieNightTV) the code sign-in comes first, focused.
    _TV_FIRST = ("if(/MovieNightTV/.test(navigator.userAgent)){const a=document.querySelector("
                 "'a[href^=\"/login/plex/tv\"],a[href^=\"/login/jellyfin\"]');"
                 "const first=document.querySelector('main p a');"
                 "if(a&&first){first.parentElement.before(a.parentElement);a.focus();}}")

    def _code_page(next_path: str, lang: str = i18n.DEFAULT, endpoint: str = "/login/plex/code",
                   go_key: str = "code.go", link_url: str = "https://plex.tv/link",
                   link_text: str = "plex.tv/link", digits: int = 4) -> HTMLResponse:
        """Sign in with a short code entered elsewhere (no typing on the TV itself): by default the Plex one,
        typed at plex.tv/link; `endpoint` serves POST (new code) and GET <endpoint>/<id> (poll)."""
        def js(key):
            return json.dumps(i18n.page_text(lang, key)).replace("<", "\\u003c")

        def tx(key):
            return html.escape(i18n.page_text(lang, key))

        blank = json.dumps("·" * digits, ensure_ascii=False)
        nxt = json.dumps(next_path).replace("<", "\\u003c")
        ep = json.dumps(endpoint).replace("<", "\\u003c")
        script = (
            f"const NEXT={nxt},EP={ep},BLANK={blank};const codeEl=document.getElementById('code'),msg=document.getElementById('msg'),"
            "again=document.getElementById('again');let timer=null;"
            "function fail(t){msg.textContent=t;again.hidden=false;again.focus();}"
            "async function start(){clearTimeout(timer);again.hidden=true;codeEl.textContent=BLANK;"
            f"msg.textContent={js('code.getting')};"
            "try{const r=await fetch(EP+'?next='+encodeURIComponent(NEXT),{method:'POST',credentials:'same-origin'});"
            f"const d=await r.json();if(!r.ok)return fail(d.detail||{js('code.cantGet')});"
            f"codeEl.textContent=d.code;msg.textContent={js('code.waiting')};poll(d.id);}}"
            f"catch(e){{fail({js('code.unreachable')});}}}}"
            "function poll(id){timer=setTimeout(async()=>{try{"
            "const r=await fetch(EP+'/'+encodeURIComponent(id),{credentials:'same-origin'});const d=await r.json();"
            f"if(d.status==='ok'){{msg.textContent={js('code.signedIn')};location.replace(d.next||'/');return;}}"
            "if(d.status==='pending'){poll(id);return;}"
            "codeEl.textContent=BLANK;"
            f"fail(d.status==='expired'?{js('code.expired')}:(d.detail||{js('code.failed')}));"
            "}catch(e){poll(id);}},2000);}"
            "again.onclick=start;start();")
        link = f"<a href='{html.escape(link_url)}' target=_blank rel=noopener>{html.escape(link_text)}</a>"
        return HTMLResponse(
            f"<!doctype html><html lang={lang}><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{tx('code.title')} · MovieNight</title>{_HEAD_LINKS}"
            "<body style='font:20px system-ui;background:#14122b;color:#f3efe6;display:grid;place-items:center;"
            "min-height:90vh;text-align:center;padding:24px;margin:0'>"
            "<style>a{color:#f5b942}a:focus-visible,button:focus-visible{outline:4px solid #f3efe6;outline-offset:4px}"
            "#code{font:700 clamp(64px,16vw,168px)/1.1 ui-monospace,Menlo,monospace;letter-spacing:.18em;"
            "color:#f5b942;margin:16px 0}</style><main>"
            f"<h1>{tx('code.title')}</h1>"
            f"<p>{html.escape(i18n.page_text(lang, go_key, link='{link}')).replace('{link}', link)}</p>"
            f"<p id=code aria-live=polite>{'·' * digits}</p><p id=msg role=status></p>"
            "<p><button id=again type=button hidden style='min-width:240px;padding:14px 22px;border:0;border-radius:12px;"
            f"background:#f5b942;color:#14122b;font:700 18px system-ui;cursor:pointer'>{tx('code.again')}</button></p>"
            f"<p><a href='/login?next={html.escape(quote(next_path, safe=''))}'>{tx('code.other')}</a></p></main>"
            f"<script>{script}</script>",
            headers={"Cache-Control": "no-store"})

    def _oidc_ready(st) -> bool:
        return st.oidc is not None and st.oidc.configured

    def _plex_owner_id() -> str:
        """The Plex account id that signed in as the owner (sessions of any other id are void)."""
        with db.session(cfg.db_path) as c:
            return db.get_meta(c, "plex_owner_id") or ""

    def _session_ok(st, session: auth.Session | None) -> bool:
        if session is None:
            return False
        kind, _, sub = session.sub.partition(":")
        if kind == "oidc":
            return _oidc_ready(st) and st.oidc.allows(sub)
        if kind == "plex":
            return st.plex_login is not None and auth.is_owner({"id": sub}, _plex_owner_id())
        if kind == "jellyfin":
            return st.jellyfin_login is not None and st.jellyfin_login.allows(sub, session.name)
        return False

    @app.middleware("http")
    async def _require_session(request: Request, call_next):
        st = request.app.state
        sessions = getattr(st, "sessions", None)
        path = request.url.path
        if sessions is None or path in auth.PUBLIC_PATHS or path.startswith(auth.PUBLIC_PREFIXES):
            return await call_next(request)
        if st.plex_login is None and st.jellyfin_login is None and not _oidc_ready(st):
            if cfg.media_server != "plex" and not cfg.oidc_issuer:
                return JSONResponse({"detail": "Login is not configured (set MOVIENIGHT_JELLYFIN_URL, or"
                                               " MOVIENIGHT_OIDC_ISSUER and MOVIENIGHT_OIDC_CLIENT_ID, or"
                                               " MOVIENIGHT_LOGIN=none)"}, status_code=503)
            return JSONResponse({"detail": "Login is not configured yet (MOVIENIGHT_OIDC_CLIENT_ID)"}, status_code=503)
        session = sessions.check(request.cookies.get(auth.SESSION_COOKIE))
        if not _session_ok(st, session):
            if path.startswith("/api/"):
                return JSONResponse({"detail": "Not signed in", "code": "auth.signedOut", "params": {}}, status_code=401)
            target = path + ("?" + request.url.query if request.url.query else "")
            return RedirectResponse("/login?next=" + quote(target, safe=""), status_code=303)
        request.state.session = session
        return await call_next(request)

    def _signed_in(st, session: auth.Session, next_path: str) -> RedirectResponse:
        res = RedirectResponse(next_path, status_code=303)
        res.set_cookie(auth.SESSION_COOKIE, st.sessions.sign(session.sub, session.name),
                       max_age=auth.SESSION_DAYS * 86400, **st.sessions.cookie_kwargs())
        return res

    @app.get("/login", include_in_schema=False)
    def login(request: Request, next: str = "/"):
        st = request.app.state
        lang = i18n.request_lang(request)
        tx = partial(i18n.page_text, lang)
        if st.sessions is None:
            return RedirectResponse("/", status_code=303)
        q = "?next=" + quote(auth.safe_next(next), safe="")
        links = []
        if st.plex_login is not None:
            links.append((tx("signin.plex"), "/login/plex" + q))
            links.append((tx("signin.tv"), "/login/plex/tv" + q))
        if st.jellyfin_login is not None:
            links.append((tx("signin.jellyfin"), "/login/jellyfin" + q))
        if _oidc_ready(st):
            links.append((tx("signin.with", name=cfg.oidc_name), "/login/oidc" + q))
        if not links:
            if cfg.media_server != "plex" and not cfg.oidc_issuer:
                return _page(tx("notConfigured"), tx("notConfigured.oidc"), 503, [], lang=lang)
            return _page(tx("notConfigured"), tx("notConfigured.client"), 503, [], lang=lang)
        return _page("MovieNight", tx("signin.text"), links=links, script=_TV_FIRST, lang=lang)

    @app.get("/login/oidc", include_in_schema=False)
    async def login_oidc(request: Request, next: str = "/"):
        st = request.app.state
        if not _oidc_ready(st):
            return RedirectResponse("/login", status_code=303)
        try:
            return RedirectResponse(await st.oidc.login_url(next), status_code=303)
        except Exception as e:  # noqa: BLE001
            log.error("login start failed: %s", safe_error(e))
            lang = i18n.request_lang(request)
            return _page(i18n.page_text(lang, "unavailable"), i18n.page_text(lang, "unavailable.provider"), 502,
                         lang=lang)

    @app.get("/login/callback", include_in_schema=False)
    async def login_callback(request: Request, state: str = "", code: str = ""):
        st = request.app.state
        if not _oidc_ready(st):
            return RedirectResponse("/", status_code=303)
        try:
            session, next_path = await st.oidc.finish(state, code)
        except auth.LoginError as e:
            lang = i18n.request_lang(request)
            return _page(i18n.page_text(lang, "failed"), i18n.login_error(lang, str(e)), 403, lang=lang)
        except Exception as e:  # noqa: BLE001
            log.error("login failed: %s", safe_error(e))
            lang = i18n.request_lang(request)
            return _page(i18n.page_text(lang, "failed"), i18n.page_text(lang, "failed.provider"), 502, lang=lang)
        return _signed_in(st, session, next_path)

    @app.get("/login/plex", include_in_schema=False)
    async def login_plex(request: Request, next: str = "/"):
        st = request.app.state
        if st.plex_login is None:
            return RedirectResponse("/login", status_code=303)
        try:
            return RedirectResponse(await st.plex_login.login_url(next), status_code=303)
        except Exception as e:  # noqa: BLE001
            log.error("plex login start failed: %s", safe_error(e))
            lang = i18n.request_lang(request)
            return _page(i18n.page_text(lang, "unavailable"), i18n.page_text(lang, "unavailable.plex"), 502, lang=lang)

    @app.get("/login/plex/callback", include_in_schema=False)
    async def login_plex_callback(request: Request, state: str = ""):
        st = request.app.state
        if st.plex_login is None:
            return RedirectResponse("/", status_code=303)
        try:
            account, token, next_path = await st.plex_login.finish(state)
            await _plex_admit(st, account, token)
        except auth.LoginError as e:
            lang = i18n.request_lang(request)
            return _page(i18n.page_text(lang, "failed"), i18n.login_error(lang, str(e)), 403, lang=lang)
        except Exception as e:  # noqa: BLE001
            log.error("plex login failed: %s", safe_error(e))
            lang = i18n.request_lang(request)
            return _page(i18n.page_text(lang, "failed"), i18n.page_text(lang, "failed.plex"), 502, lang=lang)
        return _signed_in(st, auth.Session("plex:" + account["id"], account["name"]), next_path)

    async def _plex_admit(st, account: dict, token: str) -> None:
        """Only the Plex account this MovieNight belongs to gets in (the first one owns it). Raises LoginError."""
        with db.session(cfg.db_path) as c:
            stored = plex_token(c, cfg)
            owner_id = db.get_meta(c, "plex_owner_id") or ""
        if not owner_id and stored and not cfg.plex_owner:
            # a library is already connected: the app belongs to that Plex account
            known = await plex.account(st.http, st.plex_login.client_id, stored)
            owner_id = (known or {}).get("id") or ""
        if cfg.plex_owner:
            allowed = auth.is_owner(account, cfg.plex_owner)
        elif owner_id:
            allowed = account["id"] == owner_id
        else:
            allowed = not stored          # nobody yet: the first sign-in becomes the owner
        if not allowed:
            raise auth.LoginError("This MovieNight belongs to another Plex account")
        if owner_id and account["id"] != owner_id:      # a new owner: the old owner's sessions end here
            st.sessions.revoke_all()
        with db.session(cfg.db_path) as c:
            db.set_meta(c, "plex_owner_id", account["id"])
            if not stored:
                library.set_plex_token(c, token, account["name"] or None)
        if not stored:
            sync_mgr().start("plex")

    @app.get("/login/plex/tv", include_in_schema=False)
    def login_plex_tv(request: Request, next: str = "/"):
        if request.app.state.plex_login is None:
            return RedirectResponse("/login", status_code=303)
        return _code_page(auth.safe_next(next), i18n.request_lang(request))

    @app.post("/login/plex/code", include_in_schema=False)
    async def login_plex_code(request: Request, next: str = "/"):
        """TV-style sign-in: a short code to type at plex.tv/link on a phone that is signed in to Plex."""
        st = request.app.state
        lang = i18n.request_lang(request)
        if st.plex_login is None:
            return JSONResponse({"detail": i18n.page_text(lang, "plexOff")}, status_code=404)
        try:
            started = await st.plex_login.start_code(next, request.client.host if request.client else "")
        except auth.TooManyCodes as e:
            return JSONResponse({"detail": i18n.login_error(lang, str(e))}, status_code=429)
        except Exception as e:  # noqa: BLE001
            log.error("plex code start failed: %s", safe_error(e))
            return JSONResponse({"detail": i18n.page_text(lang, "unavailable.plex")}, status_code=502)
        nonce = started.pop("nonce")
        res = JSONResponse(started, headers={"Cache-Control": "no-store"})
        res.set_cookie(auth.CODE_COOKIE, nonce, max_age=auth.CODE_SECONDS,
                       **{**st.sessions.cookie_kwargs(), "path": "/login/plex/code"})
        return res

    @app.get("/login/plex/code/{handle}", include_in_schema=False)
    async def login_plex_code_poll(request: Request, handle: str):
        """{"status": "pending" | "ok" | "expired"}; "ok" also sets the session cookie, like the callback."""
        st = request.app.state
        lang = i18n.request_lang(request)
        if st.plex_login is None:
            return JSONResponse({"detail": i18n.page_text(lang, "plexOff")}, status_code=404)
        headers = {"Cache-Control": "no-store"}
        try:
            done = await st.plex_login.poll_code(handle, request.cookies.get(auth.CODE_COOKIE))
            if done is None:
                return JSONResponse({"status": "pending"}, headers=headers)
            account, token, next_path = done
            await _plex_admit(st, account, token)
        except auth.CodeExpired as e:
            return JSONResponse({"status": "expired", "detail": i18n.login_error(lang, str(e))}, status_code=410,
                                headers=headers)
        except auth.LoginError as e:
            return JSONResponse({"status": "denied", "detail": i18n.login_error(lang, str(e))}, status_code=403,
                                headers=headers)
        except Exception as e:  # noqa: BLE001
            log.error("plex code login failed: %s", safe_error(e))
            return JSONResponse({"detail": i18n.page_text(lang, "failed.plex")}, status_code=502, headers=headers)
        res = JSONResponse({"status": "ok", "next": next_path}, headers=headers)
        res.set_cookie(auth.SESSION_COOKIE, st.sessions.sign("plex:" + account["id"], account["name"]),
                       max_age=auth.SESSION_DAYS * 86400, **st.sessions.cookie_kwargs())
        res.delete_cookie(auth.CODE_COOKIE, path="/login/plex/code")
        return res

    @app.get("/login/jellyfin", include_in_schema=False)
    def login_jellyfin(request: Request, next: str = "/"):
        """Quick Connect: a code to enter in a Jellyfin app that is already signed in."""
        st = request.app.state
        if st.jellyfin_login is None:
            return RedirectResponse("/login", status_code=303)
        url = st.jellyfin_login.approve_url
        if url is None:                  # the server URL is internal (e.g. http://jellyfin:8096): no link to it
            return _code_page(auth.safe_next(next), i18n.request_lang(request), endpoint="/login/jellyfin/code",
                              go_key="code.goJellyfinApp", digits=6)
        return _code_page(auth.safe_next(next), i18n.request_lang(request), endpoint="/login/jellyfin/code",
                          go_key="code.goJellyfin", link_url=url, link_text=url.split("://", 1)[-1], digits=6)

    @app.post("/login/jellyfin/code", include_in_schema=False)
    async def login_jellyfin_code(request: Request, next: str = "/"):
        st = request.app.state
        lang = i18n.request_lang(request)
        if st.jellyfin_login is None:
            return JSONResponse({"detail": i18n.page_text(lang, "jellyfinOff")}, status_code=404)
        try:
            started = await st.jellyfin_login.start_code(next, request.client.host if request.client else "")
        except auth.TooManyCodes as e:
            return JSONResponse({"detail": i18n.login_error(lang, str(e))}, status_code=429)
        except auth.LoginError as e:                 # Quick Connect is off on the server
            return JSONResponse({"detail": i18n.login_error(lang, str(e))}, status_code=403)
        except Exception as e:  # noqa: BLE001
            log.error("jellyfin code start failed: %s", safe_error(e))
            return JSONResponse({"detail": i18n.page_text(lang, "unavailable.jellyfin")}, status_code=502)
        nonce = started.pop("nonce")
        res = JSONResponse(started, headers={"Cache-Control": "no-store"})
        res.set_cookie(auth.CODE_COOKIE, nonce, max_age=auth.CODE_SECONDS,
                       **{**st.sessions.cookie_kwargs(), "path": "/login/jellyfin/code"})
        return res

    @app.get("/login/jellyfin/code/{handle}", include_in_schema=False)
    async def login_jellyfin_code_poll(request: Request, handle: str):
        """{"status": "pending" | "ok" | "expired" | "denied"}; "ok" also sets the session cookie."""
        st = request.app.state
        lang = i18n.request_lang(request)
        if st.jellyfin_login is None:
            return JSONResponse({"detail": i18n.page_text(lang, "jellyfinOff")}, status_code=404)
        headers = {"Cache-Control": "no-store"}
        try:
            done = await st.jellyfin_login.poll_code(handle, request.cookies.get(auth.CODE_COOKIE))
            if done is None:
                return JSONResponse({"status": "pending"}, headers=headers)
            session, next_path = done
        except auth.CodeExpired as e:
            return JSONResponse({"status": "expired", "detail": i18n.login_error(lang, str(e))}, status_code=410,
                                headers=headers)
        except auth.LoginError as e:
            return JSONResponse({"status": "denied", "detail": i18n.login_error(lang, str(e))}, status_code=403,
                                headers=headers)
        except Exception as e:  # noqa: BLE001
            log.error("jellyfin code login failed: %s", safe_error(e))
            return JSONResponse({"detail": i18n.page_text(lang, "failed.jellyfin")}, status_code=502, headers=headers)
        res = JSONResponse({"status": "ok", "next": next_path}, headers=headers)
        res.set_cookie(auth.SESSION_COOKIE, st.sessions.sign(session.sub, session.name),
                       max_age=auth.SESSION_DAYS * 86400, **st.sessions.cookie_kwargs())
        res.delete_cookie(auth.CODE_COOKIE, path="/login/jellyfin/code")
        return res


    @app.get("/logout", include_in_schema=False)
    async def logout(request: Request):
        st = request.app.state
        target = "/logged-out"
        sessions = getattr(st, "sessions", None)
        session = sessions.check(request.cookies.get(auth.SESSION_COOKIE)) if sessions else None
        if session:
            sessions.revoke(session)              # a copy of the cookie must not stay signed in
        if session and session.sub.startswith("oidc:") and _oidc_ready(st):
            target = await st.oidc.logout_url("/logged-out")
        res = RedirectResponse(target, status_code=303)
        res.delete_cookie(auth.SESSION_COOKIE, path="/")
        return res

    @app.get("/logged-out", include_in_schema=False)
    def logged_out(request: Request):
        lang = i18n.request_lang(request)
        return _page(i18n.page_text(lang, "signedout"), i18n.page_text(lang, "signedout.text"), lang=lang)

    @app.get("/api/me")
    def me(request: Request):
        """{"auth": false} when login is off; otherwise the signed-in user's display name."""
        session = getattr(request.state, "session", None)
        return {"auth": request.app.state.sessions is not None, "name": (session.name or None) if session else None}

    # ---- health / status
    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/api/status")
    def status():
        c = conn()
        try:
            counts = lb.lb_counts(c)
            is_plex = cfg.media_server == "plex"
            token = plex_token(c, cfg) if is_plex else ""
            server_rows = [
                {"id": r["id"], "name": r["name"], "owned": bool(r["owned"]), "movies": r["movies"],
                 "enabled": bool(r["enabled"]), "reachable": bool(r["reachable"])}
                for r in c.execute("SELECT * FROM media_servers ORDER BY owned DESC, name")
            ] if is_plex else []
            movies = c.execute("SELECT COUNT(*) FROM movies").fetchone()[0]
            pushed = seenpush.pushed_count(c) if cfg.push_seen else None
            res = {
                "media_server": cfg.media_server,
                "letterboxd": {"username": lb.username(c, cfg.letterboxd_user), **counts,
                               "last_sync": db.get_meta(c, "lb_last_sync")},
                "plex": {"connected": bool(token), "account": (db.get_meta(c, "plex_account") or None) if is_plex else None,
                         "movies": movies if is_plex else 0,   # the shared tables hold the selected server's library only
                         "last_sync": db.get_meta(c, "plex_last_sync") if is_plex else None,
                         "servers": server_rows, "seen_pushed": pushed if is_plex else None},
                "tmdb": tmdb_counts(c, sync_mgr().tmdb.configured),
                "sync": dict(sync_mgr().state),
                "ready": bool(movies) and (counts["watched"] + counts["watchlist"]) > 0,
                "features": {"completionist": cfg.completionist, "seerr": cfg.seerr_configured},
            }
            if not is_plex:
                jf = c.execute("SELECT reachable, access_token FROM media_servers WHERE id LIKE 'jf:%'"
                               " ORDER BY id LIMIT 1").fetchone()
                problem = sync_mgr().jellyfin_problem
                code, code_params = sync_mgr().jellyfin_problem_code or (None, {})
                if not cfg.jellyfin_configured:
                    problem, code, code_params = JELLYFIN_UNSET, "jellyfin.unset", {}
                elif not problem and not cfg.jellyfin_has_password and not (jf and jf["access_token"]):
                    problem, code, code_params = JELLYFIN_SIGN_IN, "jellyfin.signIn", {}
                res["jellyfin"] = {
                    "configured": cfg.jellyfin_configured,
                    # no user and password: Settings connects/disconnects the library with Quick Connect
                    "quick_connect": cfg.jellyfin_configured and not cfg.jellyfin_has_password,
                    "connected": bool(cfg.jellyfin_configured and jf and jf["access_token"] and jf["reachable"]),
                    "has_token": bool(cfg.jellyfin_configured and jf and jf["access_token"]),
                    "account": db.get_meta(c, "jellyfin_account") or None,
                    "movies": movies, "last_sync": db.get_meta(c, "jellyfin_last_sync"),
                    "seen_pushed": pushed, "problem": problem,
                    "problem_code": code if problem else None, "problem_params": code_params if problem else {},
                }
            return res
        finally:
            c.close()

    # ---- Plex (only mounted when Plex is the selected media server)
    if cfg.media_server == "plex":
        @app.post("/api/plex/pin")
        async def plex_pin():
            with db.session(cfg.db_path) as c:
                cid = db.client_id(c)
            try:
                return await plex.create_pin(app.state.http, cid)
            except (httpx.HTTPError, KeyError, ValueError) as e:
                raise Problem(502, "plex.unreachable", f"Could not reach plex.tv ({safe_error(e)})") from None

        @app.get("/api/plex/pin/{pin_id}")
        async def plex_pin_check(pin_id: Id):
            with db.session(cfg.db_path) as c:
                cid = db.client_id(c)
            try:
                token = await plex.check_pin(app.state.http, cid, pin_id)
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 404:
                    raise Problem(404, "plex.pinExpired", "PIN expired, start again") from None
                raise Problem(502, "plex.unreachable", f"Could not reach plex.tv ({safe_error(e)})") from None
            except (httpx.HTTPError, KeyError, ValueError) as e:
                raise Problem(502, "plex.unreachable", f"Could not reach plex.tv ({safe_error(e)})") from None
            if not token:
                return {"authorized": False}
            account = await plex.account_name(app.state.http, cid, token)
            with db.session(cfg.db_path) as c:
                library.set_plex_token(c, token, account)
            sync_mgr().start("plex")
            return {"authorized": True}

        @app.post("/api/plex/logout")
        def plex_logout():
            with db.session(cfg.db_path) as c:
                library.set_plex_token(c, None, None)
                for t in ("media_items", "movies", "media_servers", "dismissals"):
                    c.execute(f"DELETE FROM {t}")           # fixed table names
                db.set_meta(c, "plex_last_sync", None)
            for f in cfg.image_dir.glob("*.img"):     # cached by movie id, and the ids start over
                f.unlink(missing_ok=True)
            engine().invalidate()
            return {"ok": True}

        @app.put("/api/plex/servers/{server_id}")
        def plex_server(server_id: str, body: ServerBody):
            with db.session(cfg.db_path) as c:
                cur = c.execute("UPDATE media_servers SET enabled=? WHERE id=?", (int(body.enabled), server_id))
                if cur.rowcount == 0:
                    raise Problem(404, "server.unknown", "Unknown server")
            engine().invalidate()
            return {"ok": True}

    # ---- Jellyfin without user and password: Settings connects the library with a Quick Connect code (as Plex
    # does with its PIN) and disconnects it again; with user and password the card stays read-only.
    if cfg.media_server == "jellyfin" and cfg.jellyfin_configured and not cfg.jellyfin_has_password:
        jf_codes: dict[str, dict] = {}       # handle -> {"secret", "device", "expires"}

        @app.post("/api/jellyfin/code")
        async def jellyfin_code() -> dict:
            with db.session(cfg.db_path) as c:
                if c.execute("SELECT 1 FROM media_servers WHERE id LIKE 'jf:%' AND access_token != ''").fetchone():
                    raise Problem(409, "jellyfin.connected", "Jellyfin is already connected")
            now = time.time()
            for k in [k for k, v in jf_codes.items() if v["expires"] <= now]:
                jf_codes.pop(k)
            if len(jf_codes) >= 20:
                raise Problem(429, "jellyfin.tooManyCodes", "Too many sign-in codes right now. Wait a minute and try again.")
            device = "movienight-library-" + secrets.token_hex(8)     # its own device: never the login's ones
            try:
                started = await jellyfin.quick_connect_initiate(app.state.http, cfg.jellyfin_url, device)
            except jellyfin.QuickConnectOff:
                raise Problem(403, "jellyfin.quickConnectOff", "Quick Connect is turned off on the Jellyfin server") from None
            except (httpx.HTTPError, jellyfin.AuthError) as e:
                raise Problem(502, "jellyfin.unreachable", f"Jellyfin server not reachable ({safe_error(e)})") from None
            handle = secrets.token_urlsafe(18)
            jf_codes[handle] = {"secret": started["secret"], "device": device, "expires": now + auth.CODE_SECONDS}
            return {"id": handle, "code": started["code"], "expires_at": int(now + auth.CODE_SECONDS),
                    "approve_url": auth.quick_connect_url(cfg.jellyfin_url, cfg.jellyfin_public_url)}

        @app.get("/api/jellyfin/code/{handle}")
        async def jellyfin_code_check(handle: Annotated[str, PathParam(max_length=64)]) -> dict:
            item = jf_codes.get(handle)
            if not item or item["expires"] <= time.time():
                jf_codes.pop(handle, None)
                raise Problem(404, "jellyfin.codeExpired", "This code expired. Get a new one.")
            if item.get("busy"):                 # a check of this code is still running
                return {"authorized": False}
            item["busy"] = True
            try:
                return await _jellyfin_code_check(handle, item)
            finally:
                item["busy"] = False

        async def _jellyfin_code_check(handle: str, item: dict) -> dict:
            base, http = cfg.jellyfin_url, app.state.http
            # As the login's poll: a passing failure keeps the code pending, a definite answer ends it.
            try:
                approved = await jellyfin.quick_connect_approved(http, base, item["device"], item["secret"])
            except httpx.HTTPStatusError as e:
                status = e.response.status_code
                if status == 404:
                    jf_codes.pop(handle, None)
                    raise Problem(404, "jellyfin.codeExpired", "This code expired. Get a new one.") from None
                if status in (401, 403):                               # turned off since the code was given
                    jf_codes.pop(handle, None)
                    raise Problem(403, "jellyfin.quickConnectOff",
                                  "Quick Connect is turned off on the Jellyfin server") from None
                log.warning("Jellyfin Quick Connect check failed (HTTP %s); still waiting", status)
                return {"authorized": False}
            except httpx.TransportError as e:
                log.warning("Jellyfin Quick Connect check failed (%s); still waiting", type(e).__name__)
                return {"authorized": False}
            if not approved:
                return {"authorized": False}
            try:
                user = await jellyfin.quick_connect_sign_in(http, base, item["device"], item["secret"])
            except jellyfin.AuthError:
                jf_codes.pop(handle, None)
                raise Problem(403, "jellyfin.notConfirmed", "Jellyfin did not confirm the sign-in. Try again.") from None
            except httpx.HTTPStatusError as e:                         # the server answered with an error: retry
                log.warning("Jellyfin Quick Connect sign-in failed (HTTP %s); will retry", e.response.status_code)
                return {"authorized": False}
            except httpx.TransportError as e:
                # No answer: the secret may be used up already, so a retry would only get a 404.
                jf_codes.pop(handle, None)
                log.warning("Jellyfin Quick Connect sign-in got no answer (%s); the code is done", type(e).__name__)
                raise Problem(502, "jellyfin.noAnswer",
                              "Jellyfin did not answer while signing you in. Try again with a new code.") from None
            jf_codes.pop(handle, None)                                 # single use
            kept = False
            try:                       # whatever happens, a token that is not the library's is signed out
                try:
                    # with the Jellyfin login the library's account is also the app's owner: only it may connect again
                    try:
                        result = await sync_mgr().adopt_jellyfin_token(
                            user, any_account="jellyfin" not in cfg.login_methods)
                    finally:
                        _invalidate_owner()
                except httpx.HTTPError as e:
                    raise Problem(502, "jellyfin.unreachable", f"Jellyfin server not reachable ({safe_error(e)})",
                                  error=safe_error(e)) from None
                kept = result == "adopted"
                if result in ("adopted", "connected"):                 # "connected": another code won the race
                    return {"authorized": True}
                if result == "password":                               # not mounted then; defensive
                    raise Problem(409, "jellyfin.connected", "Jellyfin is already connected")
                with db.session(cfg.db_path) as c:
                    account = db.get_meta(c, "jellyfin_account") or ""
                raise Problem(403, "jellyfin.otherAccount", f"Sign in as the library's account ({account})",
                              account=account)
            finally:
                if not kept:
                    try:
                        await jellyfin.logout(http, base, item["device"], user["token"])
                    except httpx.HTTPError as e:
                        log.warning("could not end the Jellyfin sign-in: %s", type(e).__name__)

        @app.post("/api/jellyfin/logout")
        async def jellyfin_logout(request: Request) -> dict:
            """Disconnect the library: its token is signed out on the server and the library forgotten. The
            library's account stays the app's owner (as with Plex), and connects it again from Settings. With
            the Jellyfin login only that account may do it."""
            sync = sync_mgr()
            async with sync.jellyfin_auth_lock:         # serialised with adopt and a running sync's final store
                with db.session(cfg.db_path) as c:
                    row = c.execute("SELECT base_url, access_token FROM media_servers WHERE id LIKE 'jf:%'"
                                    " ORDER BY id LIMIT 1").fetchone()
                    cid = db.client_id(c)
                    owner = sync.library_account(c) or db.get_meta(c, "jellyfin_user_id") or ""
                if "jellyfin" in cfg.login_methods and owner:
                    session = getattr(request.state, "session", None)
                    who = session.sub.partition(":")[2] if session and session.sub.startswith("jellyfin:") else ""
                    if not who or login_key(who) != login_key(owner):
                        raise Problem(403, "jellyfin.notOwner", "Only the library's account can disconnect it")
                if row is not None and row["access_token"]:
                    try:
                        await jellyfin.logout(app.state.http, row["base_url"], cid, row["access_token"])
                    except httpx.HTTPError as e:       # it may already be gone; it is forgotten here either way
                        log.warning("could not sign the library out of Jellyfin: %s", type(e).__name__)
                with db.session(cfg.db_path) as c:
                    for t in ("media_items", "movies", "media_servers", "dismissals"):
                        c.execute(f"DELETE FROM {t}")           # fixed table names
                    db.set_meta(c, "jellyfin_last_sync", None)
            for f in cfg.image_dir.glob("*.img"):     # cached by movie id, and the ids start over
                f.unlink(missing_ok=True)
            sync.jellyfin_problem = sync.jellyfin_problem_code = None
            engine().invalidate()
            _invalidate_owner()
            return {"ok": True}

    # ---- sync / import
    @app.post("/api/sync", status_code=202)
    async def sync_now(body: SyncBody | None = None):
        what = body.what if body else "all"
        if not sync_mgr().start(what):
            raise Problem(409, "sync.running", "A sync is already running")
        return {"started": True}

    @app.post("/api/letterboxd/import")
    async def lb_import(file: UploadFile = File(...)):
        data = await file.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            raise Problem(413, "upload.tooLarge", "File too large")

        def run() -> dict:          # parsing up to 20 MB: off the event loop
            with db.session(cfg.db_path) as c:
                counts = lb.import_zip(c, data)
                library.record_outcomes(c)
            return counts

        try:
            counts = await asyncio.to_thread(run)
        except lb.ExportError as e:
            raise Problem(400, e.code, str(e)) from None
        engine().invalidate()
        sync_mgr().start("tmdb")
        return counts

    @app.put("/api/letterboxd/user")
    async def lb_user(body: UserBody):
        with db.session(cfg.db_path) as c:
            db.set_meta(c, "lb_user", body.username)
        sync_mgr().start("letterboxd")
        return {"ok": True}

    # ---- seen marks to Letterboxd (a CSV for letterboxd.com/import, never diary entries; see lbexport.py)
    def _lb_export_state(c, all_: bool) -> dict:
        return {**lbexport.load_settings(c), "summary": lbexport.summary(c, all_)}

    @app.get("/api/letterboxd/export-settings")
    def lb_export_settings(all_: Annotated[bool, Query(alias="all")] = False):
        with db.session(cfg.db_path) as c:
            return _lb_export_state(c, all_)

    @app.put("/api/letterboxd/export-settings")
    def lb_export_settings_save(body: ExportSettings, all_: Annotated[bool, Query(alias="all")] = False):
        with db.session(cfg.db_path) as c:
            lbexport.save_settings(c, {k: getattr(body, k) for k in body.model_fields_set})
            return _lb_export_state(c, all_)

    @app.post("/api/letterboxd/export")
    def lb_export(body: ExportBody | None = None):
        """The films marked seen here that Letterboxd does not have as watched (only those not sent in an earlier
        file, unless all). One CSV, or a ZIP of parts when it would pass Letterboxd's 1 MB limit. A POST, not a GET:
        it records what was sent, and a cross-site link or navigation must not be able to do that."""
        body = body or ExportBody()
        with db.session(cfg.db_path) as c:
            c.execute("BEGIN IMMEDIATE")        # what is selected is exactly what gets recorded as sent
            settings = lbexport.merged(c, {k: getattr(body, k) for k in body.model_fields_set if k != "all"})
            rows, _ = lbexport.candidates(c, settings, incremental=not body.all)
            parts = lbexport.build_csv(rows, settings)
            if not parts:
                raise Problem(404, "lbExport.empty", "Nothing new to export to Letterboxd")
            lbexport.record(c, rows, settings)
        if len(parts) == 1:
            return Response(parts[0], media_type="text/csv; charset=utf-8",
                            headers={"Content-Disposition": "attachment; filename=movienight-letterboxd.csv"})
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for i, part in enumerate(parts, 1):
                z.writestr(f"movienight-letterboxd-{i}.csv", part)
        return Response(buf.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition": "attachment; filename=movienight-letterboxd.zip"})

    # ---- recommendations
    def filters(mood, genre, max_runtime, min_year, max_year, watchlist_only, include_watched,
                rewatch, include_dismissed, server, q, era=None, animation=None) -> queries.Filters:
        if mood in ("recent", "classic"):    # legacy moods, now eras
            if era:
                raise HTTPException(400, f"mood={mood} is an era now: give either it or era, not both")
            mood, era = None, mood
        if mood and mood not in queries.MOOD_BY_ID:
            raise HTTPException(400, "Unknown mood")
        if era and queries.parse_era(era) is None:
            raise HTTPException(400, "Unknown era")
        return queries.Filters(mood=mood or None, era=era or None, genres=genre or [], max_runtime=max_runtime, min_year=min_year,
                               max_year=max_year, watchlist_only=watchlist_only, include_watched=include_watched, rewatch=rewatch,
                               include_dismissed=include_dismissed, server=server or None, q=(q or "").strip() or None, animation=animation or None)

    def dismissed_now() -> dict:
        c = conn()
        try:
            return library.active_dismissals(c)
        finally:
            c.close()

    def base_cands(st, tag: str | None, tag_family: str | None) -> list:
        """The library, or with a tag filter the films most like the ones the user tagged (see tags.py)."""
        tag, tag_family = (tag or "").strip() or None, (tag_family or "").strip() or None
        if not tag and not tag_family:
            return st.cands
        if tag and tag_family:
            raise HTTPException(400, "Use tag or tag_family, not both")
        try:
            kind, name, grp = lbtags.resolve(st, tag=tag, family=tag_family)
        except lbtags.UnknownTag as e:
            raise HTTPException(400, str(e)) from None
        return lbtags.group_cands(st, kind, name, grp)

    # ---- play on a TV: Google Cast (Chromecast / Android TV) running the Plex receiver; Plex only
    players_cache: dict = {"at": 0.0, "items": []}

    async def cast_players() -> list[dict]:
        if cfg.media_server != "plex":
            return []
        now = time.monotonic()
        if players_cache["at"] and now - players_cache["at"] < 60:
            return players_cache["items"]
        c = conn()
        try:
            token, cid = plex_token(c, cfg), db.client_id(c)
        finally:
            c.close()
        if not token:
            return []
        hints: list[dict] = []
        try:
            hints = await plex.get_players(app.state.http, cid, token)   # plex.tv knows the TVs' LAN IPs
        except (httpx.HTTPError, ValueError) as e:
            log.warning("plex players lookup failed: %s", safe_error(e))
        items = await cast.discover(cast.candidate_hosts(cfg.cast_hosts, hints))
        players_cache.update(at=now, items=items)
        return items

    # ---- play on a Jellyfin client: the server's session remote control (any open Jellyfin app that accepts it).
    # Sessions come and go (an app put in the background stops being controllable): short cache.
    sessions_cache: dict = {"at": 0.0, "items": []}

    def jellyfin_login(server_id: str | None = None) -> JellyfinLogin | None:
        """The stored sign-in for `server_id`, or for the configured server (MOVIENIGHT_JELLYFIN_URL)."""
        c = conn()
        try:
            if server_id:
                row = c.execute("SELECT id, base_url, access_token FROM media_servers"
                                " WHERE id=? AND id LIKE 'jf:%' AND base_url IS NOT NULL", (server_id,)).fetchone()
            else:
                row = c.execute("SELECT id, base_url, access_token FROM media_servers WHERE id LIKE 'jf:%' AND base_url=?",
                                (cfg.jellyfin_url.rstrip("/"),)).fetchone()
            user_id, cid = db.get_meta(c, "jellyfin_user_id") or "", db.client_id(c)
        finally:
            c.close()
        if row is None or not row["access_token"] or not user_id:
            return None
        return JellyfinLogin(row["id"], row["base_url"], row["access_token"], cid, user_id)

    async def with_jellyfin_token(login: JellyfinLogin, call):
        """`call(token)`; when the server rejects the token (401), sign in again once and retry."""
        try:
            return await call(login.token)
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 401:
                raise
            token = await sync_mgr().renew_jellyfin_token(login.server_id, login.token)
            if not token:
                raise
            return await call(token)

    async def jellyfin_sessions(login: JellyfinLogin) -> list[jellyfin.Session]:
        return await with_jellyfin_token(login, lambda token: jellyfin.get_sessions(
            app.state.http, login.base, login.device_id, token, login.user_id))

    async def jellyfin_players() -> list[dict]:
        now = time.monotonic()
        if not (sessions_cache["at"] and now - sessions_cache["at"] < 10):
            login = jellyfin_login()
            items: list[jellyfin.Session] = []
            if login is not None:
                try:
                    items = await jellyfin_sessions(login)
                except (httpx.HTTPError, ValueError) as e:
                    log.warning("jellyfin sessions lookup failed: %s", safe_error(e))
            sessions_cache.update(at=now, items=items)
        return [{"id": s.device_id, "name": s.name, "product": s.product} for s in sessions_cache["items"]]

    async def jellyfin_play(body: PlayBody) -> str:
        """"playing" or "sent" (accepted by the server, not confirmed by the app yet)."""
        login = jellyfin_login(body.server_id)
        c = conn()
        try:
            known = c.execute("SELECT 1 FROM media_items WHERE server_id=? AND rating_key=?",
                              (body.server_id, body.rating_key)).fetchone()
        finally:
            c.close()
        if login is None or known is None:     # only films in our library: not an open proxy
            raise Problem(404, "play.notOnServer", "Movie not found on that server")
        # Always a fresh list: the session id behind a device changes when the app reconnects.
        try:
            sessions = await jellyfin_sessions(login)
        except (httpx.HTTPError, ValueError) as e:
            log.warning("jellyfin sessions lookup failed: %s", safe_error(e))
            raise Problem(502, "play.serverUnreachable", "Could not reach the Jellyfin server") from None
        session = next((s for s in sessions if s.device_id == body.player_id), None)
        if session is None:
            raise Problem(404, "play.noPlayer", "Player not found")
        login = jellyfin_login(body.server_id) or login     # the sessions call may have renewed the token
        try:
            return await with_jellyfin_token(login, lambda token: jellyfin.play_now(
                app.state.http, login.base, login.device_id, token, login.user_id, session, body.rating_key))
        except (httpx.HTTPError, ValueError) as e:
            log.warning("jellyfin play on %s failed: %s", session.name, safe_error(e))
            raise Problem(502, "play.openApp", f"Could not start on {session.name}. Open the Jellyfin app there and try again.",
                          name=session.name) from None

    @app.get("/api/players")
    async def players():
        if cfg.media_server == "jellyfin":
            return await jellyfin_players()
        return [{"id": p["id"], "name": p["name"], "product": p["product"]} for p in await cast_players()]

    @app.post("/api/play", status_code=204)
    async def play(body: PlayBody):
        if cfg.media_server == "jellyfin":
            if await jellyfin_play(body) == "sent":
                return JSONResponse({"status": "sent"}, status_code=202)
            return Response(status_code=204)
        player = next((p for p in await cast_players() if p["id"] == body.player_id), None)
        if player is None:
            raise Problem(404, "play.noPlayer", "Player not found")
        c = conn()
        try:
            row = c.execute(
                "SELECT s.base_url, s.access_token FROM media_items i JOIN media_servers s ON s.id=i.server_id"
                " WHERE i.server_id=? AND i.rating_key=? AND s.base_url IS NOT NULL",
                (body.server_id, body.rating_key)).fetchone()
            token, cid = plex_token(c, cfg), db.client_id(c)
        finally:
            c.close()
        if row is None:
            raise Problem(404, "play.notOnServer", "Movie not found on that server")
        server_token = row["access_token"] or token
        # Send the TV a connection that actually answers from here (local first, then remote, relay last):
        # a shared server's "local" address belongs to its own network and may be unreachable.
        server_url = row["base_url"]
        try:
            srv = next((s for s in await plex.get_servers(app.state.http, cid, token)
                        if s["id"] == body.server_id), None)
        except (httpx.HTTPError, ValueError) as e:
            log.warning("plex servers lookup failed: %s", safe_error(e))
            srv = None
        if srv:
            server_url = await plex.pick_connection(app.state.http, srv, cid) or server_url
            server_token = srv["access_token"] or server_token
        ok = await cast.play(player, server_url, server_token, body.rating_key)
        if not ok:
            raise Problem(502, "play.unreachable", f"Could not reach {player['name']}. Is it on and on the same network?",
                          name=player["name"])
        return Response(status_code=204)

    @app.get("/api/moods")
    def moods():
        return queries.moods_public()

    @app.get("/api/eras")
    def eras(
        mood: str | None = None, genre: list[str] = Query(default=[]),
        max_runtime: int | None = Query(None, ge=1), min_year: int | None = None, max_year: int | None = None,
        watchlist_only: bool = False, include_watched: bool = False, rewatch: bool = False, include_dismissed: bool = False,
        server: str | None = None, q: str | None = None, tag: str | None = None, tag_family: str | None = None,
        complete: bool = False, animation: Literal["only", "exclude"] | None = None,
    ):
        """Eras that still have a film to suggest under the other filters (era itself is ignored)."""
        f = filters(mood, genre, max_runtime, min_year, max_year, watchlist_only, include_watched,
                    rewatch, include_dismissed, server, q, animation=animation)
        if f.era:     # legacy mood=recent|classic means an era, which this endpoint ignores
            f.era = None
        st = engine().get()
        cands = base_cands(st, tag, tag_family)
        if complete:
            nexts = saga_next(st)
            cands = [c for c in cands if c.id in nexts]
        return queries.eras_public(queries.apply_filters(cands, f, dismissed_now()))

    @app.get("/api/tags")
    def tags():
        """Letterboxd diary tags that can steer picks (tag / tag_family on /api/recommendations and /api/pick)."""
        return {"min_films": lbtags.MIN_GROUP_FILMS, "families": lbtags.usable(engine().get())}

    def saga_next(st, tx=None) -> dict[int, dict]:
        """movie id -> the started saga it continues (Tonight's "Complete a saga"); {} with the completionist off."""
        if not cfg.completionist:
            return {}
        c = conn()
        try:
            return completion.saga_next(st, c, tx)
        finally:
            c.close()

    def film_groups(st, tmdb_id: int | None, tx=None) -> list[dict]:
        """The groups a film is part of, for its detail; [] with the completionist off."""
        if not cfg.completionist or not tmdb_id:
            return []
        c = conn()
        try:
            return completion.groups_of(st, c, tmdb_id, tx)
        finally:
            c.close()

    def saga_items(cands: list, st, dismissed: dict, nexts: dict[int, dict] | None, tx=i18n.ENGLISH) -> list[dict]:
        """movie_json of each film; with `nexts` (the Complete a saga filter), its saga named first in the reasons.
        With the completionist on, each also carries `groups` ("Part of X · n of N", from the completion cache)."""
        out = []
        c = conn() if cfg.completionist else None
        try:
            for cand in cands:
                m = library.movie_json(cand, st, dismissed, texts=tx)
                if nexts and cand.id in nexts:
                    m["reasons"] = [completion.saga_reason(nexts[cand.id])] + m["reasons"][:3]
                    m["saga"] = nexts[cand.id]
                if c is not None:
                    m["groups"] = completion.groups_of(st, c, cand.tmdb_id, tx)
                out.append(m)
        finally:
            if c is not None:
                c.close()
        return out

    # ---- completionist: sagas, franchises, series, canonical lists and director/actor filmographies
    # (MOVIENIGHT_COMPLETIONIST=0: not mounted, so every /api/completions* answers 404)
    if cfg.completionist:
        @app.get("/api/completions")
        def completions(request: Request, kind: Literal["collection", "franchise", "series", "list", "lblist", "director", "actor"] | None = None, hidden: bool = False):
            st = engine().get()
            tx = texts(request, st)
            c = conn()
            try:
                return completion.overview(st, c, kind=kind, show_hidden=hidden, texts=tx)
            finally:
                c.close()

        @app.get("/api/completions/{key}")
        def completion_group(request: Request, key: str):
            st = engine().get()
            tx = texts(request, st)
            c = conn()
            try:
                g = completion.group(st, c, key, tx)
            finally:
                c.close()
            if g is None:
                raise Problem(404, "group.notFound", "Group not found")
            return g

        @app.post("/api/completions/{key}/hide")
        def completion_hide(key: str):
            st = engine().get()
            with db.session(cfg.db_path) as c:
                if not any(g["key"] == key for g in completion.build(st, c)):
                    raise Problem(404, "group.notFound", "Group not found")
                c.execute("INSERT OR REPLACE INTO completion_hidden(group_key, created_at) VALUES(?,?)", (key, now_iso()))
            return {"ok": True}

        @app.delete("/api/completions/{key}/hide")
        def completion_unhide(key: str):
            with db.session(cfg.db_path) as c:
                c.execute("DELETE FROM completion_hidden WHERE group_key=?", (key,))
            return {"ok": True}

    # ---- Seerr (Overseerr / Jellyseerr): request films missing from the library, as each user's own Seerr account
    # (connected through Plex; only Seerr's session cookie is stored). With MOVIENIGHT_SEERR_URL unset only
    # /api/seerr/status answers ({"enabled": false}); every other /api/seerr/* route is 404.
    def _seerr_user(request: Request) -> str:
        """The signed-in user (session subject); with login off there is a single, local user."""
        session = getattr(request.state, "session", None)
        if session is not None:
            return session.sub
        if request.app.state.sessions is not None:
            raise Problem(401, "auth.signedOut", "Not signed in")
        return "local"

    def _seerr_failed(e: seerr.SeerrError) -> HTTPException:
        if e.status >= 500:
            log.warning("Seerr: %s", e)
        return Problem(e.status, e.code, str(e), **e.params)

    @app.get("/api/seerr/status")
    def seerr_account(request: Request):
        """This user's Seerr link: {"enabled", "connected", "expired", "name"}."""
        if not cfg.seerr_configured:
            return {"enabled": False, "connected": False, "expired": False, "name": None}
        return app.state.seerr.status(_seerr_user(request))

    # Connecting by hand: with Plex a PIN approved at app.plex.tv, with Jellyfin a Quick Connect code that Seerr
    # starts. (With the Jellyfin login the sign-in's own code also connects it: _seerr_at_sign_in.)
    if cfg.seerr_configured and cfg.media_server == "plex":
        @app.post("/api/seerr/connect")
        async def seerr_connect(request: Request):
            """Starts connecting this user's Seerr account: {"url": the app.plex.tv page to approve it on}."""
            user = _seerr_user(request)
            origin = (request.headers.get("origin") or "").strip()
            if not origin.startswith(("http://", "https://")):
                origin = str(request.base_url)
            try:
                url = await app.state.seerr.start(user, origin)
            except seerr.SeerrError as e:
                raise _seerr_failed(e) from None
            return JSONResponse({"url": url}, headers={"Cache-Control": "no-store"})

        @app.get("/api/seerr/callback", include_in_schema=False)
        async def seerr_callback(request: Request, pin: int = 0):
            """Where app.plex.tv sends the user back: the Plex token becomes a Seerr session (never stored)."""
            user = _seerr_user(request)
            try:
                await app.state.seerr.finish(user, pin)
            except seerr.SeerrError as e:
                log.warning("Seerr connect failed: %s", e)
                return RedirectResponse("/?seerr=failed", status_code=303)
            except Exception as e:  # noqa: BLE001
                log.error("Seerr connect failed: %s", safe_error(e))
                return RedirectResponse("/?seerr=failed", status_code=303)
            return RedirectResponse("/?seerr=connected", status_code=303)

    if cfg.seerr_configured and cfg.media_server == "jellyfin":
        @app.post("/api/seerr/connect")
        async def seerr_connect_jellyfin(request: Request):
            """Starts connecting this user's Seerr account: {"id", "code": to enter in a Jellyfin app, "url": where
            to do it (null when unknown)}. The secret stays on the server."""
            try:
                handle, code = await app.state.seerr.start_jellyfin(_seerr_user(request))
            except seerr.SeerrError as e:
                raise _seerr_failed(e) from None
            return JSONResponse({"id": handle, "code": code,
                                 "url": auth.quick_connect_url(cfg.jellyfin_url, cfg.jellyfin_public_url)},
                                headers={"Cache-Control": "no-store"})

        @app.get("/api/seerr/connect/{handle}")
        async def seerr_connect_poll(request: Request, handle: Annotated[str, PathParam(max_length=64)]):
            """{"status": "pending"} until the code is approved, then {"status": "connected", "name"}."""
            try:
                name = await app.state.seerr.poll_jellyfin(_seerr_user(request), handle)
            except seerr.SeerrError as e:
                raise _seerr_failed(e) from None
            body = {"status": "pending"} if name is None else {"status": "connected", "name": name}
            return JSONResponse(body, headers={"Cache-Control": "no-store"})

    if cfg.seerr_configured:
        @app.delete("/api/seerr/session")
        async def seerr_disconnect(request: Request):
            """Disconnects this user's Seerr account (and ends the session on Seerr, best effort)."""
            await app.state.seerr.disconnect(_seerr_user(request))
            return {"ok": True}

        @app.get("/api/seerr/statuses")
        async def seerr_statuses(request: Request, tmdb: str = Query("", max_length=20000)):
            """Request states of films by TMDB id (`?tmdb=1,2,3`): {"statuses": {"1": "requested"}}, each
            none | requested | available. 409 when the user is not connected or the session expired."""
            try:
                ids = [int(x) for x in tmdb.split(",") if x.strip()]
            except ValueError:
                raise HTTPException(422, "Invalid tmdb: comma-separated TMDB ids") from None
            try:
                got = await app.state.seerr.statuses(_seerr_user(request))
            except seerr.SeerrError as e:
                raise _seerr_failed(e) from None
            return {"statuses": {str(i): got.get(i, seerr.NONE) for i in dict.fromkeys(ids) if i > 0}}

        @app.post("/api/seerr/request/{tmdb_id}")
        async def seerr_request(request: Request, tmdb_id: Id):
            """Request a film as this user's Seerr account: {"status": "requested" | "available"}. Already
            requested counts as requested; 403 when the account may not request, 409 when it must reconnect."""
            if tmdb_id < 1:
                raise Problem(404, "film.notFound", "Film not found")
            try:
                state = await app.state.seerr.request(_seerr_user(request), tmdb_id)
            except seerr.SeerrError as e:
                raise _seerr_failed(e) from None
            return {"status": state}

        @app.post("/api/seerr/requests")
        async def seerr_request_many(request: Request, body: SeerrRequestsBody):
            """Requests several films as this user's Seerr account: {"tmdb_ids": [...]} (1 to 100 integers). Answers
            {"results": [{"tmdb_id", "result": requested | skipped_already_requested | skipped_available | error |
            not_attempted, "code"?}], "stopped": code | null}. Films already requested or available are skipped; an
            expired session or an account that may not request stops the run (the rest are not_attempted). 409 when
            the user is not connected or the session expired, before anything is requested."""
            try:
                results, stopped = await app.state.seerr.request_many(_seerr_user(request), list(dict.fromkeys(body.tmdb_ids)))
            except seerr.SeerrError as e:
                raise _seerr_failed(e) from None
            return {"results": results, "stopped": stopped}

    @app.get("/api/recommendations")
    def recommendations(
        request: Request,
        limit: int = Query(24, ge=1, le=200), offset: int = Query(0, ge=0),
        sort: Literal["match", "rating", "recent", "year", "runtime"] = "match",
        mood: str | None = None, era: str | None = None, genre: list[str] = Query(default=[]),
        max_runtime: int | None = Query(None, ge=1), min_year: int | None = None, max_year: int | None = None,
        watchlist_only: bool = False, include_watched: bool = False, rewatch: bool = False, include_dismissed: bool = False,
        server: str | None = None, q: str | None = None, tag: str | None = None, tag_family: str | None = None,
        complete: bool = False, animation: Literal["only", "exclude"] | None = None,
    ):
        f = filters(mood, genre, max_runtime, min_year, max_year, watchlist_only, include_watched,
                    rewatch, include_dismissed, server, q, era, animation=animation)
        st, dismissed = engine().get(), dismissed_now()
        tx = texts(request, st)
        cands = base_cands(st, tag, tag_family)
        nexts = saga_next(st, tx) if complete else None
        if nexts is not None:           # "Complete a saga": the next film of each started saga, in the library
            cands = [c for c in cands if c.id in nexts]
        matched = queries.sort_cands(queries.apply_filters(cands, f, dismissed), sort)
        return {
            "items": saga_items(matched[offset:offset + limit], st, dismissed, nexts, tx),
            "total": len(matched),
            "facets": queries.facets(cands, f, dismissed),
        }

    @app.get("/api/pick")
    def pick(
        request: Request,
        exclude: list[int] = Query(default=[]),
        mood: str | None = None, era: str | None = None, genre: list[str] = Query(default=[]),
        max_runtime: int | None = Query(None, ge=1), min_year: int | None = None, max_year: int | None = None,
        watchlist_only: bool = False, include_watched: bool = False, rewatch: bool = False, include_dismissed: bool = False,
        server: str | None = None, q: str | None = None, tag: str | None = None, tag_family: str | None = None,
        complete: bool = False, animation: Literal["only", "exclude"] | None = None,
    ):
        """A film for tonight and a few alternatives. `complete`: only the next film of each started saga that is in
        the library, its saga named first in the reasons. `saga_count` (with the completionist on): how many such
        films the other filters leave, so Tonight shows its "Complete a saga" chip only when there is one."""
        f = filters(mood, genre, max_runtime, min_year, max_year, watchlist_only, include_watched,
                    rewatch, include_dismissed, server, q, era, animation=animation)
        st, dismissed = engine().get(), dismissed_now()
        tx = texts(request, st)
        matched = queries.apply_filters(base_cands(st, tag, tag_family), f, dismissed)
        nexts = saga_next(st, tx)
        if complete:
            matched = [c for c in matched if c.id in nexts]
        result = queries.pick(matched, set(exclude), random.Random(), rewatch=f.rewatch)
        if result is None:
            raise Problem(404, "pick.none", "Nothing matches these filters")
        chosen, alts = result
        shown = nexts if complete else None
        out = {"pick": saga_items([chosen], st, dismissed, shown, tx)[0],
               "alternatives": saga_items(alts, st, dismissed, shown, tx)}
        if cfg.completionist:
            out["saga_count"] = len(matched) if complete else sum(c.id in nexts for c in matched)
        return out

    @app.get("/api/movies/{movie_id}")
    def movie(request: Request, movie_id: Id):
        st, dismissed = engine().get(), dismissed_now()
        c = st.by_id.get(movie_id)
        if c is None:
            raise Problem(404, "movie.notFound", "Movie not found")
        tx = texts(request, st)
        out = library.movie_detail_json(c, st, dismissed, tx)
        if cfg.completionist:
            out["groups"] = film_groups(st, c.tmdb_id, tx)    # "Part of X · n of N", best first
        return out

    @app.post("/api/movies/{movie_id}/dismiss")
    def dismiss(movie_id: Id, body: DismissBody | None = None):
        days = body.days if body else 30
        until = None if days == 0 else (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with db.session(cfg.db_path) as c:
            if not c.execute("SELECT 1 FROM movies WHERE id=?", (movie_id,)).fetchone():
                raise Problem(404, "movie.notFound", "Movie not found")
            c.execute("INSERT OR REPLACE INTO dismissals(movie_id, until, created_at) VALUES(?,?,?)",
                      (movie_id, until, now_iso()))
        return {"ok": True}

    @app.delete("/api/movies/{movie_id}/dismiss")
    def undismiss(movie_id: Id):
        with db.session(cfg.db_path) as c:
            c.execute("DELETE FROM dismissals WHERE movie_id=?", (movie_id,))
        return {"ok": True}

    @app.post("/api/movies/{movie_id}/feedback")
    def feedback(movie_id: Id, body: VoteBody):
        with db.session(cfg.db_path) as c:
            row = c.execute("SELECT tmdb_id, dkey FROM movies WHERE id=?", (movie_id,)).fetchone()
            if row is None:
                raise Problem(404, "movie.notFound", "Movie not found")
            _store_vote(c, library.feedback_key(row["tmdb_id"], row["dkey"]), body.vote)
        engine().invalidate()
        return {"ok": True}

    def _store_vote(c, key: str, vote: int) -> None:
        if vote == 0:
            c.execute("DELETE FROM votes WHERE key=?", (key,))
        else:
            c.execute("INSERT INTO votes(key, vote, updated_at) VALUES(?,?,?) ON CONFLICT(key)"
                      " DO UPDATE SET vote=excluded.vote, updated_at=excluded.updated_at", (key, vote, now_iso()))

    @app.post("/api/movies/{movie_id}/seen")
    async def mark_seen(movie_id: Id, body: SeenBody):
        return await _set_seen(await asyncio.to_thread(_movie_seen_key, movie_id, body), body)

    def _movie_seen_key(movie_id: int, body: SeenBody) -> str:
        """The seen key of a library film; 404/409 as mark_seen answers. Blocking (the engine may rebuild)."""
        with db.session(cfg.db_path) as c:
            row = c.execute("SELECT tmdb_id, dkey FROM movies WHERE id=?", (movie_id,)).fetchone()
            if row is None:
                raise Problem(404, "movie.notFound", "Movie not found")
            key = library.feedback_key(row["tmdb_id"], row["dkey"])
            if not body.seen and c.execute("SELECT 1 FROM seen WHERE key=?", (key,)).fetchone() is None:
                # nothing marked here to undo: refuse when the watch comes from Letterboxd or the media server
                if row["tmdb_id"]:
                    via = (library.film_json(c, engine().get(), row["tmdb_id"], {"title": "?"}) or {}).get("seen_via", [])
                else:
                    cand = next((x for x in engine().get().cands if x.id == movie_id), None)
                    via = ["server"] if cand is not None and cand.plex_watched else []
                _refuse_unmark(via)
        return key

    def _refuse_unmark(seen_via: list[str]) -> None:
        """409 when the film was seen on Letterboxd or played on the media server: it can only be unmarked there."""
        if "letterboxd" in seen_via or "server" in seen_via:
            where = "Letterboxd" if "letterboxd" in seen_via else media.label
            raise Problem(409, "seen.elsewhere", f"Seen on {where}: it can only be unmarked there", where=where)

    async def _set_seen(key: str, body: SeenBody) -> dict:
        """Store (or remove) the "seen it" mark of `key` and, when given, its vote in one transaction, then push
        it to the media server when MOVIENIGHT_PUSH_SEEN is on (only items the app marked itself are undone)."""
        with db.session(cfg.db_path) as c:
            if body.seen:
                c.execute("INSERT OR IGNORE INTO seen(key, created_at) VALUES(?,?)", (key, now_iso()))
            else:
                c.execute("DELETE FROM seen WHERE key=?", (key,))
            if body.vote is not None:          # same transaction: seen + vote land together or not at all
                _store_vote(c, key, body.vote)
        if cfg.push_seen:
            # best effort: the local mark is saved; whatever fails here is retried by the sync
            c = conn()
            try:
                async with sync_mgr().push_lock:
                    cid = db.client_id(c)
                    token = history_token(c, cfg)
                    if body.seen:
                        await seenpush.push(c, app.state.http, cid, [key], backend=media,
                                            history_token=token,
                                            history_sink=((lambda items: sync_mgr().schedule_history(c, cid, items))
                                                          if token else None))
                    else:
                        await seenpush.unpush(c, app.state.http, cid, [key], backend=media, history_token=token)
            except Exception as e:  # noqa: BLE001
                log.warning("seen mark not synced to %s: %s", media.label, safe_error(e))
            finally:
                c.close()
        engine().invalidate()
        return {"ok": True}

    # ---- any film by TMDB id, in the library or not (Complete: seen and missing saga films)
    def _listed_film(st, c, tmdb_id: int) -> dict | None:
        """The film as a completionist group lists it (title, year, poster), for films without TMDB details."""
        if not cfg.completionist:
            return None
        return next((f for g in completion.build(st, c) for f in g["films"] if f["tmdb_id"] == tmdb_id), None)

    def _film_known(c, tmdb_id: int, base: dict | None) -> bool:
        """A film the app has a reason to show: in the library, on Letterboxd, listed by a group, or marked here.
        Only these get TMDB details fetched on demand and can be marked seen (not any TMDB id at all)."""
        key = f"tmdb:{tmdb_id}"
        return base is not None or c.execute(
            "SELECT 1 FROM movies WHERE tmdb_id=? UNION ALL SELECT 1 FROM lb_films WHERE tmdb_id=?"
            " UNION ALL SELECT 1 FROM seen WHERE key=? UNION ALL SELECT 1 FROM votes WHERE key=? LIMIT 1",
            (tmdb_id, tmdb_id, key, key)).fetchone() is not None

    def _film_view(tmdb_id: int, det: dict | None = None, request: Request | None = None) -> tuple:
        """(film_json or None, whether to fetch its TMDB details). Blocking: the engine may rebuild and the
        completion groups be built. `det` (TMDB details just fetched) is cached first."""
        st = engine().get()
        tx = texts(request, st)
        c = conn()
        try:
            if det:
                c.execute("INSERT OR REPLACE INTO tmdb_details(tmdb_id,json,fetched_at) VALUES(?,?,?)",
                          (tmdb_id, json.dumps(det), now_iso()))
                c.commit()
            base = _listed_film(st, c, tmdb_id)
            out = library.film_json(c, st, tmdb_id, base, tx)
            fetch = not det and (out is None or not out["details"]) and _film_known(c, tmdb_id, base)
        finally:
            c.close()
        if out is not None:
            out.pop("details", None)
            if cfg.completionist:
                out["groups"] = film_groups(st, tmdb_id, tx)
        return out, fetch

    @app.get("/api/films/{tmdb_id}")
    async def film(request: Request, tmdb_id: Id):
        """A light detail view: library info, else the cached TMDB details (fetched once on demand, only for a film
        the app knows of: see _film_known), else what a group knows; plus how the film was seen and whether that
        mark can be undone here."""
        out, fetch = await asyncio.to_thread(_film_view, tmdb_id, None, request)
        if fetch and sync_mgr().tmdb.configured:
            try:
                det = await sync_mgr().tmdb.details(tmdb_id)
            except Exception as e:  # noqa: BLE001 - what is cached is still shown
                log.warning("TMDB details for a film outside the library failed: %s", safe_error(e))
                det = None
            if det:
                out, _ = await asyncio.to_thread(_film_view, tmdb_id, det, request)
        if out is None:
            raise Problem(404, "film.notFound", "Film not found")
        return out

    @app.post("/api/films/{tmdb_id}/seen")
    async def film_seen(tmdb_id: Id, body: SeenBody):
        """Mark a film seen (with an optional verdict) by TMDB id, whether it is in the library or not. The mark is
        stored as `tmdb:<id>`, so a library film with that TMDB id added later is seen, and the vote counts, from
        then on. Unmarking undoes the app's own push to the media server (MOVIENIGHT_PUSH_SEEN), at once. A film
        seen on Letterboxd, or played on the media server itself, cannot be unmarked here (409)."""
        await asyncio.to_thread(_check_film_seen, tmdb_id, body)
        return await _set_seen(f"tmdb:{tmdb_id}", body)

    def _check_film_seen(tmdb_id: int, body: SeenBody) -> None:
        """404 for a film the app does not know of, 409 for an unmark it cannot do. Blocking."""
        st = engine().get()
        c = conn()
        try:
            if not _film_known(c, tmdb_id, _listed_film(st, c, tmdb_id)):
                raise Problem(404, "film.notFound", "Film not found")
            if not body.seen:
                f = library.film_json(c, st, tmdb_id, {"title": "?"})
                if f:
                    _refuse_unmark(f["seen_via"])
        finally:
            c.close()

    @app.get("/api/seen-candidates")
    def seen_candidates(request: Request, limit: int = Query(60, ge=1, le=200), offset: int = Query(0, ge=0)):
        st, dismissed = engine().get(), dismissed_now()
        tx = texts(request, st)
        items, total = library.seen_candidates(st, dismissed, limit, offset)
        return {"items": [library.movie_json(c, st, dismissed, with_reasons=False, texts=tx) for c in items],
                "total": total}

    @app.get("/api/seen-marked")
    def seen_marked(request: Request, limit: int = Query(60, ge=1, le=200), offset: int = Query(0, ge=0)):
        """Films marked "seen it" here, newest mark first, with their current vote (`my_vote`)."""
        st, dismissed = engine().get(), dismissed_now()
        tx = texts(request, st)
        c = conn()
        try:
            items, total = library.seen_marked(c, st, limit, offset)
        finally:
            c.close()
        return {"items": [library.movie_json(m, st, dismissed, with_reasons=False, texts=tx) for m in items],
                "total": total}

    @app.get("/api/feedback")
    def feedback_overview(request: Request):
        tx = texts(request)
        c = conn()
        try:
            library.record_outcomes(c)
            return library.feedback_json(c, tx)
        finally:
            c.close()

    @app.get("/api/profile")
    def profile(request: Request):
        st = engine().get()
        tx = texts(request, st)
        c = conn()
        try:
            model = library.model_summary(c)
        finally:
            c.close()
        return library.profile_json(st, model, tx)

    # ---- AI taste patterns (#125): GET the state, dismiss one pattern
    @app.get("/api/ai-taste")
    def ai_taste_status():
        c = conn()
        try:
            return ai_taste.status(c)
        finally:
            c.close()

    @app.post("/api/ai-taste/patterns/{pattern_id}/dismiss")
    def ai_taste_dismiss(pattern_id: str):
        if ai_taste.unavailable():
            return JSONResponse({"detail": "AI taste analysis is off", "code": "ai_taste.off"}, status_code=409)
        c = conn()
        try:
            return ai_taste.dismiss(c, pattern_id)
        except ai_taste.NotFound:
            return JSONResponse({"detail": "No such pattern", "code": "ai_taste.unknown"}, status_code=404)
        finally:
            c.close()

    # ---- images
    @app.get("/api/image/{movie_id}/{kind}")
    async def image(movie_id: Id, kind: Literal["poster", "art"]):
        cache = cfg.image_dir / f"{movie_id}_{kind}.img"
        headers = {"Cache-Control": "public, max-age=604800"}
        cached, rows = await asyncio.to_thread(_image_sources, cache, movie_id)
        if cached is not None:
            return Response(cached, media_type=_sniff(cached), headers=headers)
        field = "thumb" if kind == "poster" else "art"
        for r in rows:
            path = json.loads(r["json"]).get(field)
            if not path:
                continue
            w, h = (500, 750) if kind == "poster" else (1280, 720)
            got = await media.fetch_image(app.state.http, r["base_url"], r["access_token"] or "", r["cid"] or "",
                                          path, w, h)
            if got:
                data, _ = got
                await asyncio.to_thread(_cache_image, cache, data)
                return Response(data, media_type=_sniff(data), headers=headers)
        raise HTTPException(404, "No image available")

    def _image_sources(cache: Path, movie_id: int) -> tuple[bytes | None, list]:
        """(the cached image, or None and the media items to fetch it from). Blocking file and DB I/O."""
        if cache.is_file():
            return cache.read_bytes(), []
        with db.session(cfg.db_path) as c:
            return None, c.execute(
                "SELECT i.json, s.base_url, s.access_token, db_cid.value cid FROM media_items i"
                " JOIN media_servers s ON s.id=i.server_id LEFT JOIN meta db_cid ON db_cid.key='plex_client_id'"
                " WHERE i.movie_id=? AND s.enabled=1 AND s.base_url IS NOT NULL ORDER BY s.owned DESC", (movie_id,)
            ).fetchall()

    def _cache_image(cache: Path, data: bytes) -> None:
        try:
            cfg.image_dir.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(cache)
        except OSError:
            pass

    # ---- optional AI chat (off without Anthropic credentials)
    app.include_router(chat.router)

    # ---- frontend
    app_version = _app_version()
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

        @app.middleware("http")
        async def revalidate_static_code(request, call_next):
            # JS, CSS and the UI catalogues have no version strings in their URLs, so make the browser revalidate (ETag) on every
            # load instead of reusing a heuristically cached copy after a deploy. Images keep default caching.
            resp = await call_next(request)
            if request.url.path.startswith(("/static/js/", "/static/css/", "/static/i18n/")) and resp.status_code < 400:
                resp.headers["Cache-Control"] = "no-cache"
            return resp

    # The PWA files live at the root (a service worker's scope is its directory) and must answer without a session.
    @app.get("/manifest.webmanifest", include_in_schema=False)
    def web_manifest():
        return FileResponse(STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json")

    # iOS also asks for the icon at the root, whatever the page links to.
    @app.get("/apple-touch-icon.png", include_in_schema=False)
    @app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
    def apple_touch_icon():
        return FileResponse(STATIC_DIR / "icons" / "apple-touch-icon.png", media_type="image/png")

    @app.get("/sw.js", include_in_schema=False)
    def service_worker():
        return FileResponse(STATIC_DIR / "sw.js", media_type="text/javascript",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/", include_in_schema=False)
    def index():
        f = STATIC_DIR / "index.html"
        if f.is_file():
            # The page learns which version it was loaded as; the client compares it with the API header.
            html = f.read_text(encoding="utf-8").replace(version.PLACEHOLDER, app_version)
            return HTMLResponse(html, headers={"Cache-Control": "no-cache"})
        return HTMLResponse("<!doctype html><title>MovieNight</title><h1>MovieNight</h1>"
                            "<p>Frontend not installed yet. The API is available under /api.</p>")

    @app.middleware("http")
    async def _version_header(request, call_next):
        # Added last, so it is outermost: also stamps 401s from the auth middleware.
        resp = await call_next(request)
        if request.url.path.startswith("/api/"):
            resp.headers[version.HEADER] = app_version
        return resp

    return app


def _sniff(data: bytes) -> str:
    if data[:8].startswith(b"\x89PNG"):
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


app = create_app()
