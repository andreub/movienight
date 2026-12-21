#!/usr/bin/env python3
"""Phase 1 of the AI taste analysis (#125): does it predict ratings better, and what does it cost?

Read-only on the database. It sends film titles, descriptions and ratings to the AI provider configured
for the chat. Nothing in the app uses the result. Run it where the app's database and settings are:

    docker exec -i movienight python - --dry-run < scripts/ai_taste_experiment.py    # no AI calls
    docker exec -i movienight python - < scripts/ai_taste_experiment.py

Method, per cross-validation fold (the same split as `recommender.tune`):

1. the AI sees only the training films, with how far off the model was on each (leave-one-out over the
   training films alone), and writes down taste patterns;
2. it scores the held-out films against those patterns, without being told their ratings;
3. a control scores the same films for general appeal, with no patterns: if that helps as much, the AI is
   adding a film's reputation, not this user's taste.

Each extra component's weight is chosen on the other folds. Replies are cached next to the database (the
data volume, so they survive a new container): a run stopped by a rate limit continues where it was. Delete
ai-taste-experiment.json when done.

One split can be luck: repeat with --split 1 and --split 2. The idea holds if the mean gain of the three
splits is at least `MIN_CV_GAIN` and at least two of them pass (rule set before running the repeats).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import random
import sqlite3
import sys
from pathlib import Path

from movienight import chat, library
from movienight import recommender as rec
from movienight.ai_taste import (BATCH, CONTROL_SYSTEM, MAX_TOKENS, MAX_WAIT_S, PATTERNS_SYSTEM, PATTERNS_TOOL,
                                 SCORES_SYSTEM, SCORES_TOOL, TRIES, Stopped, _mix, folds_of, fold_scores,
                                 parse_patterns, parse_scores, patterns_prompt, retry_after, scores_prompt,
                                 training_rows)

FIXED_WEIGHT = 0.3


# --------------------------------------------------------------------------- provider
class Ai:
    """Cached calls through the chat's own backends, so any provider the chat supports works."""

    def __init__(self, cache: Path, make=None):
        self.path, self.make = cache, make or (lambda: chat.make_backend(chat.model_name()))
        self.data = json.loads(cache.read_text()) if cache.exists() else {"replies": {}, "usage": {}}

    def add_usage(self, kind: str, u) -> None:
        row = self.data["usage"].setdefault(kind, {"requests": 0, "input": 0, "output": 0, "cache_write": 0, "cache_read": 0})
        row["requests"] += 1
        for k in ("input", "output", "cache_write", "cache_read"):
            row[k] += getattr(u, k, 0) or 0
        self.save()

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data))
        tmp.replace(self.path)

    async def ask(self, kind: str, system: str, tool: dict, prompt: str, parse):
        key = hashlib.sha256(json.dumps([chat.model_name(), system, tool, prompt]).encode()).hexdigest()
        if key in self.data["replies"]:
            return parse(self.data["replies"][key])
        failed = None
        tries = 0
        while tries < TRIES:
            backend = self.make()
            backend.max_tokens = MAX_TOKENS
            try:
                backend.start(system, [tool], [{"role": "user", "content": prompt}])
                turn = None
                async for item in backend.turn():
                    if not isinstance(item, str):
                        turn = item
                self.add_usage(kind, turn.usage)
                args = next((c.args for c in turn.tool_calls if c.name == tool["name"]), None)
                if args is None:
                    raise ValueError(f"no {tool['name']} call (stop: {turn.stop})")
                value = parse(args)
                self.data["replies"][key] = args
                self.save()
                return value
            except ValueError as e:
                failed, tries = e, tries + 1
            except Exception as e:  # noqa: BLE001  # provider SDK errors, of either SDK
                status = getattr(e, "status_code", None)
                if status == 429:
                    wait = retry_after(e)
                    if wait is None or wait > MAX_WAIT_S:
                        raise Stopped(f"rate limit, retry after {wait or 'unknown'} s") from None
                    print(f"  rate limit: waiting {wait:.0f} s", flush=True)
                    await asyncio.sleep(wait)
                    continue
                # 400: some providers reject a malformed tool call this way; worth another try
                if status is not None and status not in (400, 500, 502, 503):
                    raise Stopped(f"provider error {status}") from None
                failed, tries = type(e).__name__, tries + 1
            finally:
                await backend.close()
        raise Stopped(f"{kind}: no valid reply after {TRIES} tries ({failed})")




# --------------------------------------------------------------------------- evaluation


def bootstrap(base, extra, weights, ratings, folds, rounds=2000) -> tuple[float, float]:
    """95% interval of the mean per-fold gain, resampling films within each fold (weights kept)."""
    rng, gains = random.Random(0), []
    for _ in range(rounds):
        g = []
        for idx, w in zip(folds, weights):
            s = [rng.choice(idx) for _ in idx]
            y = [ratings[i] for i in s]
            a, b = rec.spearman(_mix(base, extra, w, s), y), rec.spearman([base[i] for i in s], y)
            if a is not None and b is not None:
                g.append(a - b)
        if g:
            gains.append(sum(g) / len(g))
    gains.sort()
    return gains[int(0.025 * len(gains))], gains[int(0.975 * len(gains)) - 1]


