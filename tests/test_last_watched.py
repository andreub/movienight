"""Cand.last_watched: the latest watch across Plex/Jellyfin (server dates) and Letterboxd."""
from datetime import datetime, timezone

from conftest import plex_item
from movienight import db, library, plex, servers
from movienight.util import norm_title


def build(tmp_path, server_date, lb_date=None, pushed=False, views=1):
    path = tmp_path / "t.db"
    db.migrate(path)
    with db.session(path) as c:
        c.execute("INSERT INTO media_servers(id,name,owned,reachable,base_url,access_token) VALUES"
                  "('m1','Home',1,1,'http://x:1','T')")
        it = plex_item(1, "Film", 2000, 7, views=views)
        it["last_viewed_at"] = server_date
        library.store_server_items(c, "m1", [it])
        library.assign_movies(c)
        if pushed:
            c.execute("INSERT INTO seen_pushes(key,server_id,rating_key,pushed_at) VALUES('tmdb:7','m1','1','2025-01-01')")
        if lb_date:
            c.execute("INSERT INTO lb_films(name,year,norm_title,tmdb_id,resolve_state,watched,watched_date)"
                      " VALUES('Film',2000,?,7,1,1,?)", (norm_title("Film"), lb_date))
        cands, _ = library.load_inputs(c, servers.PLEX)
    [cand] = cands
    return cand.last_watched


def utc(y, m, d, *rest):
    return datetime(y, m, d, *rest, tzinfo=timezone.utc)


def test_server_date_only(tmp_path):
    assert build(tmp_path, "2023-05-06T07:08:09Z") == utc(2023, 5, 6, 7, 8, 9)


def test_no_date_anywhere(tmp_path):
    assert build(tmp_path, None) is None


def test_letterboxd_older_server_wins(tmp_path):
    assert build(tmp_path, "2023-05-06T07:08:09Z", "2022-01-01") == utc(2023, 5, 6, 7, 8, 9)


def test_letterboxd_newer_wins(tmp_path):
    assert build(tmp_path, "2023-05-06T07:08:09Z", "2024-02-03") == utc(2024, 2, 3)


def test_pushed_item_date_ignored(tmp_path):
    assert build(tmp_path, "2023-05-06T07:08:09Z", pushed=True) is None


def test_pushed_item_keeps_letterboxd_date(tmp_path):
    assert build(tmp_path, "2023-05-06T07:08:09Z", "2022-01-01", pushed=True) == utc(2022, 1, 1)


def test_unwatched_item_date_ignored(tmp_path):
    assert build(tmp_path, "2023-05-06T07:08:09Z", views=0) is None


def test_plex_parse_item_last_viewed():
    assert plex.parse_item({"ratingKey": 1, "lastViewedAt": 1700000000})["last_viewed_at"] == "2023-11-14T22:13:20Z"
    assert plex.parse_item({"ratingKey": 1})["last_viewed_at"] is None
