import random
from datetime import datetime, timedelta, timezone

from movienight import recommender as rec, queries

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def meta(genres, directors=(), cast=(), keywords=(), year=2010, runtime=100, va=7.0, vc=2000):
    return {"genres": list(genres), "directors": list(directors), "cast": list(cast), "keywords": list(keywords),
            "year": year, "runtime": runtime, "vote_average": va, "vote_count": vc, "language": "en", "countries": ["US"]}


def world():
    hist = [
        rec.Hist(1, "Drive", 2011, 1, 4.5, True, True, NOW - timedelta(days=100),
                 meta(["Crime", "Drama"], ["Nicolas Refn"], ["Ryan G"], ["heist"]), recs=[21]),
        rec.Hist(2, "Bronson", 2008, 2, 4.0, False, True, NOW - timedelta(days=200),
                 meta(["Crime", "Drama"], ["Nicolas Refn"], ["Tom H"], ["prison"])),
        rec.Hist(3, "Notting", 1999, 3, 2.0, False, True, NOW - timedelta(days=300),
                 meta(["Romance", "Comedy"], ["R Michell"], ["Hugh G"], [], 1999)),
        rec.Hist(4, "Plain Drama", 2000, 4, 3.5, False, True, NOW - timedelta(days=300), meta(["Drama"], year=2000)),
        rec.Hist(5, "Rom Two", 2003, 5, 1.5, False, True, NOW - timedelta(days=300), meta(["Romance"], year=2003)),
    ]
    cands = [
        rec.Cand(21, "Neon Demon", 2016, 21, meta(["Crime", "Drama"], ["Nicolas Refn"], ["Elle F"])),
        rec.Cand(22, "Sweet Rom", 2018, 22, meta(["Romance", "Comedy"], ["R Michell"], ["Hugh G"], year=2018)),
        rec.Cand(23, "Generic Drama", 2012, 23, meta(["Drama"], year=2012, va=6.0)),
        rec.Cand(24, "Watchlisted Horror", 2019, 24, meta(["Horror"], year=2019), on_watchlist=True),
        rec.Cand(25, "Seen it", 2011, 25, meta(["Crime"]), lb_watched=True),
        rec.Cand(26, "Fresh Crime", 2024, 26, meta(["Crime"], year=2024), added_at=NOW - timedelta(days=3)),
    ]
    for i in range(30):   # filler so percentiles are meaningful
        cands.append(rec.Cand(100 + i, f"Filler {i}", 1990 + i % 30, None,
                              meta(["Drama" if i % 2 else "Action"], year=1990 + i % 30, va=5.5 + (i % 5) / 4)))
    return hist, cands


def test_affinities_shrink_and_signs():
    hist, cands = world()
    p = rec.build_profile(hist, NOW)
    assert p.stats["genre"]["Crime"].aff > 0 > p.stats["genre"]["Romance"].aff
    # one liked 4.5 film must not beat two good ones by the same director
    assert p.stats["director"]["Nicolas Refn"].aff > p.stats["director"]["R Michell"].aff
    assert abs(p.stats["cast"]["Ryan G"].aff) < 0.5            # single film: shrunk
    assert p.stats["cast"]["Ryan G"].aff < p.stats["director"]["Nicolas Refn"].aff


def test_liked_unrated_positive_and_watched_unrated_neutral():
    h1 = rec.Hist(1, "a", liked=True)
    h2 = rec.Hist(2, "b")
    assert rec.film_signal(h1, 3.4, NOW)[0] > 0.5
    assert 0 <= rec.film_signal(h2, 3.4, NOW)[0] < 0.1
    old = rec.Hist(3, "c", rating=5, date=NOW - timedelta(days=365 * 20))
    new = rec.Hist(3, "c", rating=5, date=NOW)
    assert rec.film_signal(new, 3, NOW)[1] > rec.film_signal(old, 3, NOW)[1]


