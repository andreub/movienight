"""Filters, moods, sorting, facets and the weighted-random pick over scored candidates."""
from __future__ import annotations

import math
import random
from datetime import date, datetime, timedelta, timezone
from dataclasses import dataclass, field

from .recommender import Cand
from .util import norm_title

# "Recent" mood window, counted back from today at request time.
RECENT_MONTHS = 18


def today() -> date:  # separate function so tests can patch the clock
    return date.today()


def recent_cutoff() -> date:
    t = today()
    m = t.year * 12 + t.month - 1 - RECENT_MONTHS
    y, mo = divmod(m, 12)
    mo += 1
    last = [31, 29 if y % 4 == 0 and (y % 100 or y % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][mo - 1]
    return date(y, mo, min(t.day, last))


# Moods are data (SEASONS below are moods too, with a `window`): every key is optional. A film matches when
#   (it has one of `genres` OR one of `keywords` OR contains all genres of one `genre_sets` entry)
#   AND none of `not_genres` AND runtime/year bounds hold.
MOODS: list[dict] = [
    {"id": "light", "label": "Something light", "emoji": "🍿", "description": "Comedy, romance, feel-good",
     "genres": ["Comedy", "Romance", "Family", "Animation", "Music"],
     "keywords": ["feel-good", "feel good", "heartwarming"],
     "not_genres": ["Horror", "War", "Thriller", "Crime"]},
    {"id": "tense", "label": "On the edge of my seat", "emoji": "😬", "description": "Thrillers, crime, mystery",
     "genres": ["Thriller", "Crime", "Mystery"], "keywords": ["suspense", "heist", "manhunt"],
     "not_genres": ["Comedy", "Family", "Animation"]},
    {"id": "scary", "label": "Scare me", "emoji": "👻", "description": "Horror and things that go bump",
     "genres": ["Horror"], "keywords": ["slasher", "haunted house", "supernatural horror", "possession"]},
    {"id": "mind-bending", "label": "Mind-bending", "emoji": "🌀", "description": "Sci-fi puzzles and twisty stories",
     "genre_sets": [["Science Fiction", "Mystery"], ["Science Fiction", "Thriller"], ["Fantasy", "Mystery"]],
     "keywords": ["time travel", "dream", "twist ending", "parallel universe", "simulated reality",
                  "alternate reality", "psychological thriller", "mindfuck", "memory loss", "time loop"]},
    {"id": "epic", "label": "Go epic", "emoji": "⚔️", "description": "Big stories, war, adventure, history",
     "genres": ["War", "History", "Adventure", "Fantasy", "Western"], "min_runtime": 115},
    {"id": "heartfelt", "label": "Something heartfelt", "emoji": "💛", "description": "Moving dramas and human stories",
     "genre_sets": [["Drama", "Romance"], ["Drama", "Family"], ["Drama", "Music"], ["Drama", "Comedy"]],
     "keywords": ["coming of age", "friendship", "family relationships", "grief", "love"],
     "not_genres": ["Horror", "Thriller", "War"]},
    {"id": "short", "label": "Short (under 95 min)", "emoji": "⏱️", "description": "Done before you know it",
     "max_runtime": 94},
    {"id": "just-arrived", "label": "Just arrived", "emoji": "🆕",
     "description": "Added to your library in the last 30 days", "added_within_days": 30},
]


def easter(year: int) -> date:  # anonymous Gregorian algorithm (Meeus/Jones/Butcher)
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    g = (b - (b + 8) // 25 + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _fixed(m1: int, d1: int, m2: int, d2: int):
    def window(year: int) -> tuple[date, date]:
        return date(year, m1, d1), date(year + 1 if (m2, d2) < (m1, d1) else year, m2, d2)
    return window


def _easter_rel(a: int, b: int):
    def window(year: int) -> tuple[date, date]:
        e = easter(year)
        return e + timedelta(a), e + timedelta(b)
    return window


def _mothers_day(year: int) -> tuple[date, date]:  # Spain: first Sunday of May
    d = date(year, 5, 1)
    s = d + timedelta((6 - d.weekday()) % 7)
    return s - timedelta(6), s


def _thanksgiving(year: int) -> tuple[date, date]:  # 4th Thursday of November
    d = date(year, 11, 1)
    t = d + timedelta((3 - d.weekday()) % 7 + 21)
    return date(year, 11, 20), t


# Seasonal moods: same shape as MOODS plus `window` (year -> (start, end), inclusive).
# The API lists only the one for the current or next upcoming season (current_season).
SEASONS: list[dict] = [
    {"id": "christmas", "label": "Christmas", "emoji": "🎄", "description": "Christmas and holiday films",
     "window": _fixed(12, 1, 1, 6),
     "keywords": ["christmas", "santa claus", "christmas eve", "christmas tree", "christmas party", "elves",
                  "reindeer", "new year's eve", "saving christmas", "christmas miracle", "christmas present",
                  "christmas parade"]},
    {"id": "winter", "label": "Winter", "emoji": "❄️", "description": "Snowbound stories and cold places",
     "window": _fixed(1, 7, 2, 28),
     "keywords": ["snow", "winter", "skiing", "blizzard", "cabin", "arctic", "antarctica"]},
    {"id": "valentines", "label": "Valentine's Day", "emoji": "💘", "description": "Love stories for two",
     "window": _fixed(2, 1, 2, 14),
     "keywords": ["valentine's day", "love at first sight"],
     "genre_sets": [["Romance", "Comedy"], ["Romance", "Drama"]], "not_genres": ["Horror", "War"]},
    {"id": "carnival", "label": "Carnival", "emoji": "🎭", "description": "Masks, costumes and parties",
     "window": _easter_rel(-52, -46),
     "keywords": ["carnival", "mask"]},
    {"id": "oscars", "label": "Awards season", "emoji": "🏆", "description": "Acclaimed, award-calibre films",
     "window": _fixed(2, 20, 3, 15),
     "min_vote_average": 7.8, "min_vote_count": 2000},
    {"id": "fathers-day", "label": "Father's Day", "emoji": "👨‍👦", "description": "Fathers and their kids",
     "window": _fixed(3, 12, 3, 19),
     "keywords": ["father son relationship", "father daughter relationship", "single father", "father"]},
    {"id": "holy-week", "label": "Holy Week", "emoji": "✝️",
     "description": "Biblical epics and sword-and-sandal classics", "window": _easter_rel(-7, 1),
     "keywords": ["bible", "christianity", "ancient rome", "sword and sandal", "roman empire", "peplum"]},
    {"id": "sant-jordi", "label": "Book Day", "emoji": "📚", "description": "Great book adaptations",
     "window": _fixed(4, 16, 4, 23),
     "keywords": ["based on novel or book", "based on short story", "based on play or musical"]},
    {"id": "may-the-4th", "label": "May the 4th", "emoji": "🌌", "description": "Star Wars and space operas",
     "window": _fixed(4, 27, 5, 4),
     "keywords": ["space opera", "galaxy", "spaceship"],
     "genre_sets": [["Science Fiction", "Adventure"]]},
    {"id": "mothers-day", "label": "Mother's Day", "emoji": "👩‍👧", "description": "Mothers and their kids",
     "window": _mothers_day,
     "keywords": ["mother daughter relationship", "mother son relationship", "single mother", "motherhood", "mother"]},
    {"id": "pride", "label": "Pride", "emoji": "🏳️‍🌈", "description": "LGBTQ+ stories",
     "window": _fixed(6, 1, 6, 30),
     "keywords": ["lgbt", "gay theme", "lesbian", "transgender", "lgbt teen", "queer"]},
    {"id": "summer", "label": "Summer", "emoji": "☀️", "description": "Holidays, beaches and road trips",
     "window": _fixed(7, 1, 8, 31),
     "keywords": ["summer", "summer vacation", "summer camp", "beach", "road trip", "shark", "vacation"]},
    {"id": "back-to-school", "label": "Back to school", "emoji": "🎒",
     "description": "Schools, teachers and growing up", "window": _fixed(9, 1, 9, 15),
     "keywords": ["high school", "school", "teacher", "college", "coming of age", "student"]},
    {"id": "halloween", "label": "Halloween", "emoji": "🎃", "description": "Witches, ghosts and trick-or-treat",
     "window": _fixed(10, 1, 11, 2),
     "keywords": ["halloween", "witch", "pumpkin", "ghost", "vampire", "day of the dead",
                  "werewolf", "zombie"]},
    # Broad background seasons: they fill the gaps; any shorter season active the same day wins.
    {"id": "spring", "label": "Spring", "emoji": "🌸", "description": "Weddings, countryside and new beginnings",
     "window": _fixed(3, 20, 5, 31),
     "keywords": ["wedding", "countryside", "nature", "garden", "forest", "village", "bicycle"]},
    {"id": "autumn", "label": "Autumn", "emoji": "🍂", "description": "Melancholy, nostalgia and small towns",
     "window": _fixed(9, 16, 11, 30),
     "keywords": ["melancholy", "nostalgia", "small town", "autumn", "rain", "fog", "library", "book"]},
    {"id": "mystery-evenings", "label": "Mystery evenings", "emoji": "🔍",
     "description": "Detectives and whodunits for long evenings", "window": _fixed(11, 3, 11, 19),
     "keywords": ["detective", "whodunit", "murder mystery", "mystery"]},
    {"id": "thanksgiving", "label": "Thanksgiving", "emoji": "🦃", "description": "Family gatherings around the table",
     "window": _thanksgiving,
     "keywords": ["family reunion", "dysfunctional family", "family dinner"]},
]
MOOD_BY_ID = {m["id"]: m for m in MOODS + SEASONS}


def season_window(s: dict, d: date) -> tuple[date, date] | None:
    for y in (d.year - 1, d.year, d.year + 1):
        start, end = s["window"](y)
        if start <= d <= end:
            return start, end
    return None


def current_season(d: date | None = None) -> dict:
    d = d or today()
    active = [(w[1] - w[0], i) for i, s in enumerate(SEASONS) if (w := season_window(s, d))]
    if active:
        return SEASONS[min(active)[1]]
    upcoming = [(s["window"](y)[0], i) for i, s in enumerate(SEASONS) for y in (d.year, d.year + 1)
                if s["window"](y)[0] > d]
    return SEASONS[min(upcoming)[1]]


def moods_public() -> list[dict]:
    return [{k: m[k] for k in ("id", "label", "emoji", "description")} for m in [current_season(), *MOODS]]


def _release_date(c: Cand) -> date | None:
    try:
        return date.fromisoformat(str(c.meta.get("release_date") or ""))
    except ValueError:
        return None


def _is_recent(c: Cand, year) -> bool:
    # exact TMDB release date when known; otherwise only the year: year >= year of the cutoff date
    d = _release_date(c)
    if d:
        return recent_cutoff() <= d <= today()
    return bool(year and recent_cutoff().year <= year <= today().year)


def mood_matches(mood: dict, c: Cand) -> bool:
    genres = set(c.meta.get("genres") or [])
    kws = {k.lower() for k in c.meta.get("keywords") or []}
    runtime, year = c.meta.get("runtime"), c.year or c.meta.get("year")
    if mood.get("not_genres") and genres & set(mood["not_genres"]):
        return False
    if "max_runtime" in mood and not (runtime and runtime <= mood["max_runtime"]):
        return False
    if "min_runtime" in mood and not (runtime and runtime >= mood["min_runtime"]):
        return False
    if "max_year" in mood and not (year and year <= mood["max_year"]):
        return False
    if "min_year" in mood and not (year and year >= mood["min_year"]):
        return False
    if "min_vote_average" in mood and not (c.meta.get("vote_average") and c.meta["vote_average"] >= mood["min_vote_average"]):
        return False
    if "min_vote_count" in mood and not (c.meta.get("vote_count") and c.meta["vote_count"] >= mood["min_vote_count"]):
        return False
    if "added_within_days" in mood:
        if not c.added_at:
            return False
        added = c.added_at.astimezone(timezone.utc).date() if c.added_at.tzinfo else c.added_at.date()
        if not 0 <= (today() - added).days <= mood["added_within_days"]:
            return False
    content = ("genres" in mood) or ("keywords" in mood) or ("genre_sets" in mood)
    if not content:
        return True
    if genres & set(mood.get("genres", [])):
        return True
    if kws & {k.lower() for k in mood.get("keywords", [])}:
        return True
    return any(set(s) <= genres for s in mood.get("genre_sets", []))


# --------------------------------------------------------------------------- eras

FIRST_DECADE = 1980
CLASSIC_MAX_YEAR = 1979


def parse_era(era: str | None) -> tuple[str, int] | None:
    """("recent"|"classic", 0) or ("decade", start); None when malformed."""
    if era in ("recent", "classic"):
        return era, 0
    if era and len(era) == 5 and era[:4].isdigit() and era[4] == "s":
        start = int(era[:4])
        if start % 10 == 0 and start >= FIRST_DECADE:
            return "decade", start
    return None


def era_matches(c: Cand, era: str) -> bool:
    parsed = parse_era(era)
    if parsed is None:
        return False
    kind, start = parsed
    year = c.year or c.meta.get("year")
    if kind == "recent":
        return _is_recent(c, year)
    if not year:
        return False
    if kind == "classic":
        return year <= CLASSIC_MAX_YEAR
    return start <= year <= start + 9


def eras_public(cands: list[Cand]) -> list[dict]:
    """Eras present in the library: Recent, decades from 1980 (newest first), Classic."""
    out = []
    if any(era_matches(c, "recent") for c in cands):
        out.append({"id": "recent", "label": "Fresh releases", "description": "Released in the last 18 months"})
    years = {c.year or c.meta.get("year") for c in cands}
    decades = sorted({y // 10 * 10 for y in years if y and y >= FIRST_DECADE}, reverse=True)
    for d in decades:
        out.append({"id": f"{d}s", "label": f"{d}s", "description": f"Released in the {d}s"})
    if any(y and y <= CLASSIC_MAX_YEAR for y in years):
        out.append({"id": "classic", "label": "Classic", "description": "Before 1980"})
    return out


@dataclass
class Filters:
    mood: str | None = None
    era: str | None = None
    genres: list = field(default_factory=list)
    max_runtime: int | None = None
    min_year: int | None = None
    max_year: int | None = None
    watchlist_only: bool = False
    include_watched: bool = False
    rewatch: bool = False
    include_dismissed: bool = False
    server: str | None = None
    q: str | None = None
    animation: str | None = None     # "only" | "exclude" | None: animated films only / live action only / both


def apply_filters(cands: list[Cand], f: Filters, dismissed: dict, skip_genre: bool = False) -> list[Cand]:
    mood = MOOD_BY_ID.get(f.mood) if f.mood else None
    q = norm_title(f.q) if f.q else ""
    genres = set(f.genres)
    out = []
    for c in cands:
        if f.rewatch:
            if not (c.watched and c.favourite):
                continue
        elif not f.include_watched and c.watched:
            continue
        if not f.include_dismissed and c.id in dismissed:
            continue
        if f.watchlist_only and not c.on_watchlist:
            continue
        if f.server and not any(p["server_id"] == f.server for p in c.plex):
            continue
        year = c.year or c.meta.get("year")
        if f.min_year and not (year and year >= f.min_year):
            continue
        if f.max_year and not (year and year <= f.max_year):
            continue
        rt = c.meta.get("runtime")
        if f.max_runtime and not (rt and rt <= f.max_runtime):
            continue
        if genres and not skip_genre and not (genres & set(c.meta.get("genres") or [])):
            continue
        if f.animation:       # not skipped with skip_genre: the genre facets reflect it
            animated = "Animation" in (c.meta.get("genres") or [])
            if (f.animation == "only") != animated:
                continue
        if q:
            if not c.nt:
                c.nt = norm_title(c.title) + " " + norm_title(c.meta.get("original_title"))
            if q not in c.nt:
                continue
        if mood and not mood_matches(mood, c):
            continue
        if f.era and not era_matches(c, f.era):
            continue
        out.append(c)
    return out


def _rating_key(c: Cand) -> float:
    r = c.meta.get("vote_average")
    if r:
        return r
    return c.meta.get("plex_rating") or 0.0


SORTS = {
    "match": lambda c: (-c.match, -c.raw),
    "rating": lambda c: (-_rating_key(c), -c.match),
    "recent": lambda c: (-(c.added_at.timestamp() if c.added_at else 0), -c.match),
    "year": lambda c: (-(c.year or 0), -c.match),
    "runtime": lambda c: (c.meta.get("runtime") or 10**6, -c.match),
}


def sort_cands(cands: list[Cand], sort: str) -> list[Cand]:
    return sorted(cands, key=SORTS.get(sort, SORTS["match"]))


def facets(cands: list[Cand], f: Filters, dismissed: dict) -> dict:
    base = apply_filters(cands, f, dismissed, skip_genre=True)
    counts: dict[str, int] = {}
    years = []
    for c in base:
        for g in c.meta.get("genres") or []:
            counts[g] = counts.get(g, 0) + 1
        y = c.year or c.meta.get("year")
        if y:
            years.append(y)
    return {
        "genres": [{"name": n, "count": k} for n, k in sorted(counts.items(), key=lambda x: (-x[1], x[0]))],
        "min_year": min(years) if years else None,
        "max_year": max(years) if years else None,
    }


# --------------------------------------------------------------------------- pick

def _jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a | b else 0.0


def _rewatch_factor(c: Cand, now: datetime) -> float:
    if c.last_watched is None:
        return 1.0
    lw = c.last_watched if c.last_watched.tzinfo else c.last_watched.replace(tzinfo=timezone.utc)
    years = max((now - lw).days, 0) / 365.0
    return 0.1 + 0.9 * min(years, 3.0) / 3.0


def pick(cands: list[Cand], exclude: set[int], rng: random.Random | None = None,
         pool_size: int = 40, n_alt: int = 3, rewatch: bool = False) -> tuple[Cand, list[Cand]] | None:
    rng = rng or random
    pool = [c for c in sort_cands(cands, "match") if c.id not in exclude][:pool_size]
    if not pool:
        return None
    top = pool[0].match
    weights = [math.exp((c.match - top) / 5.0) for c in pool]
    if rewatch:
        now = datetime.now(timezone.utc)
        weights = [w * _rewatch_factor(c, now) * c.fav_weight for w, c in zip(weights, pool)]
    chosen = rng.choices(pool, weights=weights, k=1)[0]
    rest = [c for c in pool if c.id != chosen.id]
    picked: list[Cand] = []
    cg = set(chosen.meta.get("genres") or [])
    taken_genres = [cg]
    while rest and len(picked) < n_alt:
        def utility(c: Cand) -> float:
            g = set(c.meta.get("genres") or [])
            overlap = max(_jaccard(g, t) for t in taken_genres)
            return c.match / 100.0 - 0.45 * overlap + rng.random() * 0.08
        best = max(rest, key=utility)
        picked.append(best)
        rest.remove(best)
        taken_genres.append(set(best.meta.get("genres") or []))
    return chosen, picked
