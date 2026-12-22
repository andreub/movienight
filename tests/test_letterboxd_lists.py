"""Letterboxd lists from the export (lists/*.csv): parsing, import and re-import, TMDB resolution, and the
Completionist groups they become (lblist-<slug>). Synthetic data only."""
import io
import json
import shutil
import zipfile

import httpx
import pytest

from conftest import FIX
from movienight import db, letterboxd as lb, library
from movienight.config import Config
from movienight.sync import SyncManager

LIST_CSV = FIX / "export" / "lists" / "my-favourites.csv"


@pytest.fixture
def conn(tmp_path):
    p = tmp_path / "t.db"
    db.migrate(p)
    c = db.connect(p)
    yield c
    c.close()


def list_rows(conn, slug="my-favourites"):
    return [tuple(r) for r in conn.execute(
        "SELECT f.position, f.name, f.year, f.uri FROM lb_list_films f JOIN lb_lists l ON l.id=f.list_id"
        " WHERE l.slug=? ORDER BY f.position", (slug,))]


# ---------------------------------------------------------------- parsing

def test_parse_list_finds_the_film_table_by_column_names():
    lst = lb.parse_list(LIST_CSV.read_bytes(), "my-favourites")
    assert (lst.slug, lst.name, lst.url) == ("my-favourites", "My Favourites",
                                            "https://letterboxd.com/testuser/list/my-favourites/")
    assert lst.description == "Synthetic test list"
    # films come back in Position order, not file order
    assert [(f["position"], f["name"], f["year"]) for f in lst.films] == [
        (1, "Alpha Heist", 2015), (2, "Delta Noir", 2012), (3, "Unknown Picture", 1999)]


def test_parse_list_does_not_depend_on_line_numbers():
    # one extra metadata line and no blank line: the same films, same order
    data = (b"Date,Name,Tags,URL,Description\n2024-03-01,Shifted,,,\nx,y,z,w,v\n"
            b"Position,Name,Year,URL,Description\n1,Only,2020,https://letterboxd.com/film/only/,\n")
    lst = lb.parse_list(data, "shifted")
    assert lst.name == "Shifted" and [f["name"] for f in lst.films] == ["Only"]


def test_parse_list_without_a_film_table_is_skipped():
    assert lb.parse_list(b"Date,Name,Tags,URL,Description\n2024-03-01,Nope,,,\n", "nope") is None


def test_list_file_names():
    assert lb.is_list_file("lists/my-favourites.csv")
    assert not lb.is_list_file("lists/sub/x.csv") and not lb.is_list_file("watched.csv")


# ---------------------------------------------------------------- import

def test_lists_are_stored_without_touching_lb_films(conn):
    lb.apply_export(conn, lb.parse_export({"lists/my-favourites.csv": LIST_CSV.read_bytes()}))
    assert conn.execute("SELECT COUNT(*) FROM lb_films").fetchone()[0] == 0      # no watched/rated films in it
    assert conn.execute("SELECT COUNT(*) FROM lb_lists").fetchone()[0] == 1
    lb.import_dir(conn, FIX / "export")                  # the whole fixture export: the list is there too
    assert [r[1] for r in list_rows(conn)] == ["Alpha Heist", "Delta Noir", "Unknown Picture"]
    assert list_rows(conn) == [(1, "Alpha Heist", 2015, "https://letterboxd.com/film/alpha-heist/"),
                               (2, "Delta Noir", 2012, "https://letterboxd.com/film/delta-noir/"),
                               (3, "Unknown Picture", 1999, "https://letterboxd.com/film/unknown-picture/")]
    assert conn.execute("SELECT resolve_state, tmdb_id FROM lb_list_films WHERE name='Alpha Heist'").fetchone()[:] == (0, None)


