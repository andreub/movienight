"""src/movienight/ai_taste.py: the daily job (off, budgets, cache, validation verdict) and the ranking hook."""
import asyncio
import random
import re
from datetime import datetime, timezone

import pytest

from movienight import ai_taste as at
from movienight import chat, db, library
from movienight import recommender as rec
from movienight.chat_backends import ToolCall, Turn, Usage

DAY1 = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def library_films(n=70):
    rng = random.Random(1)
    return [rec.Hist(key=i, title=f"Film {i}", year=2000, tmdb_id=i, rating=rng.choice([2.0, 3.0, 3.5, 4.0, 5.0]),
                     meta={"genres": [rng.choice(["Drama", "Comedy", "Crime"])], "keywords": [f"k{i % 7}"],
                           "directors": [f"D{i % 9}"], "overview": "word " * 100}) for i in range(1, n + 1)]


RATINGS = {h.key: h.rating for h in library_films()}


def candidates(n=20):
    return [rec.Cand(id=1000 + i, title=f"Cand {i}", year=2001, tmdb_id=1000 + i, dkey=f"d{i}",
                     meta={"genres": ["Drama"], "keywords": [f"k{i % 5}"], "directors": [f"D{i % 3}"],
                           "overview": "x"}) for i in range(n)]


class ProviderError(Exception):
    def __init__(self, status, headers=None):
        self.status_code = status
        self.response = type("R", (), {"headers": headers or {}})()