def test_ranking_match_spread_and_reasons():
    hist, cands = world()
    p = rec.score_candidates(hist, cands, now=NOW)
    by = {c.id: c for c in cands}
    assert by[21].match > by[22].match and by[21].match > by[23].match
    assert by[24].match > by[23].match                      # watchlist boost
    unwatched = sorted(c.match for c in cands if not c.watched)
    assert unwatched[-1] >= 85 and unwatched[-1] <= 99
    assert 35 <= unwatched[len(unwatched) // 2] <= 65
    assert all(1 <= c.match <= 99 for c in cands)
    texts = [r["text"] for r in rec.reasons_for(by[21], p)]
    assert any("Fans of Drive (you gave it ★★★★½) also love this" == t for t in texts)
    assert any(t == "You rated 2 films by Nicolas Refn ★★★★ on average" for t in texts)
    kinds = [r["kind"] for r in rec.reasons_for(by[24], p)]
    assert kinds[0] == "watchlist"
    assert 1 <= len(rec.reasons_for(by[100], p)) <= 4
    assert any(r["kind"] == "fresh" for r in rec.reasons_for(by[26], p))
    assert [r["text"] for r in rec.reasons_for(by[21], p)][0]


def test_idf_downweights_common_genre():
    hist, cands = world()
    for c in cands:
        c.feats = rec.features(c.meta)
    idf = rec.build_idf(hist, cands)
    assert idf["genre"]["Drama"] < idf["genre"]["Action"]


def test_because():
    hist, cands = world()
    p = rec.score_candidates(hist, cands, now=NOW)
    b = rec.because(cands[0], hist, p)
    assert b and b[0]["title"] == "Drive" and b[0]["my_rating"] == 4.5


def test_filters_moods_sort_facets():
    hist, cands = world()
    rec.score_candidates(hist, cands, now=NOW)
    f = queries.Filters()
    shown = queries.apply_filters(cands, f, {})
    assert 25 not in {c.id for c in shown}                        # watched excluded
    assert 25 in {c.id for c in queries.apply_filters(cands, queries.Filters(include_watched=True), {})}
    assert 21 not in {c.id for c in queries.apply_filters(cands, f, {21: "x"})}
    assert [c.id for c in queries.apply_filters(cands, queries.Filters(watchlist_only=True), {})] == [24]
    assert {c.id for c in queries.apply_filters(cands, queries.Filters(mood="scary"), {})} == {24}
    light = {c.id for c in queries.apply_filters(cands, queries.Filters(mood="light"), {})}
    assert 22 in light and 21 not in light
    assert [c.id for c in queries.apply_filters(cands, queries.Filters(q="neon"), {})] == [21]
    assert all(c.year >= 2018 for c in queries.apply_filters(cands, queries.Filters(min_year=2018), {}))
    srt = queries.sort_cands(shown, "year")
    assert srt[0].year == 2024
    fac = queries.facets(cands, queries.Filters(genres=["Horror"]), {})
    assert {"name": "Crime", "count": 2} in fac["genres"] and fac["max_year"] == 2024
    assert len(queries.MOODS) >= 6


def test_pick_weighted_exclude_and_diverse_alternatives():
    hist, cands = world()
    rec.score_candidates(hist, cands, now=NOW)
    shown = queries.apply_filters(cands, queries.Filters(), {})
    rng = random.Random(1)
    top = queries.sort_cands(shown, "match")[0].id
    wins = sum(queries.pick(shown, set(), rng)[0].id == top for _ in range(200))
    assert wins > 30                                  # strongly favoured, not deterministic
    ids = {queries.pick(shown, set(), rng)[0].id for _ in range(100)}
    assert len(ids) > 1
    chosen, alts = queries.pick(shown, {top}, rng)
    assert chosen.id != top and top not in {a.id for a in alts}
    assert len(alts) == 3 and chosen.id not in {a.id for a in alts}
    assert queries.pick([], set()) is None


def test_recent_era_window_and_year_fallback(monkeypatch):
    from datetime import date
    assert queries.RECENT_MONTHS == 18
    assert "recent" not in queries.MOOD_BY_ID and "classic" not in queries.MOOD_BY_ID
    hist, cands = world()
    rec.score_candidates(hist, cands, now=NOW)
    by_id = {c.id: c for c in cands}

    def recent(today):
        monkeypatch.setattr(queries, "today", lambda: today)
        return {c.id for c in queries.apply_filters(cands, queries.Filters(era="recent"), {})}

    # cutoff 2025-05-16 -> year >= 2025: 2024 film dropped
    assert 26 not in recent(date(2026, 11, 16))
    # cutoff 2023-12-31 (today 2025-06-30) -> 2024 kept
    assert 26 in recent(date(2025, 6, 30))
    # cutoff 2023-12-31 vs 2024-01-01: boundary on both sides
    assert queries.recent_cutoff() == date(2023, 12, 30)
    monkeypatch.setattr(queries, "today", lambda: date(2025, 7, 1))
    assert queries.recent_cutoff() == date(2024, 1, 1)
    assert 26 in recent(date(2025, 7, 1))
    monkeypatch.setattr(queries, "today", lambda: date(2026, 1, 1))
    assert queries.recent_cutoff() == date(2024, 7, 1)
    assert 26 in recent(date(2026, 1, 1))
    assert 26 not in recent(date(2027, 1, 1))     # cutoff 2025-07-01
    # year only: falls back on year, no year -> out
    by_id[26].year = None
    by_id[26].meta["year"] = 2026
    assert 26 in recent(date(2027, 1, 1))
    by_id[26].meta["year"] = None
    assert 26 not in recent(date(2027, 1, 1))
    by_id[26].year = 2026
    # combined with another filter
    monkeypatch.setattr(queries, "today", lambda: date(2026, 11, 16))
    f = queries.Filters(era="recent", genres=["Crime"])
    assert {c.id for c in queries.apply_filters(cands, f, {})} == {26}
    f = queries.Filters(era="recent", genres=["Horror"])
    assert queries.apply_filters(cands, f, {}) == []
    assert queries.recent_cutoff() == date(2025, 5, 16)
    monkeypatch.setattr(queries, "today", lambda: date(2026, 8, 31))
    assert queries.recent_cutoff() == date(2025, 2, 28)


def test_recent_era_uses_release_date_when_known(monkeypatch):
    from datetime import date
    hist, cands = world()
    rec.score_candidates(hist, cands, now=NOW)
    c = {c.id: c for c in cands}[26]
    monkeypatch.setattr(queries, "today", lambda: date(2026, 11, 17))   # cutoff 2025-05-17
    c.year = 2025
    for rd, expected in [("2025-01-10", False), ("2025-06-01", True), ("2025-05-17", True), ("2025-05-16", False)]:
        c.meta["release_date"] = rd
        assert queries.era_matches(c, "recent") is expected, rd
    for bad in ("", None, "2025", "not-a-date", "2025-13-40"):   # year rule: 2025 >= 2025
        c.meta["release_date"] = bad
        assert queries.era_matches(c, "recent") is True, bad
    c.year = 2024
    for bad in ("", "garbage"):
        c.meta["release_date"] = bad
        assert queries.era_matches(c, "recent") is False


def test_recent_era_excludes_unreleased(monkeypatch):
    from datetime import date
    hist, cands = world()
    rec.score_candidates(hist, cands, now=NOW)
    c = {c.id: c for c in cands}[26]
    monkeypatch.setattr(queries, "today", lambda: date(2026, 11, 17))
    c.year = 2026
    for rd, expected in [("2026-11-17", True), ("2026-11-18", False), ("2027-03-01", False)]:
        c.meta["release_date"] = rd
        assert queries.era_matches(c, "recent") is expected, rd
    c.meta["release_date"] = None
    c.year = 2027                                   # year only, after this year
    assert queries.era_matches(c, "recent") is False


def test_era_combines_with_mood(monkeypatch):
    from datetime import date
    hist, cands = world()
    rec.score_candidates(hist, cands, now=NOW)
    monkeypatch.setattr(queries, "today", lambda: date(2025, 6, 30))
    ids = lambda **kw: {c.id for c in queries.apply_filters(cands, queries.Filters(**kw), {})}
    assert ids(mood="scary", era="recent") == set()           # the horror film is from 2019
    assert ids(mood="tense", era="recent") == {26}
    assert ids(mood="scary") == {24} and ids(mood="scary", era="2010s") == {24}
    assert ids(mood="scary", era="1990s") == set()


def test_decade_and_classic_eras_and_public_list(monkeypatch):
    from datetime import date
    hist, cands = world()
    rec.score_candidates(hist, cands, now=NOW)
    monkeypatch.setattr(queries, "today", lambda: date(2025, 6, 30))
    by_id = {c.id: c for c in cands}
    assert queries.era_matches(by_id[21], "2010s") and not queries.era_matches(by_id[21], "2020s")
    assert queries.era_matches(by_id[26], "2020s")
    assert queries.era_matches(by_id[100], "1990s")
    assert queries.parse_era("1970s") is None and queries.parse_era("19x0s") is None and queries.parse_era("x") is None
    eras = queries.eras_public(cands)
    ids = [e["id"] for e in eras]
    assert ids == ["recent", "2020s", "2010s", "2000s", "1990s"]       # no classic film, newest decade first
    assert all(set(e) == {"id", "label", "description"} for e in eras)
    assert queries.eras_public(cands[:1]) == [
        {"id": "2010s", "label": "2010s", "description": "Released in the 2010s"}]
    by_id[100].year, by_id[100].meta["year"] = 1965, 1965
    assert queries.era_matches(by_id[100], "classic") and not queries.era_matches(by_id[100], "1960s")
    assert queries.eras_public(cands)[-1]["id"] == "classic"


def test_just_arrived_mood(monkeypatch):
    from datetime import date
    hist, cands = world()
    rec.score_candidates(hist, cands, now=NOW)
    monkeypatch.setattr(queries, "today", lambda: date(2025, 6, 30))
    at = lambda d: datetime(2025, 6, 30, 12, tzinfo=timezone.utc) - timedelta(days=d)
    for c in cands:
        c.added_at = None
    a, b, n, none = cands[:4]
    a.added_at, b.added_at = at(10), at(40)
    n.added_at = at(10).replace(tzinfo=None)        # naive stamps work too
    a.year = b.year = 2012
    a.meta["year"] = b.meta["year"] = 2012
    ids = lambda **kw: {c.id for c in queries.apply_filters(cands, queries.Filters(**kw), {})}
    assert ids(mood="just-arrived") == {a.id, n.id}   # 40 days old and no added_at are out
    assert a.id in ids(mood="just-arrived", era="2010s") and b.id not in ids(mood="just-arrived", era="2010s")
    assert a.id not in ids(mood="just-arrived", era="1990s")


# --------------------------------------------------------------------------- absolute rating thresholds (#85)

def test_rating_signal_absolute_thresholds():
    def sig(r, liked=False, mean=3.6):
        return rec.film_signal(rec.Hist(1, "x", rating=r, liked=liked), mean, NOW)[0]

    for mean in (2.8, 3.6, 4.2):                            # independent of the user's mean
        assert sig(3.0, mean=mean) < -0.2                   # bad: pushes similar films down
        assert 0 <= sig(3.5, mean=mean) <= 0.15             # acceptable: about neutral
        assert sig(4.0, mean=mean) > 0                      # good
    assert sig(4.0) < sig(4.5) < sig(5.0) <= 1.0 and sig(0.5) == -1.0
    assert sig(3.0, liked=True) <= 0 and sig(2.0, liked=True) <= 0     # a like never makes a low rating positive
    assert 0 <= sig(3.5, liked=True) <= 0.15
    assert sig(4.0, liked=True) > sig(4.0) and sig(5.0, liked=True) == 1.0
    assert all(-1 <= sig(r / 2, lk) <= 1 for r in range(1, 11) for lk in (False, True))


def _mediocre_world():
    """Films rated 3.0-3.5 (some liked) sharing a director, cast and recommendations with the candidates."""
    def m(d, c, k):
        return meta(["Thriller"], [d], [c], k)

    hist = [
        rec.Hist(1, "Meh One", 2010, 1, 3.5, True, True, NOW, m("Dir A", "Actor A", ["k1", "k2", "k3"]), recs=[31, 32]),
        rec.Hist(2, "Meh Two", 2011, 2, 3.0, True, True, NOW, m("Dir B", "Actor B", ["k1", "k2", "k3"]), recs=[31, 32]),
        rec.Hist(3, "Good One", 2012, 3, 4.0, False, True, NOW, m("Dir C", "Actor C", ["k4"]), recs=[33]),
        rec.Hist(4, "Okay", 2013, 4, 3.5, False, True, NOW, m("Dir C", "Actor D", ["k4"]), recs=[33]),
    ]
    cands = [
        rec.Cand(31, "Cand A", 2020, 31, m("Dir A", "Actor A", ["k1", "k2", "k3"])),
        rec.Cand(32, "Cand B", 2020, 32, m("Dir B", "Actor B", ["k1", "k2", "k3"])),
        rec.Cand(33, "Cand C", 2020, 33, m("Dir C", "Actor D", ["k4"])),
        rec.Cand(34, "Voted", 2020, 34, m("Dir B", "Actor B", ["k1", "k2", "k3"]), vote=1),
    ]
    return hist, cands


def test_reasons_cite_only_good_or_voted_films():
    hist, cands = _mediocre_world()
    p = rec.score_candidates(hist, cands, now=NOW)
    low = {"Meh One", "Meh Two", "Okay"}
    for c in cands:
        for r in rec.reasons_for(c, p, limit=10):
            assert r["params"].get("title") not in low, r
        for b in rec.because(c, hist, p):
            assert b["title"] not in low, b
            assert (b["my_rating"] or 0) >= rec.RATING_GOOD or (b["my_vote"] or 0) > 0 or b["liked"], b
    by = {c.id: c for c in cands}
    # the 4-star film is the director's reference, never the 3.5 one
    assert p.stats["director"]["Dir C"].best[1] == "Good One"
    assert p.stats["director"]["Dir A"].best is None
    assert by[33].comps["similar"][1].title == "Good One"
    # a thumbs-up film may be cited
    assert any(b["title"] == "Voted" for b in rec.because(by[32], hist, p))


def test_similar_seeds_exclude_films_below_four_stars():
    hist, _ = _mediocre_world()
    hist.append(rec.Hist(5, "Loved Unrated", 2014, 5, None, True, True, NOW, meta(["Drama"]), recs=[32]))
    p = rec.build_profile(hist, NOW)
    idx = rec.collab_index(hist, p)
    seeds = {h.title for lst in idx.values() for _, h in lst}
    assert seeds == {"Good One", "Loved Unrated"}
    assert 31 not in idx and idx[32][0][1].title == "Loved Unrated"


def test_rewatch_filter_keeps_only_watched_favourites():
    mk = lambda i, **kw: rec.Cand(i, f"R{i}", 2000, None, kw.pop("meta", meta(["Drama"])), **kw)
    extra = [mk(901, lb_watched=True, vote=rec.LOVE), mk(902, lb_watched=True, liked=True),
             mk(903, lb_watched=True, my_rating=4.0), mk(904, lb_watched=True, my_rating=3.5),
             mk(905, vote=rec.LOVE), mk(906, lb_watched=True, my_rating=4.5, meta=meta(["Horror"]))]
    f = queries.Filters(rewatch=True)
    assert {c.id for c in queries.apply_filters(extra, f, {})} == {901, 902, 903, 906}
    assert {c.id for c in queries.apply_filters(extra, queries.Filters(rewatch=True, mood="scary"), {})} == {906}
    assert {c.id for c in queries.apply_filters(extra, f, {901: "x"})} == {902, 903, 906}


def test_rewatch_pick_favours_long_unseen_films():
    now = datetime.now(timezone.utc)
    old = rec.Cand(1, "Old", 2000, None, meta(["Drama"]), lb_watched=True, last_watched=now - timedelta(days=5 * 365))
    new = rec.Cand(2, "New", 2000, None, meta(["Drama"]), lb_watched=True, last_watched=now - timedelta(days=7))
    for c in (old, new):
        c.match = 70
    rng = random.Random(3)
    wins = sum(queries.pick([old, new], set(), rng, rewatch=True)[0].id == 1 for _ in range(200))
    assert wins > 150


def test_rewatch_thumb_up_is_a_favourite_and_thumb_down_vetoes():
    mk = lambda i, **kw: rec.Cand(i, f"T{i}", 2000, None, meta(["Drama"]), **kw)
    extra = [mk(911, lb_watched=True, vote=1), mk(912, lb_watched=True, vote=-1, my_rating=4.5),
             mk(913, lb_watched=True, vote=-1, liked=True), mk(914, vote=1)]
    got = {c.id for c in queries.apply_filters(extra, queries.Filters(rewatch=True), {})}
    assert got == {911}


def test_fav_weight_half_for_thumb_only():
    mk = lambda **kw: rec.Cand(1, "W", 2000, None, meta(["Drama"]), lb_watched=True, **kw)
    assert mk(vote=1).fav_weight == 0.5
    assert mk(vote=rec.LOVE).fav_weight == 1.0
    assert mk(liked=True).fav_weight == 1.0
    assert mk(my_rating=4.0).fav_weight == 1.0
    assert mk(vote=1, my_rating=4.0).fav_weight == 1.0


def test_rewatch_pick_prefers_loved_over_thumb_up():
    last = datetime.now(timezone.utc) - timedelta(days=365)
    loved = rec.Cand(1, "Loved", 2000, None, meta(["Drama"]), lb_watched=True, vote=rec.LOVE, last_watched=last)
    thumb = rec.Cand(2, "Thumb", 2000, None, meta(["Drama"]), lb_watched=True, vote=1, last_watched=last)
    for c in (loved, thumb):
        c.match = 70
    rng = random.Random(7)
    wins = sum(queries.pick([loved, thumb], set(), rng, rewatch=True)[0].id == 1 for _ in range(300))
    assert wins > 0.58 * 300


def test_animation_filter():
    hist, cands = world()
    cands[0].meta["genres"] = ["Animation", "Drama"]            # Neon Demon (21)
    ids = lambda **kw: {c.id for c in queries.apply_filters(cands, queries.Filters(**kw), {})}
    both = ids()
    assert 21 in both
    assert ids(animation="only") == {21}
    assert ids(animation="exclude") == both - {21}
    # unlike the genre filter, the animation one still applies when facets skip genres
    assert 21 not in {c.id for c in queries.apply_filters(cands, queries.Filters(animation="exclude"), {}, skip_genre=True)}


def test_calibration_empty():
    assert rec.calibration([]) is None


def test_score_outside_matches_an_identical_library_film():
    hist, cands = world()
    prof = rec.score_candidates(hist, cands, now=NOW)
    c = next(c for c in cands if not c.watched and not c.on_watchlist and c.vote is None
             and c.comps["fresh"][0] == 0 and "ai" not in c.comps)
    got = rec.score_outside(c.meta, c.tmdb_id, prof, rec.build_idf(hist, cands), rec.collab_index(hist, prof),
                            rec.calibration(cands))
    assert got == c.match


def test_score_outside_matches_identical_watchlisted_films():
    """Tied watchlisted films: a last-bit difference in the taste value would jump over the whole tie."""
    cands = [rec.Cand(i, f"Tied {i}", 2010, i, meta(["Drama"]), on_watchlist=True) for i in range(1, 9)]
    cands += [rec.Cand(9, "Low", 2010, 9, meta(["Drama"], va=3.0)), rec.Cand(10, "High", 2010, 10, meta(["Drama"], va=9.0))]
    prof = rec.score_candidates([], cands, now=NOW)
    idf, cidx, cal = rec.build_idf([], cands), rec.collab_index([], prof), rec.calibration(cands)
    for c in cands:
        assert rec.score_outside(c.meta, c.tmdb_id, prof, idf, cidx, cal, on_watchlist=c.on_watchlist) == c.match


def test_score_outside_leaves_library_scores_alone():
    hist, cands = world()
    prof = rec.score_candidates(hist, cands, now=NOW)
    snapshot = [(c.id, c.raw, c.match) for c in cands]
    cal = rec.calibration(cands)
    idf, cidx = rec.build_idf(hist, cands), rec.collab_index(hist, prof)
    for m in (meta(["Crime"], ["Nicolas Refn"]), meta(["Horror"], year=1970, va=3.0)):
        score = rec.score_outside(m, 999, prof, idf, cidx, cal, on_watchlist=True, vote=rec.LOVE)
        assert score is not None and 1 <= score <= 99
    assert [(c.id, c.raw, c.match) for c in cands] == snapshot


def test_score_outside_thin_details():
    hist, cands = world()
    prof = rec.score_candidates(hist, cands, now=NOW)
    idf, cidx = rec.build_idf(hist, cands), rec.collab_index(hist, prof)
    cal = rec.calibration(cands)
    assert rec.score_outside(meta([]), 999, prof, idf, cidx, cal) is None
    assert rec.score_outside(meta(["Drama"]), 999, prof, idf, cidx, None) is None