def test_reimport_rewrites_lists_and_keeps_resolved_ids(conn, tmp_path):
    d = tmp_path / "exp"
    shutil.copytree(FIX / "export", d)
    lb.import_dir(conn, d)
    conn.execute("UPDATE lb_list_films SET tmdb_id=101, resolve_state=1 WHERE name='Alpha Heist'")
    conn.execute("INSERT INTO lb_lists(slug,name,updated_at) VALUES('gone','Gone','2024-01-01')")
    other = d / "lists" / "other.csv"
    other.write_text("Date,Name,Tags,URL,Description\n2024-01-01,Other,,,\n\nPosition,Name,Year,URL,Description\n"
                     "1,Only Film,2020,https://letterboxd.com/film/only-film/,\n")
    lb.import_dir(conn, d, force=True)
    assert conn.execute("SELECT COUNT(*) FROM lb_lists WHERE slug='gone'").fetchone()[0] == 0     # not in the export
    assert [r[1] for r in list_rows(conn, "other")] == ["Only Film"]
    assert conn.execute("SELECT tmdb_id, resolve_state FROM lb_list_films WHERE name='Alpha Heist'").fetchone()[:] == (101, 1)
    # a list that left the export is deleted with its films, and the rewritten one has only what the file says now
    (d / "lists" / "my-favourites.csv").write_text(
        "Date,Name,Tags,URL,Description\n2024-03-01,My Favourites,,,\n\nPosition,Name,Year,URL,Description\n"
        "1,Alpha Heist,2015,https://letterboxd.com/film/alpha-heist/,\n")
    (d / "lists" / "other.csv").unlink()
    lb.import_dir(conn, d, force=True)
    assert [r[1] for r in list_rows(conn)] == ["Alpha Heist"]
    assert conn.execute("SELECT COUNT(*) FROM lb_lists WHERE slug='other'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM lb_list_films").fetchone()[0] == 1


def test_export_without_lists_removes_stored_lists(conn, tmp_path):
    d = tmp_path / "exp"
    shutil.copytree(FIX / "export", d)
    lb.import_dir(conn, d)
    shutil.rmtree(d / "lists")
    lb.import_dir(conn, d, force=True)
    assert conn.execute("SELECT COUNT(*) FROM lb_lists").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM lb_list_films").fetchone()[0] == 0


def test_zip_reads_lists_with_a_wrapper_folder(conn):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for p in (FIX / "export").rglob("*.csv"):
            z.writestr("export/" + p.relative_to(FIX / "export").as_posix(), p.read_bytes())
    files = lb.read_zip(buf.getvalue())
    assert "lists/my-favourites.csv" in files
    lb.apply_export(conn, lb.parse_export(files))
    assert [r[1] for r in list_rows(conn)] == ["Alpha Heist", "Delta Noir", "Unknown Picture"]


# ---------------------------------------------------------------- TMDB resolution

MIX_CSV = (b"Date,Name,Tags,URL,Description\n2024-03-01,Mix,,,\n\n"
           b"Position,Name,Year,URL,Description\n"
           b"1,Delta Noir,2012,https://letterboxd.com/film/delta-noir/,\n"     # matched by its URI in lb_films
           b"2,Crime Two,2016,https://letterboxd.com/film/crime-two/,\n"       # in the library (conftest seed: 111)
           b"3,Alpha Heist,2015,https://letterboxd.com/film/alpha-heist/,\n"   # TMDB search finds it
           b"4,Nothing Like It,1999,https://letterboxd.com/film/nothing/,\n")  # neither: not found


@pytest.fixture
def mix_client(client):
    with db.session(client.cfg.db_path) as c:
        c.execute("UPDATE lb_films SET uri='https://letterboxd.com/film/delta-noir/' WHERE tmdb_id=404")
        lb.apply_export(c, lb.parse_export({"lists/mix.csv": MIX_CSV}))
    client.app.state.engine.invalidate()
    return client