class Fake:
    """Predicts a film's rating from its title (Film N) when `scores` is None, else returns `scores` (a callable
    of the rng). Each step of `plan` is one reply: an exception is raised, "none" gives no tool call, a dict is
    the tool arguments; with the plan empty the reply is the normal one."""

    def __init__(self, log, plan=None, rng=None):
        self.log, self.plan, self.rng = log, plan if plan is not None else [], rng

    def start(self, system, tools, history):
        self.tool, self.prompt = tools[0]["name"], history[0]["content"]

    async def turn(self):
        self.log.append((self.tool, self.prompt))
        step = self.plan.pop(0) if self.plan else None
        if isinstance(step, Exception):
            raise step
        if step == "none":
            yield "text"
            yield Turn("end", [], Usage())
            return
        if step is not None:
            args = step
        elif self.tool == "submit_patterns":
            args = {"patterns": [{"pattern": "slow", "direction": "likes"}]}
        else:
            args = {"scores": [{"id": int(m[1]), "score": self.score(m)} for m in
                               (re.match(r"^(\d+)\. (Film|Cand) (\d+) \(", line)
                                for line in self.prompt.split("Films:\n")[1].splitlines()) if m]}
        yield "text"
        yield Turn("tools", [ToolCall("1", self.tool, args)], Usage(input=10, output=2))

    def score(self, m):
        if self.rng is not None:
            return self.rng.randint(-10, 10)
        if m[2] == "Film":
            return round((RATINGS[int(m[3])] - 3.5) * 4)
        return 0

    async def close(self):
        pass


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A migrated database, the library patched to synthetic films, the job switched on, a clock."""
    path = tmp_path / "m.db"
    db.migrate(path)
    clock = {"now": DAY1}
    monkeypatch.setattr(chat, "_now", lambda: clock["now"])
    monkeypatch.setattr(chat, "chat_enabled", lambda: True)
    monkeypatch.setenv("MOVIENIGHT_AI_TASTE", "1")
    monkeypatch.delenv("MOVIENIGHT_AI_TASTE_DAILY_TOKENS", raising=False)
    monkeypatch.setattr(library, "load_inputs", lambda conn, media=None: (candidates(), library_films()))
    conn = db.connect(path)
    yield conn, clock, monkeypatch
    conn.close()


def job(conn, log=None, plan=None, rng=None):
    log = [] if log is None else log
    status = asyncio.run(at.run_job(conn, None, make=lambda: Fake(log, plan, rng)))
    return status, log


def test_off_without_the_env_or_a_provider(env):
    conn, _, mp = env
    mp.delenv("MOVIENIGHT_AI_TASTE")
    assert job(conn) == ("off", [])
    mp.setenv("MOVIENIGHT_AI_TASTE", "1")
    mp.setattr(chat, "chat_enabled", lambda: False)
    assert job(conn) == ("off", [])
    assert db.get_meta(conn, "ai_taste") is None
    assert conn.execute("SELECT COUNT(*) FROM ai_taste_replies").fetchone()[0] == 0


def test_few_films(env, monkeypatch):
    conn, _, _ = env
    monkeypatch.setattr(library, "load_inputs", lambda conn, media=None: (candidates(), library_films(10)))
    assert job(conn) == ("few films", [])


def test_one_run_per_day(env):
    conn, _, _ = env
    status, log = job(conn)
    assert status.startswith("scored") and log
    assert job(conn) == ("ran today", [])


def test_adopted_then_no_changes_the_next_day(env):
    conn, clock, _ = env
    status, _ = job(conn)
    assert status == "scored 20"
    scores, weight = at.adopted_scores(conn)
    assert len(scores) == 20 and weight in at.GRID and weight > 0
    st = at.load_state(conn)
    assert st["validated"]["adopted"] and st["patterns"] and st["version"]
    clock["now"] = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
    status, again = job(conn)
    assert status == "no changes" and again == []


def test_random_scores_are_rejected(env):
    conn, _, _ = env
    status, _ = job(conn, rng=random.Random(7))
    assert status == "rejected"
    assert at.adopted_scores(conn) == ({}, 0.0)
    assert conn.execute("SELECT COUNT(*) FROM ai_taste_scores").fetchone()[0] == 0
    assert at.load_state(conn)["validated"]["adopted"] is False


def test_the_share_stops_the_job_and_the_next_day_resumes_from_the_cache(env, monkeypatch):
    conn, clock, _ = env
    monkeypatch.setenv("MOVIENIGHT_AI_TASTE_DAILY_TOKENS", "1")
    status, log = job(conn)
    assert status.startswith("stopped: daily share")
    assert len(log) == 1                                   # the first call runs; the budget is then spent
    clock["now"] = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
    status, log2 = job(conn)
    assert status.startswith("stopped: daily share")
    assert len(log2) == 1 and log2[0][0] == "submit_scores"   # the cached patterns call costs nothing


def test_zero_share_means_no_job_cap(env, monkeypatch):
    conn, _, _ = env
    monkeypatch.setenv("MOVIENIGHT_AI_TASTE_DAILY_TOKENS", "0")
    assert at.daily_share() == 0
    assert job(conn)[0].startswith("scored")


@pytest.mark.parametrize("value,expected", [("", 50_000), ("abc", 50_000), ("-5", 50_000), ("7", 7)])
def test_daily_share_settings(env, monkeypatch, value, expected):
    _, _, _ = env
    monkeypatch.setenv("MOVIENIGHT_AI_TASTE_DAILY_TOKENS", value)
    assert at.daily_share() == expected


def test_rate_limit_with_a_long_wait_stops_the_job(env):
    conn, _, _ = env
    status, log = job(conn, plan=[ProviderError(429, {"retry-after": "99999"})])
    assert status.startswith("stopped: rate limit") and len(log) == 1


def test_rate_limit_with_a_short_wait_is_waited_out(env, monkeypatch):
    conn, _, _ = env
    waits = []

    async def sleep(s):
        waits.append(s)
    monkeypatch.setattr(at.asyncio, "sleep", sleep)
    status, _ = job(conn, plan=[ProviderError(429, {"retry-after": "5"})])
    assert status.startswith("scored") and waits == [6]


def test_generic_provider_error_does_not_crash(env):
    conn, _, _ = env
    status, log = job(conn, plan=[RuntimeError("boom")] * 3)
    assert status.startswith("stopped: no valid reply") and len(log) == 3


def test_bad_replies_are_retried_then_stopped(env):
    conn, _, _ = env
    status, log = job(conn, plan=["none", {"patterns": []}, "none"])
    assert status.startswith("stopped: no valid reply") and len(log) == 3
    assert all(tool == "submit_patterns" for tool, _ in log)


def test_usage_is_recorded_per_request_and_per_day(env):
    conn, _, _ = env
    job(conn)
    month = conn.execute("SELECT requests, input, output FROM ai_usage").fetchone()
    day = conn.execute("SELECT tokens FROM ai_usage_daily WHERE day=?", ("2026-12-01",)).fetchone()
    assert month["requests"] > 0 and month["input"] == 10 * month["requests"]
    assert day[0] == 12 * month["requests"]
    assert at.load_state(conn)["tokens"] == 12 * month["requests"] and at.load_state(conn)["tokens_day"] == "2026-12-01"


def test_the_monthly_budget_stops_the_job(env, monkeypatch):
    conn, _, _ = env
    monkeypatch.setattr(chat, "month_usage", lambda conn: {"exhausted": True})
    status, log = job(conn)
    assert status == "stopped: monthly AI budget used up" and log == []


def test_bad_state_gives_no_scores(env):
    conn, _, _ = env
    db.set_meta(conn, "ai_taste", "not json")
    assert at.adopted_scores(conn) == ({}, 0.0)
    db.set_meta(conn, "ai_taste", '{"validated": {"adopted": true, "weight": 0.5}, "version": null}')
    assert at.adopted_scores(conn) == ({}, 0.0)


def test_ai_score_changes_the_raw_score_only_when_given():
    history = library_films()
    cands = candidates()
    rec.score_candidates(history, cands)
    assert all("ai" not in c.comps for c in cands)
    base = {c.id: c.raw for c in cands}
    scores = {c.id: 1.0 for c in cands[:5]}
    rec.score_candidates(history, cands, ai_scores=scores, ai_weight=0.5)
    for c in cands:
        assert c.raw == pytest.approx(base[c.id] + (0.5 if c.id in scores else 0.0))
    assert cands[0].comps["ai"] == (0.5, None) and cands[-1].comps["ai"] == (0.0, None)
    rec.score_candidates(history, cands, ai_scores=scores, ai_weight=0.0)
    assert all("ai" not in c.comps for c in cands)


def test_load_state_applies_adopted_scores(env, monkeypatch):
    conn, _, _ = env
    cands = candidates()
    monkeypatch.setattr(library, "load_inputs", lambda conn, media=None: (candidates(), library_films()))
    plain_cands = candidates()
    rec.score_candidates(library_films(), plain_cands)
    plain = {c.id: c.match for c in plain_cands}

    # no meta: no candidate has an "ai" component and the ranking equals a plain run
    st = library.load_state(conn)
    assert all("ai" not in c.comps for c in st.cands)
    assert {c.id: c.match for c in st.cands} == pytest.approx(plain)

    key = library.feedback_key(cands[0].tmdb_id, cands[0].dkey)
    at.save_state(conn, {"validated": {"adopted": True, "weight": 0.1, "at": DAY1.isoformat(), "ratings": {},
                                       "gain": 0.05, "fold_gains": [0.05] * 5},
                         "version": "v1", "patterns": [{"pattern": "slow", "direction": "likes"}],
                         "last_run_day": None, "tokens_day": None, "tokens": 0})
    conn.execute("INSERT INTO ai_taste_scores(film_key,version,score) VALUES(?,?,?)", (key, "v1", 0.5))
    conn.commit()

    st = library.load_state(conn)
    by_id = {c.id: c for c in st.cands}
    assert by_id[cands[0].id].comps["ai"][0] == pytest.approx(0.1 * 0.5)
    assert all(c.comps["ai"][0] == 0.0 for c in st.cands if c.id != cands[0].id)


def test_adopted_scores_are_not_used_when_the_job_is_off(env):
    conn, _, mp = env
    assert job(conn)[0] == "scored 20"
    assert at.adopted_scores(conn)[1] > 0
    assert all("ai" in c.comps for c in library.load_state(conn).cands)   # on: the component is there

    # switched off: the stored scores no longer change the ranking
    mp.delenv("MOVIENIGHT_AI_TASTE")
    assert at.adopted_scores(conn) == ({}, 0.0)
    assert all("ai" not in c.comps for c in library.load_state(conn).cands)

    # on again but without a provider: same
    mp.setenv("MOVIENIGHT_AI_TASTE", "1")
    mp.setattr(chat, "chat_enabled", lambda: False)
    assert at.adopted_scores(conn) == ({}, 0.0)


def test_ai_taste_job_error_never_reaches_the_sync(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from movienight.sync import SyncManager

    path = tmp_path / "m.db"
    db.migrate(path)

    async def boom(conn, media=None, make=None, now=None):
        raise RuntimeError("provider down")

    monkeypatch.setattr(at, "run_job", boom)
    mgr = SimpleNamespace(cfg=SimpleNamespace(db_path=path), media=None)
    asyncio.run(SyncManager._ai_taste(mgr))
