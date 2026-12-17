"""The 17 Dec recovery plan: short episodes, one upload per story, one dub language a day, compilations."""
from datetime import date, datetime, timedelta, timezone

from app import compilations, dubs
from app.db import get_db
from app.kids import categories, optimizer, planner

WEEK = ["id", "es", "id", "pt", "id", "hi", "id"]
S = {"timezone": "UTC", "dub_times": ["07:00", "12:00", "17:00"], "dub_days": WEEK, "dub_focus": "id",
     "editions": ["es", "hi", "pt", "id"], "dub_shorts": False}


def test_short_episodes_have_five_parts_and_long_ones_keep_the_blueprint():
    for c in categories.CATEGORIES:
        bp = categories.blueprint(c, 4)
        assert len(bp) == 5 and bp[0] == "hello" and bp[-1] == "goodbye" and "song" in bp, c["id"]
        assert categories.blueprint(c, 8) == c["blueprint"]
    assert categories.blueprint(categories.get("stories"), 4) == ["hello", "story", "song", "story", "goodbye"]
    assert optimizer.ARMS["minutes"] == [3, 4, 5]


def test_the_same_story_is_recognised_under_another_title():
    k = planner.story_key
    assert k("Hoppy and the Mountain Road | Storybook Classics for Kids #shorts") == k("The Mountain Road 📚 Story Time")
    assert k("The Lion and the Mouse (Aesop)") == k("Lion and Mouse") != k("The Wolf And The Crane")
    assert not k("Story Time for Kids")                                    # nothing but packaging: never a match


def test_a_story_told_this_month_is_not_told_again():
    db = get_db()
    now = datetime.now(timezone.utc)
    new = db.insert("episodes", {"kind": "episode", "status": "published", "topic": "The Zebra And The Teapot", "language": "en",
                                 "published_at": (now - timedelta(days=5)).isoformat()})
    old = db.insert("episodes", {"kind": "episode", "status": "published", "topic": "The Yak And The Ladder", "language": "en",
                                 "published_at": (now - timedelta(days=45)).isoformat()})
    try:
        assert planner.told_recently("Zebra and Teapot 🫖 Bedtime Story") == new["id"]
        assert planner.told_recently("Zebra and Teapot", skip=new["id"]) is None
        assert planner.told_recently("The Yak and the Ladder") is None
    finally:
        db.delete("episodes", new["id"])
        db.delete("episodes", old["id"])


def test_each_episode_gets_the_focus_language_and_one_other_in_turn():
    seen = set()
    for i in range(40):
        w = dubs.wanted({"id": f"ep{i}", "editions": {}}, S)
        assert len(w) == 2 and w[0] == "id"
        seen.add(w[1])
    assert seen == {"es", "hi", "pt"}
    assert dubs.wanted({"id": "x", "editions": {"hi": {"status": "published"}}}, S) == ["id"]      # had its other turn


def test_a_dub_waits_for_its_languages_day(monkeypatch):
    monkeypatch.setattr(dubs, "app_settings", lambda: S)
    after = datetime.now(timezone.utc) + timedelta(days=1)
    for lg in ("id", "es", "pt", "hi"):
        day = datetime.fromisoformat(dubs.next_slot([], after, lang=lg))
        assert WEEK[day.weekday()] == lg and day - after < timedelta(days=8)


def _row(i, at, lg, short_at=None):
    ed = {"status": "published", "publish_at": at, "youtube": {"id": f"{i}{lg}"}}
    if short_at:
        ed["short"] = {"status": "published", "publish_at": short_at, "youtube": {"id": f"{i}{lg}s"}}
    return {"id": i, "status": "published", "published_at": "2026-12-01T13:00:00+00:00", "editions": {lg: ed}}


