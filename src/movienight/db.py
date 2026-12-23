"""SQLite schema, connection helper and small key/value helpers."""
from __future__ import annotations

import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path

MIGRATIONS = [
    # 1: initial schema
    """
    CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS lb_films (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        year INTEGER,
        norm_title TEXT NOT NULL,
        uri TEXT,
        tmdb_id INTEGER,
        resolve_state INTEGER NOT NULL DEFAULT 0,   -- 0 pending, 1 resolved, 2 not found
        watched INTEGER NOT NULL DEFAULT 0,
        rating REAL,
        liked INTEGER NOT NULL DEFAULT 0,
        watchlist INTEGER NOT NULL DEFAULT 0,
        watched_date TEXT,
        updated_at TEXT
    );
    CREATE UNIQUE INDEX IF NOT EXISTS lb_films_uri ON lb_films(uri) WHERE uri IS NOT NULL;
    CREATE INDEX IF NOT EXISTS lb_films_ny ON lb_films(norm_title, year);
    CREATE INDEX IF NOT EXISTS lb_films_tmdb ON lb_films(tmdb_id);
    CREATE TABLE IF NOT EXISTS tmdb_details (
        tmdb_id INTEGER PRIMARY KEY, json TEXT NOT NULL, fetched_at TEXT);
    CREATE TABLE IF NOT EXISTS tmdb_recs (
        tmdb_id INTEGER PRIMARY KEY, json TEXT NOT NULL, fetched_at TEXT);
    CREATE TABLE IF NOT EXISTS plex_servers (
        id TEXT PRIMARY KEY,
        name TEXT,
        owned INTEGER NOT NULL DEFAULT 0,
        enabled INTEGER NOT NULL DEFAULT 1,
        reachable INTEGER NOT NULL DEFAULT 0,
        access_token TEXT,
        base_url TEXT,
        movies INTEGER NOT NULL DEFAULT 0,
        last_sync TEXT
    );
    CREATE TABLE IF NOT EXISTS movies (
        id INTEGER PRIMARY KEY,
        dkey TEXT NOT NULL UNIQUE,
        tmdb_id INTEGER
    );
    CREATE TABLE IF NOT EXISTS plex_items (
        server_id TEXT NOT NULL,
        rating_key TEXT NOT NULL,
        movie_id INTEGER,
        title TEXT,
        year INTEGER,
        tmdb_id INTEGER,
        imdb_id TEXT,
        json TEXT NOT NULL,
        PRIMARY KEY (server_id, rating_key)
    );
    CREATE INDEX IF NOT EXISTS plex_items_movie ON plex_items(movie_id);
    CREATE TABLE IF NOT EXISTS dismissals (
        movie_id INTEGER PRIMARY KEY,
        until TEXT,            -- NULL = forever
        created_at TEXT
    );
    """,
    # 2: feedback loop (thumbs, prediction tracking, outcomes). Keys are `tmdb:<id>` when the TMDB id
    # is known, else the library's dedupe key (movies.dkey), so they survive library re-syncs.
    """
    CREATE TABLE IF NOT EXISTS votes (
        key TEXT PRIMARY KEY,
        vote INTEGER NOT NULL,          -- 1 or -1 (0 deletes the row)
        updated_at TEXT
    );
    CREATE TABLE IF NOT EXISTS predictions (
        key TEXT PRIMARY KEY,
        tmdb_id INTEGER,
        norm_title TEXT NOT NULL,
        year INTEGER,
        title TEXT NOT NULL,
        match INTEGER NOT NULL,
        first_at TEXT NOT NULL,         -- when the film was first predicted
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS predictions_tmdb ON predictions(tmdb_id);
    CREATE INDEX IF NOT EXISTS predictions_ny ON predictions(norm_title, year);
    CREATE TABLE IF NOT EXISTS outcomes (
        id INTEGER PRIMARY KEY,
        key TEXT NOT NULL UNIQUE,
        lb_id INTEGER,
        tmdb_id INTEGER,
        title TEXT NOT NULL,
        year INTEGER,
        predicted INTEGER NOT NULL,
        rating REAL,
        liked INTEGER NOT NULL DEFAULT 0,
        watched_date TEXT,
        recorded_at TEXT NOT NULL
    );
    """,
    # 3: films the user marked "seen it" locally (never logged on Letterboxd). Same key scheme as votes.
    """
    CREATE TABLE IF NOT EXISTS seen (
        key TEXT PRIMARY KEY,
        created_at TEXT NOT NULL
    );
    """,
    # 4: Plex items this app itself marked played because of a "seen it" mark (MOVIENIGHT_PLEX_PUSH_SEEN).
    # Only these are ever unscrobbled; a row whose `seen` mark is gone is a pending unscrobble.
    """
    CREATE TABLE IF NOT EXISTS seen_pushes (
        key TEXT NOT NULL,              -- seen.key
        server_id TEXT NOT NULL,
        rating_key TEXT NOT NULL,
        pushed_at TEXT NOT NULL,
        PRIMARY KEY (key, server_id, rating_key)
    );
    CREATE INDEX IF NOT EXISTS seen_pushes_item ON seen_pushes(server_id, rating_key);
    """,
    # 5: AI chat token usage, aggregated per UTC calendar month and served model (spending quota).
    """
    CREATE TABLE IF NOT EXISTS ai_usage (
        month TEXT NOT NULL,            -- YYYY-MM (UTC)
        model TEXT NOT NULL,
        input INTEGER NOT NULL DEFAULT 0,
        output INTEGER NOT NULL DEFAULT 0,
        cache_write INTEGER NOT NULL DEFAULT 0,
        cache_read INTEGER NOT NULL DEFAULT 0,
        requests INTEGER NOT NULL DEFAULT 0,
        questions INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (month, model)
    );
    """,
    # 6: Letterboxd diary tags, one row per (film, tag, diary entry). `family`/`edition` split a trailing
    # 4-digit year off the tag (sitges2025 -> sitges, 2025); a tag without one is its own family.
    """
    CREATE TABLE IF NOT EXISTS lb_tags (
        lb_id INTEGER NOT NULL REFERENCES lb_films(id) ON DELETE CASCADE,
        tag TEXT NOT NULL,              -- normalised: lower case, single spaces
        family TEXT NOT NULL,
        edition INTEGER,
        watched_date TEXT NOT NULL DEFAULT '',   -- '' when the entry has no date
        rating REAL,                    -- the diary entry's rating, if any
        source TEXT NOT NULL DEFAULT 'export',
        PRIMARY KEY (lb_id, tag, watched_date)
    );
    CREATE INDEX IF NOT EXISTS lb_tags_family ON lb_tags(family);
    """,
    # 7: the library tables hold Plex or Jellyfin data (MOVIENIGHT_MEDIA_SERVER): rename only, rows stay.
    # `rating_key` keeps its name (= the item's id on its server); so do the plex_* meta keys.
    # Previous code cannot read the database after this step (rollback = restore a copy).
    """
    BEGIN;
    ALTER TABLE plex_servers RENAME TO media_servers;
    ALTER TABLE plex_items RENAME TO media_items;
    DROP INDEX IF EXISTS plex_items_movie;
    CREATE INDEX IF NOT EXISTS media_items_movie ON media_items(movie_id);
    PRAGMA user_version=7;
    COMMIT;
    """,
    # 8: watch.plex.tv slug per Plex guid (resolved once, off the request path; slug '' = Plex has none)
    """
    CREATE TABLE IF NOT EXISTS plex_slugs (
        guid TEXT PRIMARY KEY,
        slug TEXT,
        checked_at TEXT
    );
    """,
    # 9: Letterboxd-watched films are pushed to Plex too. `source` tells them from manual "seen" marks (only
    # those are ever unscrobbled); lb_baseline = films already watched when that began (never auto-pushed).
    """
    ALTER TABLE seen_pushes ADD COLUMN source TEXT NOT NULL DEFAULT 'seen';
    CREATE TABLE IF NOT EXISTS lb_baseline (
        lb_id INTEGER PRIMARY KEY
    );
    """,
    # 10: whether a push was also settled on plex.tv (Discover scrobble + history fix): NULL = not yet
    # (rows from before that existed get a one-off catch-up), 'none' = no Discover id, else the time.
    """
    ALTER TABLE seen_pushes ADD COLUMN discover_at TEXT;
    """,
    # 11: two passes. fixed_at = first plex.tv fix done (the row now waits for the re-check), scrobbled_at = when
    # we did the Discover scrobble (its entry is dated then); discover_at is only set by the re-check.
    """
    ALTER TABLE seen_pushes ADD COLUMN fixed_at TEXT;
    ALTER TABLE seen_pushes ADD COLUMN scrobbled_at TEXT;
    """,
    # 12: completionist. TMDB collections (sagas) cached with their parts ('{}' = TMDB has no such id), and the
    # groups the user hid from the Complete view (keys like collection-556, franchise-spider-man, series-357318).
    """
    CREATE TABLE IF NOT EXISTS tmdb_collections (
        collection_id INTEGER PRIMARY KEY,
        json TEXT NOT NULL,
        fetched_at TEXT
    );
    CREATE TABLE IF NOT EXISTS completion_hidden (
        group_key TEXT PRIMARY KEY,
        created_at TEXT NOT NULL
    );
    """,
    # 13: completionist discovery. Cached TMDB lookups by key, refreshed after a TTL:
    # 'collsearch:<stem>' (collections whose name matches a saga's stem, for franchises) and
    # 'keyword:<id>' (the films of a series keyword such as "cornetto trilogy").
    """
    CREATE TABLE IF NOT EXISTS tmdb_lookups (
        key TEXT PRIMARY KEY,
        json TEXT NOT NULL,
        fetched_at TEXT
    );
    """,
    # 14: completionist filmographies. A person's TMDB film credits (directed, and billed in the top 5), cached for
    # the directors and actors the user has seen several films of ('{}' = TMDB has no such person).
    """
    CREATE TABLE IF NOT EXISTS tmdb_person_credits (
        person_id INTEGER PRIMARY KEY,
        name TEXT,
        profile_path TEXT,
        json TEXT NOT NULL,
        fetched_at TEXT
    );
    """,
    # 15: Seerr, per user. Each signed-in user connects their own Seerr account (through Plex); only Seerr's
    # session cookie is kept (never the Plex token). expired=1 once Seerr stops accepting it (shown as Reconnect).
    """
    CREATE TABLE IF NOT EXISTS seerr_sessions (
        user_id TEXT PRIMARY KEY,
        cookie TEXT NOT NULL,
        seerr_name TEXT,
        connected_at TEXT NOT NULL,
        expired INTEGER NOT NULL DEFAULT 0
    );
    """,
    # 16: AI chat tokens per UTC day, all models together (MOVIENIGHT_AI_DAILY_TOKENS).
    """
    CREATE TABLE IF NOT EXISTS ai_usage_daily (
        day TEXT PRIMARY KEY,           -- YYYY-MM-DD (UTC)
        tokens INTEGER NOT NULL DEFAULT 0
    );
    """,
    # 17: AI taste job (#125): cached replies by request hash, and the AI score of each film per patterns version
    """
    CREATE TABLE IF NOT EXISTS ai_taste_replies (
        key TEXT PRIMARY KEY,           -- sha256 of [model, system, tool, prompt]
        reply TEXT NOT NULL,            -- the tool arguments as sent
        created TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS ai_taste_scores (
        film_key TEXT NOT NULL,         -- feedback_key of the film (tmdb:N or dkey)
        version TEXT NOT NULL,          -- version of the patterns it was scored with
        score REAL NOT NULL,            -- -1..1
        PRIMARY KEY (film_key, version)
    );
    """,
    # 18: AI taste patterns the user dismissed (#125, UI): by pattern id, a hash of its direction and text
    """
    CREATE TABLE IF NOT EXISTS ai_taste_dismissed (
        pattern_id TEXT PRIMARY KEY,    -- ai_taste.pattern_id()
        created TEXT NOT NULL
    );
    """,
    # 19: the user's own Letterboxd lists (lists/<name>.csv in the export), completionist groups lblist-<slug>.
    # A re-import rewrites each list's films and deletes the lists missing from the export. lb_films is untouched.
    """
    CREATE TABLE IF NOT EXISTS lb_lists (
        id INTEGER PRIMARY KEY,
        slug TEXT NOT NULL UNIQUE,      -- from the file name: path-safe, the tail of the group key
        name TEXT NOT NULL,
        description TEXT,
        url TEXT,
        updated_at TEXT
    );
    CREATE TABLE IF NOT EXISTS lb_list_films (
        id INTEGER PRIMARY KEY,
        list_id INTEGER NOT NULL REFERENCES lb_lists(id) ON DELETE CASCADE,
        position INTEGER,               -- the list's order (Position column)
        name TEXT NOT NULL,
        year INTEGER,
        norm_title TEXT NOT NULL,
        uri TEXT,
        tmdb_id INTEGER,
        resolve_state INTEGER NOT NULL DEFAULT 0   -- 0 pending, 1 resolved, 2 not found
    );
    CREATE INDEX IF NOT EXISTS lb_list_films_list ON lb_list_films(list_id, position);
    CREATE INDEX IF NOT EXISTS lb_list_films_tmdb ON lb_list_films(tmdb_id);
    """,
    # 20: match again the films tied to a TMDB film more than a year away from theirs: the search used to take
    # another film with the same title (a remake's original). Back to pending; the next sync resolves them.
    """
    UPDATE lb_films SET tmdb_id=NULL, resolve_state=0 WHERE id IN (
        SELECT f.id FROM lb_films f JOIN tmdb_details d ON d.tmdb_id=f.tmdb_id
        WHERE ABS(CAST(substr(json_extract(d.json,'$.release_date'),1,4) AS INTEGER) - f.year) > 1
          AND json_extract(d.json,'$.release_date') GLOB '[0-9][0-9][0-9][0-9]*');
    UPDATE lb_list_films SET tmdb_id=NULL, resolve_state=0 WHERE id IN (
        SELECT f.id FROM lb_list_films f JOIN tmdb_details d ON d.tmdb_id=f.tmdb_id
        WHERE ABS(CAST(substr(json_extract(d.json,'$.release_date'),1,4) AS INTEGER) - f.year) > 1
          AND json_extract(d.json,'$.release_date') GLOB '[0-9][0-9][0-9][0-9]*');
    """,
    # 21: seen marks sent to Letterboxd in a CSV (lbexport): one row per film actually written to a file, with the
    # rating it carried (NULL = none). A default export takes the films not here yet (or, in rate mode, whose
    # rating changed), so a mark made during an export, or keyed by TMDB id only later, still goes next time.
    """
    CREATE TABLE IF NOT EXISTS lb_exported (
        key TEXT PRIMARY KEY,           -- tmdb:<id>
        rating REAL,
        exported_at TEXT NOT NULL
    );
    """,
]

