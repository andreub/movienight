"""AI taste patterns in the UI (#125, phase 3): GET /api/ai-taste, dismissing a pattern, and what a dismissal does
to the scores. Fake provider and synthetic library from test_ai_taste."""
from datetime import datetime, timezone

from movienight import ai_taste as at
from movienight import chat, db, library

from test_ai_taste import DAY1, candidates, env, job, library_films  # noqa: F401  (env is a fixture)

SLOW = {"direction": "likes", "pattern": "slow, quiet dramas"}
FAST = {"direction": "dislikes", "pattern": "fast chases"}


def pid(p):
    return at.pattern_id(p)


def seed_adopted(conn, patterns, version="v1", weight=0.2, adopted=True, scored=True):
    """A state as the job leaves it after an adopted validation, without running the job."""
    at.save_state(conn, {"validated": {"adopted": adopted, "weight": weight, "at": DAY1.isoformat(), "ratings": {},
                                       "gain": 0.04, "fold_gains": [0.1, 0.0, 0.05, -0.02, 0.03]},
                         "version": version, "patterns": patterns, "patterns_at": DAY1.isoformat(),
                         "last_run_day": None, "tokens_day": None, "tokens": 0})
    if scored:
        key = library.feedback_key(1000, "d0")
        conn.execute("INSERT OR REPLACE INTO ai_taste_scores(film_key,version,score) VALUES(?,?,?)", (key, version, 0.5))
        conn.commit()


# --------------------------------------------------------------------------- service functions
def test_status_is_off_without_the_env(env):
    conn, _, mp = env
    mp.delenv("MOVIENIGHT_AI_TASTE")
    s = at.status(conn)
    assert s["enabled"] is False and s["reason"] == "off" and s["patterns"] == [] and s["in_use"] is False


def test_status_without_a_provider(env):
    conn, _, mp = env
    mp.setattr(chat, "chat_enabled", lambda: False)
    s = at.status(conn)
    assert s["enabled"] is False and s["reason"] == "provider"


def test_status_after_an_adopted_run(env):
    conn, _, _ = env
    assert job(conn)[0].startswith("scored")
    s = at.status(conn)
    assert s["enabled"] is True and s["reason"] is None
    assert [p["pattern"] for p in s["patterns"]] == ["slow"]
    assert s["patterns"][0]["id"] == pid(at.load_state(conn)["patterns"][0])
    assert s["patterns_at"] == DAY1.isoformat()
    assert s["validation"]["adopted"] is True and len(s["validation"]["fold_gains"]) == 5
    assert s["in_use"] is True


def test_dismissed_pattern_is_hidden_and_its_scores_stop(env):
    conn, _, _ = env
    job(conn)
    stored = at.load_state(conn)["patterns"][0]
    s = at.dismiss(conn, pid(stored))
    assert s["patterns"] == [] and s["in_use"] is False
    assert at.adopted_scores(conn) == ({}, 0.0)
    assert conn.execute("SELECT pattern_id FROM ai_taste_dismissed").fetchall()[0][0] == pid(stored)


def test_unknown_pattern_id_is_not_found(env):
    conn, _, _ = env
    seed_adopted(conn, [SLOW])
    try:
        at.dismiss(conn, "nope")
    except at.NotFound:
        pass
    else:
        raise AssertionError("expected NotFound")
    assert conn.execute("SELECT COUNT(*) FROM ai_taste_dismissed").fetchone()[0] == 0


def test_dismissing_twice_is_harmless(env):
    conn, _, _ = env
    seed_adopted(conn, [SLOW, FAST])
    at.dismiss(conn, pid(SLOW))
    s = at.dismiss(conn, pid(SLOW))
    assert [p["pattern"] for p in s["patterns"]] == ["fast chases"]
    assert conn.execute("SELECT COUNT(*) FROM ai_taste_dismissed").fetchone()[0] == 1


def test_dismissed_pattern_is_left_out_of_the_next_scoring(env):
    conn, clock, _ = env
    assert job(conn)[0].startswith("scored")          # day 1: validated, scored with the one pattern "slow"
    st = at.load_state(conn)
    st["patterns"] = [SLOW, FAST]                      # a second pattern, as if the job had found it
    at.save_state(conn, st)
    at.dismiss(conn, pid(SLOW))                        # the remaining set is {FAST}: new version, no scores yet
    assert at.adopted_scores(conn)[0] == {}            # the old scores (with SLOW) are not used

    clock["now"] = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
    status, log = job(conn)
    assert status == "scored 20"
    prompts = [p for tool, p in log if tool == "submit_scores"]
    assert prompts and all("fast chases" in p for p in prompts)
    assert all("slow, quiet dramas" not in p for p in prompts)
    scores, weight = at.adopted_scores(conn)
    assert len(scores) == 20 and weight > 0
    assert conn.execute("SELECT COUNT(DISTINCT version) FROM ai_taste_scores").fetchone()[0] == 1


