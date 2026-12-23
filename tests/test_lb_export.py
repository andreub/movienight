"""Seen marks to Letterboxd (#101): export settings, the CSV for letterboxd.com/import (no WatchedDate, so no diary
entries), incremental exports and splitting."""
import csv
import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient

from conftest import seed
from movienight import db, lbexport
from test_seen_push import make_client, mark, pushes, run_sync_push


def rows_of(body: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(body.decode("utf-8"))))


def put_mark(client, key, at="2026-01-01T00:00:00Z", vote=None, seen=True):
    with db.session(client.cfg.db_path) as c:
        if seen:
            c.execute("INSERT OR REPLACE INTO seen(key, created_at) VALUES(?,?)", (key, at))
        if vote is not None:
            c.execute("INSERT OR REPLACE INTO votes(key, vote, updated_at) VALUES(?,?,?)", (key, vote, at))


def export(client, all_=False, **settings):
    return client.post("/api/letterboxd/export", json={"all": all_, **settings})


# ---- settings

def test_settings_default(client):
    r = client.get("/api/letterboxd/export-settings")
    assert r.status_code == 200
    body = r.json()
    assert {k: body[k] for k in ("mode", "love", "up", "down")} == lbexport.DEFAULT
    assert body["summary"] == {"films": 0, "ratings": 0, "skipped_no_tmdb": 0, "last_export": None}


@pytest.mark.parametrize("payload, expect", [
    ({"mode": "rate"}, {"mode": "rate", "love": 4.5, "up": 4.0, "down": None}),
    ({"mode": "rate", "love": 5, "up": 3.5, "down": 1}, {"mode": "rate", "love": 5.0, "up": 3.5, "down": 1.0}),
    ({"mode": "rate", "love": None, "up": None}, {"mode": "rate", "love": None, "up": None, "down": None}),
    ({"down": 0.5}, {"mode": "watched", "love": 4.5, "up": 4.0, "down": 0.5}),
])
def test_settings_save_and_persist(client, payload, expect):
    r = client.put("/api/letterboxd/export-settings", json=payload)
    assert r.status_code == 200, r.text
    assert {k: r.json()[k] for k in expect} == expect
    again = client.get("/api/letterboxd/export-settings").json()
    assert {k: again[k] for k in expect} == expect


@pytest.mark.parametrize("payload", [
    {"love": 4.3}, {"love": 6}, {"up": 0}, {"down": -1}, {"mode": "x"}, {"mode": None},
    {"love": "4.5"}, {"love": True}, {"other": 1},
])
def test_settings_invalid(client, payload):
    assert client.put("/api/letterboxd/export-settings", json=payload).status_code == 422
    assert client.get("/api/letterboxd/export-settings").json()["mode"] == "watched"


# ---- CSV, watched mode

def test_csv_watched_mode(client):
    put_mark(client, "tmdb:111")                       # Crime Two, in the library, not watched on Letterboxd
    put_mark(client, "tmdb:112", vote=1, seen=False)    # Rom Com: a vote only, no seen row
    put_mark(client, "tmdb:101")                       # Alpha Heist: already watched on Letterboxd
    put_mark(client, "t:plex watched|2005")             # no TMDB id: skipped
    summary = client.get("/api/letterboxd/export-settings").json()["summary"]
    assert summary["films"] == 2 and summary["skipped_no_tmdb"] == 1 and summary["ratings"] == 0
    r = export(client)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/csv")
    assert r.headers["content-disposition"] == "attachment; filename=movienight-letterboxd.csv"
    rows = rows_of(r.content)
    assert rows[0] == ["tmdbID", "Title", "Year"]                        # no Rating, never WatchedDate
    assert rows[1:] == [["111", "Crime Two", "2016"], ["112", "Rom Com", "2020"]]


def test_csv_quotes_titles_and_uses_tmdb_details(client):
    with db.session(client.cfg.db_path) as c:
        c.execute("INSERT INTO tmdb_details(tmdb_id,json) VALUES(900,?)",
                  (json.dumps({"id": 900, "title": 'Love, Actually "Redux"', "year": 2003}),))
    put_mark(client, "tmdb:900")
    put_mark(client, "tmdb:901")                       # nothing known about it: the id is enough for Letterboxd
    body = export(client).content
    assert b'"Love, Actually ""Redux"""' in body
    assert rows_of(body)[1:] == [["900", 'Love, Actually "Redux"', "2003"], ["901", "", ""]]


