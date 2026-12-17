"""The daily A-to-Z channel report: read only, ranked actions, every action labelled."""
from fastapi.testclient import TestClient

from app import config, main
from app.db import get_db
from app.kids import insights
from app.publish import youtube


def _v(i, kind="episode", **k):
    base = {"id": f"e{i}", "yt": f"y{i}", "title": f"Episode {i}", "kind": kind, "category": "stories",
            "published_at": f"2026-12-{i + 1:02d}", "duration": 240, "has_sequel": False, "views_total": 50,
            "avg_pct": 40.0, "avg_s": 90, "views": 100, "subs": 0, "minutes": 100.0, "impressions": 5000, "ctr": 2.0,
            "hold30": 0.6}
    return {**base, **k}


def test_hold_at_reads_the_curve_at_30_seconds():
    curve = [(0.0, 1.0), (0.1, 0.8), (0.2, 0.5), (1.0, 0.1)]
    assert insights.hold_at(curve, 300) == 0.8            # 30 s of 300 s = ratio 0.1
    assert insights.hold_at(curve, 200) == 0.65           # ratio 0.15: half way between 0.8 and 0.5
    assert insights.hold_at(curve, 20) is None            # a video shorter than 30 s has no 0:30
    assert insights.hold_at([], 300) is None


def test_analyze_ranks_what_matters_and_labels_every_action():
    vids = [_v(i) for i in range(8)]
    vids[0].update(title="Clever Fox and the Rooster", ctr=6.0, hold30=0.78, views=900, subs=9)
    vids[1].update(title="A very long title that will surely be cut off on a phone screen", impressions=40000, ctr=0.5)
    vids[2].update(hold30=0.3, views_total=2000)            # breakout without a sequel
    vids.append(_v(9, kind="short", views=300, subs=2, impressions=None, ctr=None, hold30=None))
    snap = {"at": "2026-12-17T00:00:00", "days": 28, "videos": vids,
            "traffic": {"RELATED_VIDEO": 912, "SUBSCRIBER": 49, "NO_LINK_OTHER": 21, "YT_SEARCH": 2},
            "dubs": {"id": {"videos": 10, "views": 600}, "es": {"videos": 10, "views": 30}, "hi": {"videos": 9, "views": 10}},
            "channel": {"subscribers": 120}, "missing": []}
    rep = insights.analyze(snap, {"dub_focus": "es", "shorts_made_for_kids": False, "pipeline_freeze_until": "2999-01-01"})
    ids = [a["id"] for a in rep["actions"]]
    for want in ("packaging:low_ctr", "packaging:long_titles", "retention:best_opening", "subscribers:converters",
                 "subscribers:sequels", "traffic:search", "languages:focus", "languages:drop", "risk:coppa"):
        assert want in ids, want
    assert [a["rank"] for a in rep["actions"]] == list(range(1, len(ids) + 1))
    assert all(a["kind"] in ("auto", "needs_yes", "later", "do") for a in rep["actions"])
    scores = [a["score"] for a in rep["actions"]]
    assert scores == sorted(scores, reverse=True)
    # live-video changes always wait for a yes; pipeline changes wait for the recovery plan
    assert next(a for a in rep["actions"] if a["id"] == "packaging:low_ctr")["kind"] == "needs_yes"
    assert next(a for a in rep["actions"] if a["id"] == "traffic:search")["kind"] == "later"
    assert rep["freeze_until"] == "2999-01-01"
    low = next(a for a in rep["actions"] if a["id"] == "packaging:low_ctr")
    assert low["videos"][0]["id"] == "e1"
    assert rep["summary"]["traffic"]["suggested"] == 92.7
    assert rep["summary"]["traffic"]["search"] == 0.2
    assert "id" in next(a for a in rep["actions"] if a["id"] == "languages:focus")["do"]


def test_after_the_freeze_pipeline_changes_are_ready_to_do():
    snap = {"videos": [_v(i, hold30=0.4) for i in range(4)], "traffic": {"YT_SEARCH": 1, "RELATED_VIDEO": 99}}
    rep = insights.analyze(snap, {"pipeline_freeze_until": "2000-01-01"})
    assert rep["freeze_until"] is None
    assert next(a for a in rep["actions"] if a["id"] == "retention:opening")["kind"] == "do"


def test_a_drop_in_momentum_is_flagged():
    hist = [{"day": f"d{i}", "views": 1000} for i in range(7)] + [{"day": "now", "views": 700}]
    rep = insights.analyze({"videos": []}, {}, hist)
    assert rep["summary"]["trend_7d"] == -30.0
    assert rep["actions"][0]["id"] == "momentum:down"


def test_run_reads_only_and_the_api_serves_the_report(monkeypatch):
    db = get_db()
    ep = db.insert("episodes", {"kind": "episode", "status": "published", "topic": "The Ox and the Frog", "category": "stories",
                                "duration": 240, "youtube": {"id": "YT1"}, "stats": {"views": 500, "avg_pct": 45.0},
                                "editions": {"id": {"youtube": {"id": "D1"}, "stats": {"views": 70}}}})
    writes = []
    monkeypatch.setattr(youtube, "video_report", lambda ids, days=28, t="": ({"YT1": {"views": 400, "subs": 3, "minutes": 600.0,
                                                                                     "impressions": 20000, "ctr": 1.1}}, []))
    monkeypatch.setattr(youtube, "traffic_sources", lambda days=28, t="": {"RELATED_VIDEO": 380, "YT_SEARCH": 2})
    monkeypatch.setattr(youtube, "channel_info", lambda t="": {"subscribers": 40})
    monkeypatch.setattr(youtube, "retention_curve", lambda vid, t="": [(0.0, 1.0), (0.125, 0.5), (1.0, 0.2)])
    for name in ("update_video", "upload", "enforce_made_for_kids", "hide_old_copies"):
        monkeypatch.setattr(youtube, name, lambda *a, _n=name, **k: writes.append(_n))
    try:
        rep = insights.run(lambda m: None)
        assert not writes                                   # never touches the live channel
        assert rep["summary"]["ctr"] == 1.1
        assert rep["summary"]["hold30"] == 0.5
        assert any(a["id"] == "packaging:channel_ctr" for a in rep["actions"])
        c = TestClient(main.app)
        h = {"Authorization": "Bearer " + c.post("/api/login", json={"password": config.ADMIN_PASSWORD}).json()["token"]}
        got = c.get("/api/insights/report", headers=h).json()
        assert got["actions"]
        assert got["history"][-1]["views"] == 400
        assert c.get("/api/insights/report").status_code == 401
    finally:
        db.delete("episodes", ep["id"])