# meta keys that belong to one media server type: removed when the app switches to the other one
SERVER_META = {
    "plex": ("plex_token", "plex_account", "plex_last_sync", "plex_owner_id", "plex_uuid"),
    "jellyfin": ("jellyfin_user_id", "jellyfin_account", "jellyfin_login", "jellyfin_base",
                 "jellyfin_server", "jellyfin_last_sync"),
}


def connect(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=8000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def session(path: Path | str):
    conn = connect(path)
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def migrate(path: Path | str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        for i, script in enumerate(MIGRATIONS, start=1):
            if i > version:
                if "BEGIN" in script:       # the script already brackets itself and bumps user_version
                    conn.executescript(script)
                else:                       # script and version bump commit together: a crash can't leave a half step
                    conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version={i};\nCOMMIT;")
                    continue
                conn.execute(f"PRAGMA user_version={i}")
        conn.commit()
    finally:
        conn.close()


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str | None) -> None:
    if value is None:
        conn.execute("DELETE FROM meta WHERE key=?", (key,))
    else:
        conn.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def switch_media_server(conn: sqlite3.Connection, media_server: str) -> str | None:
    """Make the stored library belong to `media_server`. Returns the previous type if it was wiped.

    `meta.media_server` records which type the library tables hold; a database from before it existed
    holds Plex data. On a change the library (servers, items, movies, dismissals, the pushed-mark
    records of those servers) and the other type's meta rows are deleted; seen marks, votes and
    Letterboxd data are keyed by TMDB id and stay.
    """
    prev = get_meta(conn, "media_server")
    if prev is None:
        has_plex = (conn.execute("SELECT 1 FROM media_servers LIMIT 1").fetchone()
                    or get_meta(conn, "plex_token"))
        prev = "plex" if has_plex else media_server
    wiped = None
    if prev != media_server:
        conn.execute("DELETE FROM seen_pushes WHERE server_id IN (SELECT id FROM media_servers)")
        for t in ("media_items", "media_servers", "dismissals", "movies"):
            conn.execute(f"DELETE FROM {t}")           # fixed table names
        for key in SERVER_META.get(prev, ()):
            set_meta(conn, key, None)
        wiped = prev
    set_meta(conn, "media_server", media_server)
    conn.commit()
    return wiped


def client_id(conn: sqlite3.Connection) -> str:
    cid = get_meta(conn, "plex_client_id")
    if not cid:
        cid = uuid.uuid4().hex
        set_meta(conn, "plex_client_id", cid)
        conn.commit()
    return cid
