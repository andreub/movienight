import json
import sqlite3

import pytest
import httpx

from movienight import db, library, plex, tmdb
from movienight.sync import SyncManager

from test_seen_push import mark, mid, push_client, pushes, run_sync_push, seen_keys  # noqa: F401
from test_sync_people_stage import _cfg, _no_sleep
from test_completion_people import seen_film


async def test_exact_title_in_adjacent_year_beats_fuzzy_first_year():
    def handler(req):
        year = req.url.params.get("year")
        if year == "1973":      # fuzzy substring only
            return httpx.Response(200, json={"results": [{"id": 2, "title": "The Godfather Part II"}]})
        if year == "1972":
            return httpx.Response(200, json={"results": [{"id": 1, "title": "The Godfather"}]})
        return httpx.Response(200, json={"results": []})

    t = tmdb.Tmdb(httpx.AsyncClient(transport=httpx.MockTransport(handler)), "k")
    assert await t.search("The Godfather", 1973) == 1


def test_pick_search_result_fuzzy_flag():
    data = {"results": [{"id": 2, "title": "The Godfather Part II"}]}
    assert tmdb.pick_search_result(data, "the godfather", fuzzy=False) is None
    assert tmdb.pick_search_result(data, "the godfather") == 2


async def test_slug_non_dict_json_is_transient():
    def handler(req):
        return httpx.Response(200, json=[1, 2])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await plex.resolve_slug(c, "cid", "plex://movie/abc") is None


def test_migrations_apply_and_are_idempotent(tmp_path):
    p = tmp_path / "m.db"
    db.migrate(p)
    db.migrate(p)
    conn = db.connect(p)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)


async def test_non_tmdb_error_in_a_phase_does_not_skip_recs(tmp_path):
    """A 5xx (HTTPStatusError, not TmdbError) from the details phase is logged; recommendations still run."""
    cfg = _cfg(tmp_path)
    with db.session(cfg.db_path) as c:
        for tid in range(1, 4):
            seen_film(c, tid)
        c.execute("UPDATE lb_films SET rating=5, liked=1 WHERE tmdb_id=1")

    def handler(request):
        if request.url.path == "/3/movie/1/recommendations":
            return httpx.Response(200, json={"results": [{"id": 5}]})
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        mgr = SyncManager(cfg, http, library.Engine(lambda: db.connect(cfg.db_path), None))
        mgr.tmdb.sleep = _no_sleep
        mgr._stage("tmdb")
        await mgr.stage_tmdb()
    with db.session(cfg.db_path) as c:
        assert c.execute("SELECT COUNT(*) FROM tmdb_recs WHERE tmdb_id=1").fetchone()[0] == 1


def test_unpush_404_counts_as_done(push_client):
    c = push_client
    mark(c, "Crime Two")
    c.fake.status = 404         # item deleted on the server
    mark(c, "Crime Two", False)
    out = run_sync_push(c)
    assert out["failed"] == 0 and pushes(c) == []


def test_migration_failure_is_atomic_and_retry_applies_once(tmp_path, monkeypatch):
    """A migration that fails after some of its statements ran leaves nothing behind and the version unchanged;
    once the cause is fixed it applies exactly once (no 'duplicate column')."""
    p = tmp_path / "m.db"
    db.migrate(p)
    base = list(db.MIGRATIONS)
    n = len(base)
    bad = "ALTER TABLE meta ADD COLUMN extra TEXT; INSERT INTO meta(key,value) VALUES('mig','1'); SELECT * FROM nope;"
    good = "ALTER TABLE meta ADD COLUMN extra TEXT; INSERT INTO meta(key,value) VALUES('mig','1');"

    def cols():
        c = db.connect(p)
        try:
            return [r[1] for r in c.execute("PRAGMA table_info(meta)")]
        finally:
            c.close()

    monkeypatch.setattr(db, "MIGRATIONS", base + [bad])
    with pytest.raises(sqlite3.OperationalError):
        db.migrate(p)
    c = db.connect(p)
    assert c.execute("PRAGMA user_version").fetchone()[0] == n                      # (b)
    assert "extra" not in cols()                                                     # (a)
    assert c.execute("SELECT COUNT(*) FROM meta WHERE key='mig'").fetchone()[0] == 0
    c.close()

    monkeypatch.setattr(db, "MIGRATIONS", base + [good])
    db.migrate(p)                                                                    # (c)
    db.migrate(p)
    c = db.connect(p)
    assert c.execute("PRAGMA user_version").fetchone()[0] == n + 1
    assert cols().count("extra") == 1
    assert c.execute("SELECT COUNT(*) FROM meta WHERE key='mig'").fetchone()[0] == 1
    c.close()


async def test_search_takes_the_film_of_the_wanted_year_not_a_re_release():
    """TMDB's year filter matches re-releases too: 2020 lists Mother (2009) before the 2020 film."""
    old = {"id": 1, "title": "Mother", "release_date": "2009-05-28"}
    new = {"id": 2, "title": "MOTHER", "release_date": "2020-07-03"}

    def client(by_year):
        return tmdb.Tmdb(httpx.AsyncClient(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"results": by_year.get(req.url.params.get("year"), [])}))), "k")

    assert await client({"2020": [old, new]}).search("MOTHER", 2020) == 2
    assert await client({"2020": [old], "2021": [new]}).search("MOTHER", 2021 - 1) == 2      # next search has it
    assert await client({"2020": [old]}).search("MOTHER", 2020) == 1                         # nothing closer: kept


def test_migration_20_rematches_films_tied_to_another_year(tmp_path):
    path = tmp_path / "m.db"
    db.migrate(path)
    c = db.connect(path)
    for tid, date in ((1, "1995-11-18"), (2, "2018-01-01"), (3, None)):
        c.execute("INSERT INTO tmdb_details(tmdb_id,json) VALUES(?,?)",
                  (tid, json.dumps({"release_date": date} if date else {})))
    rows = [("Remake", 2017, 1), ("Close", 2017, 2), ("No date", 2017, 3), ("No year", None, 1)]
    c.execute("INSERT INTO lb_lists(id,slug,name) VALUES(1,'l','L')")
    for name, year, tid in rows:
        c.execute("INSERT INTO lb_films(name,year,norm_title,tmdb_id,resolve_state,rating) VALUES(?,?,?,?,1,4)", (name, year, name, tid))
        c.execute("INSERT INTO lb_list_films(list_id,name,year,norm_title,tmdb_id,resolve_state) VALUES(1,?,?,?,?,1)", (name, year, name, tid))
    c.execute("PRAGMA user_version=19")
    c.commit()
    c.close()
    db.migrate(path)
    c = db.connect(path)
    for table in ("lb_films", "lb_list_films"):
        got = [tuple(r) for r in c.execute(f"SELECT name, tmdb_id, resolve_state FROM {table} ORDER BY id")]
        assert got == [("Remake", None, 0), ("Close", 2, 1), ("No date", 3, 1), ("No year", 1, 1)], table
    assert c.execute("SELECT rating FROM lb_films WHERE name='Remake'").fetchone()[0] == 4    # only the match goes
    c.close()