def test_waiting_uploads_move_to_one_language_a_day_and_the_plan_then_rests(monkeypatch):
    monkeypatch.setattr(dubs, "app_settings", lambda: S)
    now = datetime.now(timezone.utc)
    at = lambda d, h: (now + timedelta(days=d)).replace(hour=h, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")   # noqa: E731
    rows = [_row(f"e{n}{lg}", at(2 + n, h), lg, at(4 + n, h)) for n in range(6) for h, lg in ((7, "es"), (9, "hi"), (12, "id"), (15, "pt"))]
    rows.append(_row("gone", (now - timedelta(days=1)).isoformat(), "es"))
    moves = dubs.plan_schedule(rows, S, now)
    assert all(m["to"] is None for m in moves if m["kind"] == "short") and sum(m["kind"] == "short" for m in moves) == 24
    assert not any(m["episode"] == "gone" for m in moves)                  # what is public stays as it is
    for m in moves:
        ed = next(r for r in rows if r["id"] == m["episode"])["editions"][m["lang"]]
        if m["kind"] == "dub":
            ed["publish_at"] = m["to"]
        else:
            ed["short"].update(status="parked", publish_at=None)
    days, times = {}, []
    for r in rows[:-1]:
        for lg, ed in r["editions"].items():
            t = datetime.fromisoformat(ed["publish_at"])
            days.setdefault(t.date(), set()).add(lg)
            times.append(t)
    assert all(len(v) == 1 for v in days.values()) and len(set(times)) == 24
    assert dubs.plan_schedule(rows, S, now) == []                          # done: nothing left to change


def _pub(i, cat, title, views, pct):
    seg = lambda k: {"kind": k, "title": k, "set": "forest", "scenes": [{"text": "one two three four five", "kind": "line"}] * 40}   # noqa: E731
    return {"id": i, "kind": "episode", "status": "published", "category": cat, "topic": title, "language": "en",
            "published_at": "2026-12-01T13:00:00+00:00", "meta": {"title": title}, "stats": {"views": views, "avg_pct": pct},
            "script": {"segments": [seg(k) for k in ("hello", "story", "game", "song", "story", "recap", "goodbye")]}}


def test_a_compilation_takes_the_best_kept_stories_and_rotates():
    eps = [_pub("a", "stories", "The Apple Cart", 2000, 8), _pub("b", "books", "The Brave Bee", 500, 14),
           _pub("tiny", "books", "Cold Cave", 10, 35), _pub("d", "stories", "Dusty Drum", 900, 4),
           _pub("e", "stories", "Eager Eel", 900, 6), _pub("n", "numbers", "Nine Nuts", 900, 50)]
    first = [e["id"] for e in compilations.pick(eps, [], "stories", 1)]
    assert first[0] == "b" and "n" not in first
    done = [{"kind": "compilation", "published_at": "2026-12-10", "parts": ["b"], "meta": {"theme": "stories"}}]
    assert compilations.pick(eps, done, "stories", 60)[0]["id"] != "b"     # it was in the last one
    assert compilations.next_theme(done) in ("bedtime", "learning")


def test_compilation_parts_are_story_and_song_with_one_goodbye():
    e = _pub("a", "stories", "The Apple Cart", 1, 1)
    assert [g["kind"] for g in compilations.part_script(e, False)["segments"]] == ["story", "song", "story"]
    assert [g["kind"] for g in compilations.part_script(e, True)["segments"]][-1] == "goodbye"
    assert len(e["script"]["segments"]) == 7                               # the stored script is untouched
    m = compilations.packaging("bedtime", [e, e, e], [300, 300, 300], "Croakaboo")
    assert m["title"].startswith("15 Minutes of Bedtime Stories") and "The Apple Cart" in m["title"] and len(m["title"]) <= 100
    assert "0:00 The Apple Cart" in m["description"] and "5:00" in m["description"]


def test_compilation_days():
    s = {"compilation_weekly": True, "compilation_weekdays": [1, 3, 5]}
    assert [compilations.due(s, date(2026, 12, 14) + timedelta(days=d)) for d in range(7)] == [False, True, False, True, False, True, False]
    assert not compilations.due({**s, "kill_switch": True}, date(2026, 12, 15))


def test_waiting_dubs_keep_their_picture_or_get_it_drawn_again(monkeypatch):
    """17 Dec: the Shepherd Boy's four dubs waited for the AI, the cleanup deleted the picture, and nothing dubbed them again."""
    monkeypatch.setattr(dubs, "token", lambda: "tok")
    monkeypatch.setattr(dubs, "app_settings", lambda: S)
    now = datetime.now(timezone.utc)
    e = {"id": "w", "status": "published", "editions": {"hi": {"status": "planned", "tries": 0}}, "script": {"x": 1}, "timeline": [1],
         "rendered_at": (now - timedelta(days=12)).isoformat(), "published_at": (now + timedelta(days=1)).isoformat()}
    assert dubs.keep_picture(e)                                            # drawn 12 days ago, but not live yet
    assert not dubs.keep_picture({**e, "published_at": (now - timedelta(days=5)).isoformat()})
    assert dubs.stranded([e]) == []
    gone = {**e, "archived": True}
    done = {**gone, "id": "d", "editions": {"hi": {"status": "published"}, "es": {"status": "failed", "tries": 3}}}
    assert [x["id"] for x in dubs.stranded([done, gone])] == ["w"]
    row = next(r for r in dubs.items([{**gone, "kind": "episode"}], S) if r["lang"] == "hi")
    assert "drawn again" in row["error"]


def test_a_busy_translator_is_waited_for_once(monkeypatch):
    from app.llm import router
    import app.pipeline as pl
    slept, tries = [], []
    monkeypatch.setattr(dubs, "app_settings", lambda: S)
    monkeypatch.setattr(pl, "log", lambda *a, **k: None)
    for name, fn in {"clear_stuck": lambda log: [], "tidy_schedule": lambda log: 0, "paused": lambda: False, "stranded": lambda: [],
                     "due": lambda: [("e", "id")], "upload_shorts": lambda *a: [], "short_days": lambda: []}.items():
        monkeypatch.setattr(dubs, name, fn)
    monkeypatch.setattr(dubs.time, "sleep", slept.append)
    monkeypatch.setattr(router, "busy_until", lambda: dubs.time.time() + 300)
    monkeypatch.setattr(dubs, "make", lambda *a, **k: tries.append(1) or (
        {"status": "planned", "error": "Waiting: the AI translator (busy)"} if len(tries) == 1 else {"status": "published"}))
    assert dubs.run(3600) == ["e:id:published"] and len(slept) == 1 and len(tries) == 2
    tries.clear()
    assert dubs.run(600) == ["e:id:planned"] and len(slept) == 1           # too little time left to wait
