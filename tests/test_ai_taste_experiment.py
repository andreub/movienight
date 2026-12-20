"""scripts/ai_taste_experiment.py: no rating leaks into the prompts, bad replies, rate limits, cache, verdict."""
import asyncio
import importlib.util
import random
from pathlib import Path

import pytest

from movienight import recommender as rec
from movienight.chat_backends import ToolCall, Turn, Usage

PATH = Path(__file__).resolve().parents[1] / "scripts" / "ai_taste_experiment.py"
spec = importlib.util.spec_from_file_location("ai_taste_experiment", PATH)
exp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exp)


def library(n=70):
    rng = random.Random(1)
    return [rec.Hist(key=i, title=f"Film {i}", year=2000, tmdb_id=i, rating=rng.choice([2.0, 3.0, 3.5, 4.0, 5.0]),
                     meta={"genres": [rng.choice(["Drama", "Comedy", "Crime"])], "keywords": [f"k{i % 7}"],
                           "directors": [f"D{i % 9}"], "overview": "word " * 100}) for i in range(1, n + 1)]


class Fake:
    """A provider that likes every even-numbered film."""
    def __init__(self, log, plan=()):
        self.log, self.plan = log, plan

    def start(self, system, tools, history):
        self.tool, self.prompt = tools[0]["name"], history[0]["content"]

    async def turn(self):
        self.log.append((self.tool, self.prompt))
        step = self.plan.pop(0) if self.plan else None
        if isinstance(step, Exception):
            raise step
        if step is not None:
            args = step
        elif self.tool == "submit_patterns":
            args = {"patterns": [{"pattern": "slow", "direction": "likes"}]}
        else:
            ids = [int(x.split(".")[0]) for x in self.prompt.split("Films:\n")[1].splitlines()]
            args = {"scores": [{"id": i, "score": 5 if i % 2 else -5} for i in ids]}
        yield "text"
        yield Turn("tools", [ToolCall("1", self.tool, args)], Usage(input=10, output=2))

    async def close(self):
        pass


def test_held_out_films_are_absent_from_the_patterns_prompt_and_ratings_from_scoring(tmp_path):
    hist, log = library(), []
    rows = rec.loo_rows(hist)
    res, found = asyncio.run(exp.run(hist, rows, exp.Ai(tmp_path / "c.json", lambda: Fake(log))))
    assert len(found) == rec.CV_FOLDS and res["films"] == len(rows)
    prompts = [p for tool, p in log if tool == "submit_patterns"]
    assert len(prompts) == rec.CV_FOLDS
    for test, prompt in zip(exp.folds_of(len(rows)), prompts):
        assert not [i for i in test if f"{rows[i][0].title} (" in prompt]
    assert all("/5" not in p for tool, p in log if tool == "submit_scores")


def test_a_held_out_rating_does_not_change_the_training_rows():
    a, b = library(), library()
    rows = rec.loo_rows(a)
    test = exp.folds_of(len(rows))[0]
    held = rows[test[0]][0].key
    next(h for h in b if h.key == held).rating = 0.5
    strip = lambda rs: [(h.key, v) for h, v in rs]  # noqa: E731
    assert strip(exp.training_rows(a, rows, test)) == strip(exp.training_rows(b, rec.loo_rows(b), test))


def test_replies_are_cached(tmp_path):
    hist, log = library(), []
    rows = rec.loo_rows(hist)
    first = asyncio.run(exp.run(hist, rows, exp.Ai(tmp_path / "c.json", lambda: Fake(log))))
    n = len(log)
    again = exp.Ai(tmp_path / "c.json", lambda: Fake(log))
    assert asyncio.run(exp.run(hist, rows, again)) == first and len(log) == n
    assert sum(u["requests"] for u in again.data["usage"].values()) == n