# ---- CSV, rate mode

def test_csv_rate_mode(client):
    client.put("/api/letterboxd/export-settings", json={"mode": "rate", "love": 5, "up": 3.5, "down": None})
    put_mark(client, "tmdb:111", vote=2)       # love -> 5
    put_mark(client, "tmdb:112", vote=1)       # up -> 3.5
    put_mark(client, "tmdb:113", vote=-1)      # down -> no rating
    put_mark(client, "tmdb:115")               # seen, no vote -> no rating
    with db.session(client.cfg.db_path) as c:  # Sci Epic: on Letterboxd with a rating but not watched (odd, kept)
        c.execute("INSERT INTO lb_films(name,year,norm_title,tmdb_id,resolve_state,watched,rating) "
                  "VALUES('Sci Epic',2021,'sci epic',116,1,0,2.5)")
    put_mark(client, "tmdb:116", vote=2)       # Letterboxd's own rating stays: none from here
    assert client.get("/api/letterboxd/export-settings").json()["summary"]["ratings"] == 2
    rows = rows_of(export(client).content)
    assert rows[0] == ["tmdbID", "Title", "Year", "Rating"]
    assert {r[0]: r[3] for r in rows[1:]} == {"111": "5", "112": "3.5", "113": "", "115": "", "116": ""}


def test_rating_for_only_in_rate_mode():
    row = {"vote": 2, "lb_rated": False}
    assert lbexport.rating_for(row, lbexport.DEFAULT) is None
    assert lbexport.rating_for(row, {**lbexport.DEFAULT, "mode": "rate"}) == 4.5


# ---- incremental

def test_incremental_exports(client):
    put_mark(client, "tmdb:111", at="2026-01-01T00:00:00Z")
    assert export(client).status_code == 200
    with db.session(client.cfg.db_path) as c:
        last = db.get_meta(c, lbexport.LAST_EXPORT)
    assert last and last > "2026-01-01"
    assert export(client).status_code == 404                     # nothing new
    assert export(client).json()["code"] == "lbExport.empty"
    put_mark(client, "tmdb:112", at="2020-01-01T00:00:00Z")      # an older time (made during the export, say): still new
    assert [r[0] for r in rows_of(export(client).content)[1:]] == ["112"]
    assert [r[0] for r in rows_of(export(client, all_=True).content)[1:]] == ["111", "112"]
    summary = client.get("/api/letterboxd/export-settings", params={"all": "1"}).json()["summary"]
    assert summary["films"] == 2 and summary["last_export"]


def test_film_watched_on_letterboxd_is_left_out_even_with_all(client):
    put_mark(client, "tmdb:111")
    with db.session(client.cfg.db_path) as c:   # the user uploaded the CSV and imported a new export
        c.execute("INSERT INTO lb_films(name,year,norm_title,tmdb_id,resolve_state,watched) "
                  "VALUES('Crime Two',2016,'crime two',111,1,1)")
    assert export(client, all_=True).status_code == 404


def test_get_never_exports(client):
    put_mark(client, "tmdb:111")
    assert client.get("/api/letterboxd/export").status_code == 405
    assert client.get("/api/letterboxd/export.csv").status_code in (404, 405)
    assert [r[0] for r in rows_of(export(client).content)[1:]] == ["111"]     # still pending


def test_mark_that_gets_a_tmdb_id_later_is_exported_by_default(client):
    put_mark(client, "t:old film|1999")
    put_mark(client, "tmdb:111")
    assert [r[0] for r in rows_of(export(client).content)[1:]] == ["111"]
    with db.session(client.cfg.db_path) as c:   # the library now knows its TMDB id: library.py moves the key, same time
        c.execute("UPDATE seen SET key='tmdb:112' WHERE key='t:old film|1999'")
    assert [r[0] for r in rows_of(export(client).content)[1:]] == ["112"]


def test_rate_mode_resends_a_film_whose_rating_changed(client):
    put_mark(client, "tmdb:111", vote=1)
    assert rows_of(export(client).content)[1:] == [["111", "Crime Two", "2016"]]     # watched only
    assert export(client).status_code == 404
    client.put("/api/letterboxd/export-settings", json={"mode": "rate"})
    assert rows_of(export(client).content)[1:] == [["111", "Crime Two", "2016", "4"]]  # now with its rating
    assert export(client).status_code == 404
    put_mark(client, "tmdb:111", vote=2)
    assert rows_of(export(client).content)[1:] == [["111", "Crime Two", "2016", "4.5"]]