def test_dismissal_that_leaves_a_scored_set_keeps_its_scores(env):
    """The remaining patterns are exactly the ones the scores were made with: nothing is scored again."""
    conn, clock, _ = env
    assert job(conn)[0].startswith("scored")
    st = at.load_state(conn)
    stored = st["patterns"][0]
    st["patterns"] = [stored, FAST]
    at.save_state(conn, st)
    at.dismiss(conn, pid(FAST))
    assert len(at.adopted_scores(conn)[0]) == 20
    clock["now"] = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
    assert job(conn)[0] == "no changes"


def test_dismissing_every_pattern_turns_the_component_off(env):
    conn, clock, _ = env
    assert job(conn)[0].startswith("scored")
    at.dismiss(conn, pid(at.load_state(conn)["patterns"][0]))
    clock["now"] = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
    status, log = job(conn)
    assert status == "all patterns dismissed" and log == []
    assert at.adopted_scores(conn) == ({}, 0.0)


def test_adopted_scores_are_not_used_when_the_job_is_off(env):
    conn, _, mp = env
    seed_adopted(conn, [SLOW])
    assert at.adopted_scores(conn)[1] > 0
    mp.delenv("MOVIENIGHT_AI_TASTE")
    assert at.adopted_scores(conn) == ({}, 0.0)
    cands = candidates()
    mp.setattr(library, "load_inputs", lambda conn, media=None: (cands, library_films()))
    st = library.load_state(conn)
    assert all("ai" not in c.comps for c in st.cands)


def test_pattern_id_depends_on_direction_and_text():
    assert pid(SLOW) == pid(dict(SLOW)) and pid(SLOW) != pid({"direction": "dislikes", "pattern": SLOW["pattern"]})
    assert len(pid(SLOW)) == 16


# --------------------------------------------------------------------------- HTTP
def test_endpoint_status_off(client, monkeypatch):
    monkeypatch.delenv("MOVIENIGHT_AI_TASTE", raising=False)
    r = client.get("/api/ai-taste")
    assert r.status_code == 200
    assert r.json()["enabled"] is False and r.json()["reason"] == "off"


def test_endpoint_status_and_dismiss(client, monkeypatch):
    monkeypatch.setenv("MOVIENIGHT_AI_TASTE", "1")
    monkeypatch.setattr(chat, "chat_enabled", lambda: True)
    conn = db.connect(client.cfg.db_path)
    seed_adopted(conn, [SLOW, FAST])
    conn.close()

    s = client.get("/api/ai-taste").json()
    assert s["enabled"] is True and s["in_use"] is True
    assert [p["pattern"] for p in s["patterns"]] == ["slow, quiet dramas", "fast chases"]
    assert s["validation"]["gain"] == 0.04

    r = client.post(f"/api/ai-taste/patterns/{pid(FAST)}/dismiss")
    assert r.status_code == 200
    assert [p["id"] for p in r.json()["patterns"]] == [pid(SLOW)]
    assert [p["id"] for p in client.get("/api/ai-taste").json()["patterns"]] == [pid(SLOW)]


def test_endpoint_dismiss_unknown_id(client, monkeypatch):
    monkeypatch.setenv("MOVIENIGHT_AI_TASTE", "1")
    monkeypatch.setattr(chat, "chat_enabled", lambda: True)
    conn = db.connect(client.cfg.db_path)
    seed_adopted(conn, [SLOW])
    conn.close()
    r = client.post("/api/ai-taste/patterns/0123456789abcdef/dismiss")
    assert r.status_code == 404 and r.json()["code"] == "ai_taste.unknown"


def test_endpoint_without_provider_or_off(client, monkeypatch):
    conn = db.connect(client.cfg.db_path)
    seed_adopted(conn, [SLOW])
    conn.close()
    monkeypatch.setenv("MOVIENIGHT_AI_TASTE", "1")
    monkeypatch.setattr(chat, "chat_enabled", lambda: False)
    s = client.get("/api/ai-taste").json()
    assert s["enabled"] is False and s["reason"] == "provider" and s["patterns"] == []
    r = client.post(f"/api/ai-taste/patterns/{pid(SLOW)}/dismiss")
    assert r.status_code == 409 and r.json()["code"] == "ai_taste.off"

    monkeypatch.delenv("MOVIENIGHT_AI_TASTE")
    monkeypatch.setattr(chat, "chat_enabled", lambda: True)
    assert client.get("/api/ai-taste").json()["reason"] == "off"
    assert client.post(f"/api/ai-taste/patterns/{pid(SLOW)}/dismiss").status_code == 409
