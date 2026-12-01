"""On-time publishing: upload ahead as a YouTube-scheduled video; posting zone follows the audience."""
from datetime import datetime, timedelta, timezone

from app import pipeline, storage
from app.db import get_db
from app.kids import growth
from app.publish import youtube


def _approved(at):
    return get_db().insert("episodes", {"kind": "episode", "status": "approved", "topic": "Moon", "category": "space",
                                        "video_url": "x.mp4", "meta": {"title": "Moon", "description": "Hi."},
                                        "publish_at": at.isoformat(timespec="seconds")})


def test_future_slot_is_uploaded_as_youtube_scheduled_and_past_slot_goes_public(monkeypatch, tmp_path):
    calls = []
    f = tmp_path / "v.mp4"
    f.write_bytes(b"0")
    monkeypatch.setattr(storage, "fetch", lambda url: f)
    monkeypatch.setattr(youtube, "upload", lambda *a, **k: calls.append((a[4], k.get("publish_at"))) or {"id": "v1", "url": "u", "privacy": a[4]})
    monkeypatch.setattr(youtube, "ensure_playlist", lambda *a, **k: "p")
    monkeypatch.setattr(youtube, "add_to_playlist", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "make_short", lambda eid, n=0: None)
    for e in get_db().query("episodes", eq={"status": "approved"}):
        get_db().update("episodes", e["id"], {"status": "rejected"})
    now = datetime.now(timezone.utc)
    soon, late, past = _approved(now + timedelta(hours=5)), _approved(now + timedelta(hours=100)), _approved(now - timedelta(minutes=3))
    done = pipeline.publish_due()
    assert past["id"] in done and soon["id"] in done and late["id"] not in done      # 100 h away: not yet
    assert ("public", None) in calls                                               # overdue: public now
    priv = [c for c in calls if c[0] == "private"]
    assert len(priv) == 1 and priv[0][1].endswith("Z")                             # YouTube publishes it on time
    ep = get_db().get("episodes", soon["id"])
    assert ep["status"] == "published" and ep["youtube"]["scheduled_for"] and ep["published_at"][:13] == soon["publish_at"][:13]


def test_pick_timezone_follows_a_clear_leader_only():
    assert growth.pick_timezone({"IN": 50, "US": 20}) is None                        # too few views
    assert growth.pick_timezone({"IN": 700, "US": 200, "GB": 100}) == "Asia/Kolkata"
    assert growth.pick_timezone({"US": 300, "IN": 300, "GB": 250, "PH": 250}) is None  # nobody clearly leads


def test_bedtime_episodes_take_the_last_slot_of_the_day():
    from zoneinfo import ZoneInfo
    from app.settings import app_settings
    s = app_settings()
    at = pipeline.slot_for({"category": "bedtime"})
    assert datetime.fromisoformat(at).astimezone(ZoneInfo(s["timezone"])).strftime("%H:%M") == max(s["post_times"])


def test_two_shorts_a_day_and_never_on_top_of_an_episode():
    db = get_db()
    at = datetime(2030, 1, 1, 15, 0, tzinfo=timezone.utc)
    db.insert("episodes", {"kind": "short", "status": "approved", "topic": "A", "publish_at": at.isoformat(timespec="seconds")})
    assert pipeline.short_slot(at + timedelta(hours=3)).startswith("2030-01-01T18:00")   # room for a second Short
    db.insert("episodes", {"kind": "short", "status": "approved", "topic": "B", "publish_at": (at + timedelta(hours=3)).isoformat(timespec="seconds")})
    assert pipeline.short_slot(at + timedelta(hours=5)).startswith("2030-01-02T20:00")   # that day has its two
    db.insert("episodes", {"kind": "episode", "status": "approved", "topic": "E",
                           "publish_at": datetime(2030, 1, 3, 13, 0, tzinfo=timezone.utc).isoformat(timespec="seconds")})
    assert pipeline.short_slot(datetime(2030, 1, 3, 13, 10, tzinfo=timezone.utc)).startswith("2030-01-03T14:10")   # an hour clear of it


def test_overdue_video_on_a_full_day_moves_to_a_new_slot(monkeypatch):
    db = get_db()
    for e in db.query("episodes", in_={"status": ["approved", "published"]}, limit=500):
        db.delete("episodes", e["id"])
    day = datetime.now(timezone.utc) - timedelta(days=2)
    for h in range(6):                                                     # that day is already full
        db.insert("episodes", {"kind": "episode", "status": "published", "topic": "X",
                               "published_at": day.replace(hour=h).isoformat(timespec="seconds")})
    late = db.insert("episodes", {"kind": "short", "status": "approved", "topic": "S", "video_url": "x.mp4",
                                  "publish_at": day.replace(hour=20).isoformat(timespec="seconds")})
    monkeypatch.setattr(pipeline, "publish", lambda eid, force=False: None)
    assert late["id"] not in pipeline.publish_due()
    assert db.get("episodes", late["id"])["publish_at"] > datetime.now(timezone.utc).isoformat(timespec="seconds")


def test_a_day_short_of_three_videos_gets_catalogue_shorts(monkeypatch):
    db = get_db()
    for e in db.query("episodes", in_={"status": ["approved", "published", "publishing"]}, limit=500):
        db.delete("episodes", e["id"])
    made = []

    def fake(at, log_=None):
        made.append(at)
        return db.insert("episodes", {"kind": "short", "status": "approved", "topic": "C",
                                      "publish_at": at.isoformat(timespec="seconds")})
    monkeypatch.setattr(pipeline, "catalogue_short", fake)
    out = pipeline.daily_minimum(days=1)
    assert len(out) == 3 and len(made) == 3                     # an empty day gets three
    assert pipeline.daily_minimum(days=1) == []                 # and is then full


def test_live_shorts_go_out_as_instagram_reels_once(monkeypatch):
    from app.publish import instagram
    from datetime import datetime, timedelta, timezone
    db = get_db()
    for e in db.query("episodes", eq={"kind": "short"}, limit=500):
        db.delete("episodes", e["id"])
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
    future = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat(timespec="seconds")
    live = db.insert("episodes", {"kind": "short", "status": "published", "topic": "L", "video_url": "https://x/l.mp4",
                                  "published_at": past, "meta": {"title": "Mimi's Colors 🎵 Sing Along! #shorts",
                                  "description": "Sing along!\n\nLearn colours with Mimi.\n\n#LearnColors #Shorts"}})
    db.insert("episodes", {"kind": "short", "status": "published", "topic": "F", "video_url": "https://x/f.mp4",
                           "published_at": future, "meta": {"title": "F"}})
    monkeypatch.setattr(instagram, "token", lambda: "tok")
    monkeypatch.setattr(instagram, "refresh", lambda: True)
    posted = []
    monkeypatch.setattr(instagram, "post_reel", lambda url, cap: posted.append((url, cap)) or {"id": "1", "permalink": "p"})
    assert pipeline.instagram_reels() == [live["id"]]                    # only the one already live on YouTube
    assert "#shorts" not in posted[0][1].lower().split("\n")[0] and "link in bio" in posted[0][1]
    assert pipeline.instagram_reels() == []                              # never twice
