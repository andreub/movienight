"""Seen marks to Letterboxd, one way: a CSV for letterboxd.com/import (issue #101).

Letterboxd has no API we can write to, so the films marked seen here (or voted on) and not yet watched on
Letterboxd go into a file the user uploads by hand. The file never has a WatchedDate column, so Letterboxd marks
the films watched without creating diary entries. Matching is by TMDB id only (exact), so marks keyed by the
library's dedupe key (no TMDB id) are left out and counted.

Ratings are opt-in (`mode: "rate"`): each vote maps to a star rating the user picks (love, up, down; None = no
rating). A film Letterboxd already has a rating for never gets one from here.

Incremental: every film written to a file is recorded in `lb_exported` with the rating it carried, and a default
export takes only the films not recorded yet (in rate mode, also those whose rating would now differ). Recording
what was actually sent, rather than a time cutoff, keeps a mark made during an export, or one that only gets its
TMDB id later (library.py moves its key, keeping its time), pending for the next file.

"Letterboxd already has it" means the Letterboxd data imported here (lb_films), merged over every import: after a
switch to another Letterboxd account, films only the old one had are still left out.
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3

from .db import get_meta, set_meta
from .util import now_iso

DEFAULT = {"mode": "watched", "love": 4.5, "up": 4.0, "down": None}
LAST_EXPORT = "lb_export_last"     # when the last file was made (shown in Setup only; selection uses lb_exported)
MAX_PART_BYTES = 1_000_000      # letterboxd.com/import takes files up to 1 MB
_VOTE_FIELD = {2: "love", 1: "up", -1: "down"}


def load_settings(conn: sqlite3.Connection) -> dict:
    raw = get_meta(conn, "lb_export")
    try:
        stored = json.loads(raw) if raw else {}
    except ValueError:
        stored = {}
    stored = stored if isinstance(stored, dict) else {}
    return {k: stored.get(k, v) for k, v in DEFAULT.items()}


def merged(conn: sqlite3.Connection, settings: dict) -> dict:
    return {**load_settings(conn), **{k: v for k, v in settings.items() if k in DEFAULT}}


def save_settings(conn: sqlite3.Connection, settings: dict) -> dict:
    """Apply the given fields over the stored ones. The write lock is taken before the read, so two patches at
    once (two selectors changed quickly) both survive instead of the later one restoring an earlier value."""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    s = merged(conn, settings)
    set_meta(conn, "lb_export", json.dumps(s))
    conn.commit()
    return s


def _title_year(conn: sqlite3.Connection, tmdb_id: int) -> tuple[str, int | None]:
    """Title and year: the library item, else the cached TMDB details, else a Letterboxd row (a list film)."""
    row = conn.execute("SELECT i.title, i.year FROM movies m JOIN media_items i ON i.movie_id=m.id"
                       " WHERE m.tmdb_id=? AND i.title IS NOT NULL ORDER BY i.server_id, i.rating_key LIMIT 1",
                       (tmdb_id,)).fetchone()
    if row is not None:
        return row["title"], row["year"]
    row = conn.execute("SELECT json FROM tmdb_details WHERE tmdb_id=?", (tmdb_id,)).fetchone()
    if row is not None:
        try:
            det = json.loads(row["json"])
        except ValueError:
            det = {}
        if det.get("title"):
            return det["title"], det.get("year")
    row = conn.execute("SELECT name, year FROM lb_films WHERE tmdb_id=? LIMIT 1", (tmdb_id,)).fetchone()
    if row is not None:
        return row["name"], row["year"]
    row = conn.execute("SELECT name, year FROM lb_list_films WHERE tmdb_id=? LIMIT 1", (tmdb_id,)).fetchone()
    if row is not None:
        return row["name"], row["year"]
    return "", None


def _marks(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every key marked seen or voted on: key, vote."""
    return conn.execute(
        "SELECT k.key, v.vote FROM (SELECT key FROM seen UNION SELECT key FROM votes) k"
        " LEFT JOIN votes v ON v.key=k.key ORDER BY k.key").fetchall()