def test_another_split_covers_every_film_and_reuses_the_control(tmp_path):
    hist, log = library(), []
    rows = rec.loo_rows(hist)
    a, b = exp.folds_of(len(rows)), exp.folds_of(len(rows), 1)
    assert a != b == exp.folds_of(len(rows), 1) and sorted(i for f in b for i in f) == list(range(len(rows)))
    ai = exp.Ai(tmp_path / "c.json", lambda: Fake(log))
    asyncio.run(exp.run(hist, rows, ai))
    n = len(log)
    asyncio.run(exp.run(hist, rows, ai, 1))
    new = log[n:]
    assert new and all(tool == "submit_patterns" or prompt.startswith("Patterns:") for tool, prompt in new)
    prompts = [p for tool, p in new if tool == "submit_patterns"]
    for test, prompt in zip(b, prompts):
        assert not [i for i in test if f"{rows[i][0].title} (" in prompt]


def test_replies_are_saved_next_to_the_database(tmp_path, monkeypatch):
    import sqlite3
    sqlite3.connect(tmp_path / "m.db").close()
    used = []
    monkeypatch.setattr(exp.library, "load_inputs", lambda conn, media: ([], library()))
    monkeypatch.setattr(exp.chat, "month_usage", lambda conn: {"exhausted": False})

    monkeypatch.setattr(exp, "Ai", lambda path: used.append(path))

    async def run(*a):
        raise exp.Stopped("enough")
    monkeypatch.setattr(exp, "run", run)
    assert exp.main(["--db", str(tmp_path / "m.db")]) == 2
    assert exp.main(["--db", str(tmp_path / "m.db"), "--cache", str(tmp_path / "x.json")]) == 2
    assert used == [tmp_path / "ai-taste-experiment.json", tmp_path / "x.json"]


def test_parse_scores_clamps_and_rejects():
    assert exp.parse_scores({"scores": [{"id": 1, "score": 99}, {"id": 2, "score": -5}, {"id": 9, "score": 1}]}, 2) == [1, -.5]
    for bad in (None, [], {"scores": [{"id": 1, "score": "high"}]}, {"scores": [{"id": True, "score": 1}]}):
        with pytest.raises(ValueError):
            exp.parse_scores(bad, 2)
    with pytest.raises(ValueError):
        exp.parse_patterns({"patterns": [{"pattern": "x", "direction": "maybe"}]})


class ProviderError(Exception):
    def __init__(self, status, headers=None):
        self.status_code = status
        self.response = type("R", (), {"headers": headers or {}})()


def ask(tmp_path, plan):
    log = []
    ai = exp.Ai(tmp_path / "c.json", lambda: Fake(log, plan))
    try:
        return asyncio.run(ai.ask("patterns", "s", exp.PATTERNS_TOOL, "p", exp.parse_patterns)), log
    except exp.Stopped as e:
        return str(e), log


def test_bad_reply_and_short_rate_limit_are_retried(tmp_path, monkeypatch):
    waits = []

    async def sleep(s):
        waits.append(s)
    monkeypatch.setattr(exp.asyncio, "sleep", sleep)
    got, log = ask(tmp_path, [{"patterns": []}, ProviderError(429, {"retry-after": "7"})])
    assert got == [{"pattern": "slow", "direction": "likes"}] and waits == [8] and len(log) == 3


@pytest.mark.parametrize("plan,calls", [
    ([ProviderError(429, {"retry-after": "99999"})], 1), ([ProviderError(429)], 1), ([ProviderError(401)], 1),
    ([{"patterns": []}] * 3, 3)])
def test_the_run_stops(tmp_path, plan, calls):
    got, log = ask(tmp_path, list(plan))
    assert isinstance(got, str) and len(log) == calls


def test_verdict_needs_real_signal():
    rng = random.Random(3)
    ratings = [rng.choice([2, 3, 3.5, 4, 5]) for _ in range(250)]
    noise = lambda: [rng.uniform(-1, 1) for _ in ratings]  # noqa: E731
    good = [(r - 3.5) / 2 + rng.uniform(-.3, .3) for r in ratings]
    base, folds = noise(), exp.folds_of(250)
    assert exp.evaluate(base, good, noise(), ratings, folds)["passed"]
    assert not exp.evaluate(base, [0.0] * 250, noise(), ratings, folds)["passed"]
    # the control explains it all: not the user's taste
    assert not exp.evaluate(base, noise(), good, ratings, folds)["passed"]