async def test_resolve_lists_uses_uri_then_library_then_search(mix_client):
    searched = []

    def tmdb(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/3/search/movie"
        title = request.url.params["query"]
        searched.append(title)
        hits = {"Alpha Heist": [{"id": 101, "title": "Alpha Heist", "release_date": "2015-06-01"}]}
        return httpx.Response(200, json={"results": hits.get(title, [])})

    cfg = Config(data_dir=mix_client.cfg.data_dir, letterboxd_dir=mix_client.cfg.letterboxd_dir,
                 tmdb_token="eyJtest", sync_on_start=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(tmdb)) as http:
        mgr = SyncManager(cfg, http, library.Engine(lambda: db.connect(cfg.db_path), None))
        with db.session(cfg.db_path) as c:
            await mgr._resolve_lists(c)
            rows = {r["name"]: (r["tmdb_id"], r["resolve_state"]) for r in c.execute(
                "SELECT name, tmdb_id, resolve_state FROM lb_list_films")}
    assert rows == {"Delta Noir": (404, 1), "Crime Two": (111, 1), "Alpha Heist": (101, 1),
                    "Nothing Like It": (None, 2)}
    assert set(searched) == {"Alpha Heist", "Nothing Like It"}   # Delta Noir and Crime Two cost no search


# ---------------------------------------------------------------- Completionist groups

def _csv(name, rows):
    body = "".join(f"{pos},{title},{year},https://letterboxd.com/film/{title.lower().replace(' ', '-')}/,\n"
                   for pos, title, year in rows)
    return (f"Date,Name,Tags,URL,Description\n2024-03-01,{name},,,\n\n"
            f"Position,Name,Year,URL,Description\n{body}").encode()


@pytest.fixture
def shelf_client(client):
    """Two Letterboxd lists over the seeded library: 'shelf' has nothing seen (films 113, 116, 505 are unwatched
    library films), 'mixed' has one seen film (101) and one with stored details only (9999), 'lost' has no
    resolved film at all. The order of each list is its Position, not the file order."""
    from conftest import det
    shelf = _csv("Shelf", [(2, "Sci Epic", 2021), (1, "Drama Three", 2010), (3, "Epsilon Future", 2022)])
    mixed = _csv("Mixed", [(1, "Alpha Heist", 2015), (2, "Missing Pick", 2020)])
    lost = _csv("Lost", [(1, "Nothing Here", 1990)])
    with db.session(client.cfg.db_path) as c:
        lb.apply_export(c, lb.parse_export({"lists/shelf.csv": shelf, "lists/mixed.csv": mixed,
                                            "lists/lost.csv": lost}))
        ids = {"Sci Epic": 116, "Drama Three": 113, "Epsilon Future": 505, "Alpha Heist": 101,
               "Missing Pick": 9999}
        for name, tid in ids.items():
            c.execute("UPDATE lb_list_films SET tmdb_id=?, resolve_state=1 WHERE name=?", (tid, name))
        c.execute("INSERT INTO tmdb_details(tmdb_id,json) VALUES(9999,?)",
                  (json.dumps(det(9999, "Missing Pick", 2020, ["Drama"], va=6.5, vc=300)),))
    client.app.state.engine.invalidate()
    return client


def test_lblist_groups_are_always_shown_in_list_order(shelf_client):
    r = shelf_client.get("/api/completions").json()
    by = {g["key"]: g for g in r["groups"]}
    shelf = by["lblist-shelf"]
    assert (shelf["kind"], shelf["name"], shelf["seen"], shelf["total"], shelf["available"]) == (
        "lblist", "Shelf", 0, 3, 3)
    assert shelf["ordered"] is True
    assert [(f["title"], f["rank"], f["state"]) for f in shelf["films"]] == [
        ("Drama Three", 1, "available"), ("Sci Epic", 2, "available"), ("Epsilon Future", 3, "available")]
    assert by["lblist-mixed"]["seen"] == 1 and by["lblist-mixed"]["total"] == 2
    assert "lblist-lost" not in by                          # no film resolved: nothing to show


def test_lblist_counts_and_chips(shelf_client):
    r = shelf_client.get("/api/completions").json()
    assert r["counts"]["lblist"] == 2 and r["counts"]["list"] == 0
    chip = shelf_client.get("/api/completions", params={"kind": "list"}).json()
    assert {"lblist-shelf", "lblist-mixed"} <= {g["key"] for g in chip["groups"]}
    only = shelf_client.get("/api/completions", params={"kind": "lblist"})
    assert only.status_code == 200 and only.json()["groups"]


def test_lblist_group_endpoint_and_film_state(shelf_client):
    g = shelf_client.get("/api/completions/lblist-mixed").json()
    assert [(f["tmdb_id"], f["state"]) for f in g["films"]] == [(101, "seen"), (9999, "missing")]
    assert shelf_client.get("/api/completions/lblist-lost").status_code == 404
