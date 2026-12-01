"""Storage cleanup keeps what's needed and frees the rest."""
import os
import time
from datetime import datetime, timedelta, timezone

from app import config, janitor, pipeline
from app.db import get_db


def _file(key, mb=1, age_h=24):
    p = config.MEDIA_DIR / key
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"0" * int(mb * 1_000_000))
    t = time.time() - age_h * 3600
    os.utime(p, (t, t))
    return f"/media/{key}"


def _iso(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def test_cleanup_rules(monkeypatch):
    db = get_db()
    for e in db.query("episodes", limit=1000):
        db.delete("episodes", e["id"])
    import shutil
    shutil.rmtree(config.MEDIA_DIR, ignore_errors=True)
    # waiting episode with an old render left behind by a re-render
    w = db.insert("episodes", {"kind": "episode", "status": "approved", "topic": "W"})
    keep_v = _file(f"{w['id']}/episode-2.mp4")
    _file(f"{w['id']}/episode-2.mp4.part000", 5)
    db.update("episodes", w["id"], {"video_url": keep_v, "thumb_url": _file(f"{w['id']}/thumb-2.jpg")})
    _file(f"{w['id']}/episode-1.mp4"); _file(f"{w['id']}/episode-1.mp4.part000", 5)     # superseded
    _file(f"{w['id']}/episode-3.mp4.part000", 5, age_h=1)                               # render in flight: keep
    # published 5 days ago: parts go, preview stays
    p = db.insert("episodes", {"kind": "episode", "status": "published", "topic": "P", "published_at": _iso(5)})
    pv = _file(f"{p['id']}/episode-1.mp4")
    _file(f"{p['id']}/episode-1.mp4.part000", 5)
    db.update("episodes", p["id"], {"video_url": pv})
    # published yesterday: untouched
    y = db.insert("episodes", {"kind": "episode", "status": "published", "topic": "Y", "published_at": _iso(1)})
    db.update("episodes", y["id"], {"video_url": _file(f"{y['id']}/episode-1.mp4")})
    _file(f"{y['id']}/episode-1.mp4.part000", 5)
    # rejected long ago: everything goes
    r = db.insert("episodes", {"kind": "episode", "status": "rejected", "topic": "R"})
    db.update("episodes", r["id"], {"video_url": _file(f"{r['id']}/episode-1.mp4"), "thumb_url": _file(f"{r['id']}/t.jpg")})
    monkeypatch.setattr(janitor, "_parse", lambda iso, _real=janitor._parse: (
        datetime.now(timezone.utc) - timedelta(days=30)) if iso == db.get("episodes", r["id"]).get("updated_at") else _real(iso))
    _file("characters/hoppy.png")                                                         # not ours to manage

    plan = janitor.cleanup(dry=True)
    assert plan["dry_run"] and (config.MEDIA_DIR / f"{w['id']}/episode-1.mp4").exists()
    res = janitor.cleanup()
    left = {str(f.relative_to(config.MEDIA_DIR)) for f in config.MEDIA_DIR.rglob("*") if f.is_file()}
    assert f"{w['id']}/episode-2.mp4" in left and f"{w['id']}/episode-2.mp4.part000" in left
    assert f"{w['id']}/episode-1.mp4" not in left and f"{w['id']}/episode-1.mp4.part000" not in left
    assert f"{w['id']}/episode-3.mp4.part000" in left
    assert f"{p['id']}/episode-1.mp4" in left and f"{p['id']}/episode-1.mp4.part000" not in left
    assert db.get("episodes", p["id"]).get("archived") is True
    assert f"{y['id']}/episode-1.mp4.part000" in left
    assert not any(x.startswith(r["id"]) for x in left) and db.get("episodes", r["id"]).get("video_url") is None
    assert "characters/hoppy.png" in left
    assert res["removed"] == 5 and res["freed_mb"] > 12


def test_uploaded_videos_keep_their_slot():
    db = get_db()
    slot = pipeline.free_slots(1)[0]
    db.insert("episodes", {"kind": "episode", "status": "published", "topic": "S", "published_at": slot})
    assert slot not in pipeline.free_slots(3)


def test_planner_only_plans_what_storage_can_hold(monkeypatch):
    from app.settings import save_app_settings
    db = get_db()
    for e in db.query("episodes", limit=1000):
        db.delete("episodes", e["id"])
    save_app_settings({"auto_generate": True, "episodes_per_day": 3, "book_series": False})
    monkeypatch.setattr(pipeline, "has_ai", lambda: True)
    monkeypatch.setattr(janitor, "cleanup", lambda dry=False: {})
    monkeypatch.setattr(janitor, "usage", lambda files=None: {"used_mb": 700, "limit_mb": 1000, "pct": 70.0})
    made = []
    monkeypatch.setattr(pipeline, "create", lambda **k: made.append(1))
    pipeline._keep_full()
    assert len(made) == 1                      # (900 - 700) // 130 = 1 fits, not 3


def test_maintain_deep_cleans_every_3_days_and_cleans_at_85_percent(monkeypatch):
    db = get_db()
    calls = []
    monkeypatch.setattr(janitor, "cleanup", lambda dry=False, deep=False: calls.append(deep) or {"freed_mb": 1.0})
    level = {"pct": 40.0}
    monkeypatch.setattr(janitor, "usage", lambda files=None: {"used_mb": level["pct"] * 10, "limit_mb": 1000, **level})
    db.set_setting("storage_deep_clean", None)
    now = datetime.now(timezone.utc)
    assert janitor.maintain(now)["ran"].startswith("deep") and calls == [True]
    assert janitor.maintain(now + timedelta(days=1))["ran"] is None                       # low and deep-cleaned lately
    level["pct"] = 86.0
    assert janitor.maintain(now + timedelta(days=1))["ran"].startswith("clean") and calls[-1] is False
    level["pct"] = 40.0
    assert janitor.maintain(now + timedelta(days=3, minutes=1))["ran"].startswith("deep")  # 3 days later


def test_a_scheduled_compilation_takes_its_slot(monkeypatch):
    db = get_db()
    slot = pipeline.free_slots(1)[0]
    db.insert("episodes", {"kind": "compilation", "status": "published", "topic": "C", "published_at": slot})
    assert slot not in pipeline.free_slots(3)


def test_categories_are_weighted_by_watch_time_not_percent_alone(monkeypatch):
    from app.kids import planner
    db = get_db()
    for e in db.query("episodes", limit=1000):
        db.delete("episodes", e["id"])
    db.set_setting("category_perf", {"stories": {"avg_pct": 6.0, "n": 4, "mins_per_ep": 1400.0},
                                     "dinosaurs": {"avg_pct": 22.0, "n": 2, "mins_per_ep": 40.0}})
    w = planner.weights()
    assert w["stories"] > w["dinosaurs"]                 # 2-3K-view stories beat a 17-view topic with a high %


def test_december_plans_christmas_episodes():
    from datetime import date
    from app.kids import planner
    themes = [e["theme"] for e in planner.upcoming(30, date(2026, 12, 1))]
    assert any("Christmas" in t for t in themes)
