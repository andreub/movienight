from datetime import date, timedelta

import pytest

from movienight import queries, recommender as rec
from movienight.queries import SEASONS, current_season, easter, season_window


@pytest.mark.parametrize("y,d", [(2026, date(2026, 4, 5)), (2027, date(2027, 3, 28)), (2028, date(2028, 4, 16))])
def test_easter(y, d):
    assert easter(y) == d


@pytest.mark.parametrize("d,sid", [
    (date(2026, 12, 3), "christmas"), (date(2027, 1, 5), "christmas"), (date(2027, 1, 10), "winter"),
    (date(2027, 3, 15), "fathers-day"), (date(2027, 3, 25), "holy-week"), (date(2026, 11, 1), "halloween"),
    (date(2026, 11, 24), "thanksgiving"), (date(2026, 9, 20), "autumn"), (date(2027, 5, 20), "spring"),
    (date(2026, 11, 10), "mystery-evenings"), (date(2026, 4, 10), "spring"), (date(2026, 5, 2), "mothers-day"),
])
def test_current_season(d, sid):
    assert current_season(d)["id"] == sid


@pytest.mark.parametrize("year", [2026, 2027])
def test_windows_are_ordered(year):
    for s in SEASONS:
        start, end = s["window"](year)
        assert start <= end, s["id"]


def test_season_window_none_outside():
    s = next(x for x in SEASONS if x["id"] == "christmas")
    assert season_window(s, date(2026, 6, 1)) is None


def _cand(kws):
    meta = {"genres": ["Drama"], "keywords": kws, "year": 2010, "runtime": 100}
    return rec.Cand(1, "X", 2010, 1, meta)


def test_mood_matches_season_keywords():
    xmas = queries.MOOD_BY_ID["christmas"]
    assert queries.mood_matches(xmas, _cand(["Christmas"]))
    assert not queries.mood_matches(xmas, _cand(["heist"]))


def test_oscars_vote_bounds():
    oscars = queries.MOOD_BY_ID["oscars"]

    def c(**m):
        return rec.Cand(1, "X", 2010, 1, {"genres": ["Drama"], "keywords": [], **m})
    assert queries.mood_matches(oscars, c(vote_average=8.1, vote_count=5000))
    assert not queries.mood_matches(oscars, c(vote_average=8.1, vote_count=100))
    assert not queries.mood_matches(oscars, c(vote_count=5000))


def test_every_day_has_an_active_season():
    for y in (2026, 2027, 2028):
        d = date(y, 1, 1)
        while d.year == y:
            assert any(queries.season_window(s, d) for s in queries.SEASONS), d
            d += timedelta(1)