def candidates(conn: sqlite3.Connection, settings: dict | None = None, incremental: bool = False
               ) -> tuple[list[dict], int]:
    """(films to export, marks skipped for having no TMDB id). Films Letterboxd has as watched are left out;
    `incremental` also leaves out the films already sent (unless, in rate mode, their rating changed)."""
    settings = settings or DEFAULT
    sent = ({r[0]: r[1] for r in conn.execute("SELECT key, rating FROM lb_exported")} if incremental else {})
    lb_watched = {r[0] for r in conn.execute("SELECT tmdb_id FROM lb_films WHERE watched=1 AND tmdb_id IS NOT NULL")}
    lb_rated = {r[0] for r in conn.execute("SELECT tmdb_id FROM lb_films WHERE rating IS NOT NULL AND tmdb_id IS NOT NULL")}
    rows, skipped = [], 0
    for m in _marks(conn):
        key = m["key"]
        if not key.startswith("tmdb:"):
            skipped += 1
            continue
        try:
            tmdb_id = int(key[5:])
        except ValueError:
            skipped += 1
            continue
        if tmdb_id in lb_watched:
            continue
        row = {"tmdb_id": tmdb_id, "vote": m["vote"], "lb_rated": tmdb_id in lb_rated}
        if key in sent:
            rating = rating_for(row, settings)
            if rating is None or rating == sent[key]:
                continue            # already sent, and nothing new to say about it
        row["title"], row["year"] = _title_year(conn, tmdb_id)
        rows.append(row)
    rows.sort(key=lambda r: r["tmdb_id"])
    return rows, skipped


def rating_for(row: dict, settings: dict) -> float | None:
    if settings.get("mode") != "rate" or row.get("lb_rated"):
        return None
    field = _VOTE_FIELD.get(row.get("vote"))
    return settings.get(field) if field else None


def _fmt_rating(r: float | None) -> str:
    if r is None:
        return ""
    return str(int(r)) if float(r).is_integer() else str(r)


def build_csv(rows: list[dict], settings: dict, max_bytes: int | None = None) -> list[bytes]:
    """The import file(s): header tmdbID,Title,Year (plus Rating in rate mode), never WatchedDate. Split into
    parts under `max_bytes`, each with the header."""
    limit = max_bytes or MAX_PART_BYTES
    rate = settings.get("mode") == "rate"
    header = ["tmdbID", "Title", "Year"] + (["Rating"] if rate else [])

    def line(values) -> bytes:
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\r\n").writerow(values)
        return buf.getvalue().encode("utf-8")

    head = line(header)
    parts: list[bytes] = []
    cur = bytearray(head)
    for r in rows:
        values = [r["tmdb_id"], r["title"] or "", r["year"] or ""]
        if rate:
            values.append(_fmt_rating(rating_for(r, settings)))
        ln = line(values)
        if len(cur) > len(head) and len(cur) + len(ln) > limit:
            parts.append(bytes(cur))
            cur = bytearray(head)
        cur += ln
    if len(cur) > len(head):
        parts.append(bytes(cur))
    return parts


def record(conn: sqlite3.Connection, rows: list[dict], settings: dict) -> None:
    """Remember the films written to a file (and the rating each carried), in the caller's transaction."""
    now = now_iso()
    conn.executemany("INSERT INTO lb_exported(key, rating, exported_at) VALUES(?,?,?) ON CONFLICT(key)"
                     " DO UPDATE SET rating=COALESCE(excluded.rating, lb_exported.rating), exported_at=excluded.exported_at",
                     [(f"tmdb:{r['tmdb_id']}", rating_for(r, settings), now) for r in rows])
    set_meta(conn, LAST_EXPORT, now)


def summary(conn: sqlite3.Connection, all_: bool = False) -> dict:
    settings = load_settings(conn)
    rows, skipped = candidates(conn, settings, incremental=not all_)
    return {"films": len(rows), "ratings": sum(1 for r in rows if rating_for(r, settings) is not None),
            "skipped_no_tmdb": skipped, "last_export": get_meta(conn, LAST_EXPORT)}