def test_export_uses_the_settings_the_page_shows(client):
    client.put("/api/letterboxd/export-settings", json={"mode": "rate"})   # saved elsewhere meanwhile
    put_mark(client, "tmdb:111", vote=2)
    rows = rows_of(export(client, mode="watched").content)
    assert rows == [["tmdbID", "Title", "Year"], ["111", "Crime Two", "2016"]]
    assert client.get("/api/letterboxd/export-settings").json()["mode"] == "rate"   # not saved by the export
    assert export(client, love=4.3).status_code == 422


def test_settings_patches_keep_each_other(client):
    client.put("/api/letterboxd/export-settings", json={"love": 5})
    client.put("/api/letterboxd/export-settings", json={"up": 3})
    got = client.get("/api/letterboxd/export-settings").json()
    assert (got["love"], got["up"]) == (5.0, 3.0)


def test_empty_export_is_404_and_keeps_last_export(client):
    assert export(client).status_code == 404
    with db.session(client.cfg.db_path) as c:
        assert db.get_meta(c, lbexport.LAST_EXPORT) is None


def test_mark_through_the_api_is_exported(client):
    cand = next(x for x in client.app.state.engine.get().cands if x.tmdb_id == 111)
    assert client.post(f"/api/movies/{cand.id}/seen", json={"seen": True, "vote": 1}).status_code == 200
    assert rows_of(export(client).content)[1:] == [["111", "Crime Two", "2016"]]


# ---- splitting

def test_split_into_parts():
    rows = [{"tmdb_id": i, "title": f"Film {i}", "year": 2000, "vote": None, "lb_rated": False} for i in range(1, 51)]
    parts = lbexport.build_csv(rows, lbexport.DEFAULT, max_bytes=200)
    assert len(parts) > 1
    seen_ids = []
    for p in parts:
        assert len(p) <= 200
        got = rows_of(p)
        assert got[0] == ["tmdbID", "Title", "Year"]
        seen_ids += [int(r[0]) for r in got[1:]]
    assert seen_ids == list(range(1, 51))


def test_split_export_is_a_zip(client, monkeypatch):
    monkeypatch.setattr(lbexport, "MAX_PART_BYTES", 60)
    for tid in (111, 112, 113):
        put_mark(client, f"tmdb:{tid}")
    r = export(client)
    assert r.headers["content-type"] == "application/zip"
    assert r.headers["content-disposition"] == "attachment; filename=movienight-letterboxd.zip"
    z = zipfile.ZipFile(io.BytesIO(r.content))
    names = sorted(z.namelist())
    assert len(names) > 1 and names[0] == "movienight-letterboxd-1.csv"
    assert all(rows_of(z.read(n))[0] == ["tmdbID", "Title", "Year"] for n in names)


# ---- the card/sheet knows whether Letterboxd has the film

def test_movie_json_has_lb_watched(client):
    cands = {x.tmdb_id: x.id for x in client.app.state.engine.get().cands}
    assert client.get(f"/api/movies/{cands[111]}").json()["lb_watched"] is False
    assert client.get(f"/api/movies/{cands[303]}").json()["lb_watched"] is True     # Gamma is on Letterboxd


# ---- after the upload, Letterboxd's watch does not push the film to Plex a second time

def test_pushed_film_watched_on_letterboxd_later_is_not_pushed_again(cfg):
    app, fake = make_client(cfg, True)
    with TestClient(app) as c:
        seed(cfg.db_path)
        app.state.engine.invalidate()
        c.cfg, c.fake = cfg, fake
        mark(c, "Crime Two")
        assert pushes(c) == [("tmdb:111", "m1", "11")] and len(fake.scrobbles()) == 1
        with db.session(cfg.db_path) as conn:
            conn.execute("INSERT INTO lb_films(name,year,norm_title,tmdb_id,resolve_state,watched) "
                         "VALUES('Crime Two',2016,'crime two',111,1,1)")
        app.state.engine.invalidate()
        run_sync_push(c)
        assert pushes(c) == [("tmdb:111", "m1", "11")] and len(fake.scrobbles()) == 1
        cand = next(x for x in app.state.engine.get().cands if x.tmdb_id == 111)
        r = c.post(f"/api/movies/{cand.id}/seen", json={"seen": False})
        assert r.status_code == 200      # the local mark is still there, so it can go; Letterboxd's watch stays