def evaluate(base, ai, control, ratings, folds) -> dict:
    def mean(xs):
        return sum(xs) / len(xs)

    def rho(xs, idx):
        return rec.spearman([xs[i] for i in idx], [ratings[i] for i in idx]) or 0.0

    ref = [rho(base, idx) for idx in folds]
    with_ai, w_ai = fold_scores(base, [ai], ratings, folds)
    with_control, w_control = fold_scores(base, [control], ratings, folds)
    with_both, w_both = fold_scores(base, [control, ai], ratings, folds)
    fixed = [b + FIXED_WEIGHT * a for b, a in zip(base, ai)]
    gains = [a - b for a, b in zip(with_ai, ref)]
    res = {
        "films": len(ratings), "model": mean(ref), "model_ai": mean(with_ai), "model_control": mean(with_control),
        "model_control_ai": mean(with_both), "ai_alone": mean([rho(ai, i) for i in folds]),
        "control_alone": mean([rho(control, i) for i in folds]),
        "model_ai_fixed_weight": mean([rho(fixed, i) for i in folds]),
        "gain": mean(gains), "gain_ci95": bootstrap(base, [ai], w_ai, ratings, folds), "fold_gains": gains,
        "weights": {"ai": w_ai, "control": w_control, "control_ai": w_both},
    }
    res["checks"] = {
        f"gain >= {rec.MIN_CV_GAIN}": res["gain"] >= rec.MIN_CV_GAIN,
        f"improves >= {rec.MIN_FOLDS_IMPROVED} folds": sum(g > 0 for g in gains) >= rec.MIN_FOLDS_IMPROVED,
        "beats the control": res["model_ai"] > res["model_control"],
    }
    res["passed"] = all(res["checks"].values())
    return res


# --------------------------------------------------------------------------- run
async def score(ai: Ai, kind: str, system: str, films: list[rec.Hist], patterns) -> list[float]:
    out = []
    for i in range(0, len(films), BATCH):
        part = films[i:i + BATCH]
        out += await ai.ask(kind, system, SCORES_TOOL, scores_prompt(part, patterns),
                            lambda a, n=len(part): parse_scores(a, n))
    return out


async def run(history, rows, ai: Ai, split: int = 0) -> tuple[dict, list]:
    folds, tag = folds_of(len(rows), split), f"/split{split}" if split else ""
    ai_s, control_s, found = [0.0] * len(rows), [0.0] * len(rows), []
    for f, test in enumerate(folds, 1):
        films = [rows[i][0] for i in test]
        patterns = await ai.ask("patterns" + tag, PATTERNS_SYSTEM, PATTERNS_TOOL,
                                patterns_prompt(training_rows(history, rows, test)), parse_patterns)
        found.append(patterns)
        for i, s in zip(test, await score(ai, "scores" + tag, SCORES_SYSTEM, films, patterns)):
            ai_s[i] = s
        print(f"fold {f}/{len(folds)} done", flush=True)
    # the control knows nothing about the user, so its scores do not depend on the split: always ask in the
    # batches of split 0 and the cache serves the other splits
    for test in folds_of(len(rows)):
        for i, s in zip(test, await score(ai, "control", CONTROL_SYSTEM, [rows[i][0] for i in test], None)):
            control_s[i] = s
    base = rec._raw([v for _, v in rows], rec.DEFAULT_WEIGHTS)
    return evaluate(base, ai_s, control_s, [h.rating for h, _ in rows], folds), found


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--db", default="/data/movienight.db")
    p.add_argument("--cache", type=Path, help="saved AI replies (default: ai-taste-experiment.json next to the database)")
    p.add_argument("--split", type=int, default=0, help="which way to split the films in folds (0 = as the app's tuning)")
    p.add_argument("--dry-run", action="store_true", help="print sizes and the number of calls; no AI calls")
    a = p.parse_args(argv)
    cache = a.cache or Path(a.db).with_name("ai-taste-experiment.json")
    conn = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    cands, history = library.load_inputs(conn, None)
    rows = rec.loo_rows(history, cands)
    usage = chat.month_usage(conn)
    conn.close()
    if len(rows) < rec.MIN_BACKTEST_FILMS:
        print(f"Only {len(rows)} rated films: at least {rec.MIN_BACKTEST_FILMS} are needed.")
        return 1
    folds = folds_of(len(rows), a.split)
    if a.dry_run:
        sizes = [len(patterns_prompt(training_rows(history, rows, t))) for t in folds]
        batches = [[rows[i][0] for i in t[j:j + BATCH]] for t in folds for j in range(0, len(t), BATCH)]
        chars = [len(scores_prompt(b, None)) for b in batches]
        print(f"{len(rows)} rated films, model {chat.model_name()}. Calls: {len(folds)} patterns "
              f"(up to ~{max(sizes) // 4} input tokens each), {2 * len(batches)} scoring (up to ~{max(chars) // 4} each).")
        return 0
    if usage["exhausted"]:
        print("The monthly AI budget is used up.")
        return 1
    ai = Ai(cache)
    try:
        res, found = asyncio.run(run(history, rows, ai, a.split))
    except Stopped as e:
        print(f"Stopped: {e}. Run it again to continue.")
        return 2
    cost = sum(chat.row_cost(chat.model_name(), u["input"], u["output"], u["cache_write"], u["cache_read"])
               for u in ai.data["usage"].values())
    print(json.dumps({"split": a.split, "result": res, "usage": ai.data["usage"], "cost_usd": round(cost, 4), "patterns": found},
                     indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
