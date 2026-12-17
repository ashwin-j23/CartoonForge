"""The channel's daily A-to-Z analysis: what the numbers say, and what to do next, ranked.

Once a day, after the stats are refreshed (pipeline.tick → refresh_analytics), `run()`:

  1. collect()  reads the channel (read only): per-video views, watch time, subscribers gained, thumbnail
                impressions and click-through rate, average % watched, how many children are still watching at
                0:30, where the views come from (suggested, browse, search ...), and the dubbed channel by language.
  2. analyze()  scores titles and thumbnails (CTR), openings (0:30 hold), retention, subscriber conversion,
                traffic sources, languages, Shorts and momentum, and turns them into a ranked action list.
  3. The report is saved (setting `insights_report`, one summary a day in `insights_history`) and shown on
     Insights → Report.

It never changes anything on YouTube. Every action is labelled:
  auto       the pipeline already does this on its own (sequels, category weights, dub focus ...)
  needs_yes  a change to live videos or channel settings: AJ decides first
  later      a change to how episodes are made: held until `pipeline_freeze_until` (the recovery plan runs first)
  do         worth looking at now, nothing to approve
"""
from __future__ import annotations

import statistics
from datetime import date, datetime, timezone

from ..db import get_db, now_iso
from ..settings import app_settings

DAYS = 28
CURVES = 15                    # retention curves read per run (one API call each)
HOLD_AT_S = 30
MIN_IMPRESSIONS = 300          # a CTR on fewer impressions is noise
SOURCE_NAMES = {"RELATED_VIDEO": "suggested", "SUBSCRIBER": "browse", "YT_SEARCH": "search", "NO_LINK_OTHER": "direct",
                "PLAYLIST": "playlists", "YT_CHANNEL": "channel page", "SHORTS": "Shorts feed", "EXT_URL": "external",
                "END_SCREEN": "end screens", "NOTIFICATION": "notifications", "YT_OTHER_PAGE": "other YouTube"}
IMPACT = {"high": 3.0, "medium": 2.0, "low": 1.0}


# ---------------------------------------------------------------- 1. collect (read only)
def hold_at(curve: list, duration_s: float, at_s: float = HOLD_AT_S) -> float | None:
    """Share of the audience still watching at `at_s` seconds, from a YouTube retention curve [(ratio, watch ratio)]."""
    if not curve or not duration_s or duration_s <= at_s:
        return None
    x = at_s / duration_s
    pts = sorted(curve)
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= x <= x1:
            return round(y0 + (y1 - y0) * ((x - x0) / (x1 - x0) if x1 > x0 else 0), 3)
    return round(pts[-1][1], 3) if x > pts[-1][0] else round(pts[0][1], 3)


def _title(e: dict) -> str:
    return (e.get("meta") or {}).get("title") or e.get("topic") or ""


def _try(missing: list, what: str, fn, default):
    """Run one read; on failure note what is missing and return the default."""
    try:
        return fn()
    except Exception as ex:  # noqa: BLE001
        missing.append(f"{what} ({str(ex)[:80]})")
        return default


def _holds(youtube, rows: list, missing: list) -> dict:
    """{youtube id: share still watching at 0:30} for the most recent episodes."""
    recent = sorted((e for e in rows if e.get("kind", "episode") == "episode" and e.get("duration")),
                    key=lambda e: str(e.get("published_at") or ""), reverse=True)[:CURVES]
    holds: dict = {}
    for e in recent:
        try:
            h = hold_at(youtube.retention_curve(e["youtube"]["id"]), float(e["duration"]))
        except Exception:  # noqa: BLE001 - needs the analytics scope
            missing.append("retention curves")
            break
        if h is not None:
            holds[e["youtube"]["id"]] = h
    return holds


def _video_row(e: dict, rp: dict, hold) -> dict:
    st = e.get("stats") or {}
    return {"id": e["id"], "yt": e["youtube"]["id"], "title": _title(e), "kind": e.get("kind", "episode"),
            "category": e.get("category"), "published_at": e.get("published_at"),
            "duration": e.get("duration"), "has_sequel": bool(e.get("sequel_id")),
            "views_total": int(st.get("views") or 0), "avg_pct": st.get("avg_pct"), "avg_s": st.get("avg_s"),
            "views": rp.get("views"), "subs": rp.get("subs"), "minutes": rp.get("minutes"),
            "impressions": rp.get("impressions"), "ctr": rp.get("ctr"), "hold30": hold}


def _dub_views(db) -> dict:
    dubs: dict = {}
    for e in db.query("episodes", in_={"status": ["approved", "published"]}, limit=500, light=True):
        for lg, ed in (e.get("editions") or {}).items():
            if isinstance(ed, dict) and (ed.get("youtube") or {}).get("id"):
                d = dubs.setdefault(lg, {"videos": 0, "views": 0})
                d["videos"] += 1
                d["views"] += int((ed.get("stats") or {}).get("views") or 0)
    return dubs


def collect() -> dict:
    """Everything the analysis needs, read from the database and YouTube. Missing pieces are listed, never fatal."""
    from ..publish import youtube
    db = get_db()
    missing: list[str] = []
    rows = [e for e in db.query("episodes", eq={"status": "published"}, limit=500) if (e.get("youtube") or {}).get("id")]
    ids = [e["youtube"]["id"] for e in rows]
    report, miss = _try(missing, "per-video analytics", lambda: youtube.video_report(ids, DAYS), ({}, []))
    missing += miss
    traffic = _try(missing, "traffic sources", lambda: youtube.traffic_sources(DAYS), {})
    channel = _try(missing, "channel totals", youtube.channel_info, {})
    holds = _holds(youtube, rows, missing)
    videos = [_video_row(e, report.get(e["youtube"]["id"]) or {}, holds.get(e["youtube"]["id"])) for e in rows]
    return {"at": now_iso(), "days": DAYS, "videos": videos, "traffic": traffic, "channel": channel,
            "dubs": _dub_views(db), "missing": sorted(set(missing))}


# ---------------------------------------------------------------- 2. analyze (pure: snapshot in, report out)
def _med(xs: list) -> float | None:
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def _act(area: str, key: str, title: str, why: str, do: str, impact: str, kind: str, videos: list | None = None,
         weight: float = 1.0) -> dict:
    return {"id": f"{area}:{key}", "area": area, "title": title, "why": why, "do": do, "impact": impact,
            "kind": kind, "videos": videos or [], "score": round(IMPACT[impact] * weight, 2)}


def _v(v: dict) -> dict:
    return {"id": v["id"], "title": v["title"][:80], "yt": v["yt"]}


def _totals(snap: dict, vids: list, eps: list) -> dict:
    """Channel-wide numbers every section reads."""
    imp = sum(v["impressions"] or 0 for v in vids if v["ctr"] is not None)
    clicks = sum((v["impressions"] or 0) * (v["ctr"] or 0) / 100 for v in vids if v["ctr"] is not None)
    traffic = snap.get("traffic") or {}
    tv = sum(traffic.values()) or 0
    return {"days": snap.get("days", DAYS),
            "views": sum(v["views"] or 0 for v in vids), "subs": sum(v["subs"] or 0 for v in vids),
            "imp": imp, "clicks": clicks, "ctr": round(100 * clicks / imp, 2) if imp else None,
            "share": {SOURCE_NAMES.get(k, k.lower()): round(100 * n / tv, 1) for k, n in traffic.items()} if tv else {},
            "holds": [v["hold30"] for v in eps if v["hold30"] is not None],
            "pcts": [v["avg_pct"] for v in eps if v["avg_pct"] is not None]}


# --- titles & thumbnails: click-through rate
def _channel_ctr(t: dict, rated: list) -> list:
    if t["ctr"] is None or t["ctr"] >= 2:
        return []
    return [_act("packaging", "channel_ctr", f"Click-through rate is {t['ctr']}% (kids' channels usually see 3-6%)",
                 f"{t['imp']:,} thumbnail impressions in {t['days']} days turned into {int(t['clicks']):,} views.",
                 "Test new thumbnails and titles on the videos with the most impressions first (list below). "
                 "One change per video, compare after 7 days.", "high", "needs_yes",
                 [_v(v) for v in sorted(rated, key=lambda v: -(v["impressions"] or 0))[:5]], weight=1 + t["imp"] / 500_000)]


def _ctr_outliers(rated: list, later: str) -> list:
    mctr = _med([v["ctr"] for v in rated])
    if not mctr:
        return []
    acts = []
    low = sorted((v for v in rated if v["ctr"] < 0.6 * mctr), key=lambda v: -(v["impressions"] or 0))[:6]
    if low:
        lost = int(sum((v["impressions"] or 0) * (mctr - v["ctr"]) / 100 for v in low))
        acts.append(_act("packaging", "low_ctr", f"{len(low)} videos are shown a lot but rarely clicked",
                         f"Their CTR is under 60% of the channel's median ({mctr}%). At the median they would have had "
                         f"about {lost:,} more views.", "Retitle and re-thumbnail these, starting with the first one.",
                         "high", "needs_yes", [_v(v) for v in low], weight=1 + lost / 2000))
    best = sorted(rated, key=lambda v: -v["ctr"])[:3]
    if best and best[0]["ctr"] >= 1.5 * mctr:
        acts.append(_act("packaging", "best_ctr", "Copy what the best-clicked thumbnails do",
                         "Best CTR: " + "; ".join(f"{v['title'][:40]} ({v['ctr']}%)" for v in best) + f". Median {mctr}%.",
                         "Use the same character, colours and title pattern on new episodes.", "medium", later,
                         [_v(v) for v in best]))
    return acts


def _packaging(t: dict, vids: list, eps: list, later: str) -> list:
    rated = [v for v in vids if v["ctr"] is not None and (v["impressions"] or 0) >= MIN_IMPRESSIONS]
    acts = _channel_ctr(t, rated) + _ctr_outliers(rated, later)
    long_titles = [v for v in eps if len(v["title"]) > 50]
    if long_titles:
        acts.append(_act("packaging", "long_titles", f"{len(long_titles)} episode titles are cut off on phones",
                         "Titles over 50 characters lose their end in suggested and on TV.",
                         "Shorten them to 50 characters or fewer, the hook first.", "low", "needs_yes",
                         [_v(v) for v in long_titles[:6]]))
    return acts


# --- openings: who is still watching at 0:30
def _openings(t: dict, eps: list, later: str) -> list:
    if not t["holds"]:
        return []
    acts = []
    mh = _med(t["holds"])
    timed = [v for v in eps if v["hold30"] is not None]
    weak = sorted((v for v in timed if v["hold30"] < 0.55), key=lambda v: v["hold30"])
    if mh is not None and mh < 0.65:
        acts.append(_act("retention", "opening", f"Half the children leave in the first 30 seconds (median hold {round(mh * 100)}%)",
                         f"{len(weak)} of {len(t['holds'])} recent episodes keep fewer than 55% at 0:30.",
                         "Open on the problem in the first 5 seconds: no title card, no greeting first. Compare the "
                         "weakest openings with the best one.", "high", later, [_v(v) for v in weak[:5]],
                         weight=1.5))
    top = max(timed, key=lambda v: v["hold30"])
    if top["hold30"] >= 0.7:
        acts.append(_act("retention", "best_opening", f"Best opening: {top['title'][:50]} ({round(top['hold30'] * 100)}% at 0:30)",
                         "This opening keeps the most children; it is the template to copy.",
                         "Reuse its first 10 seconds' structure in new scripts.", "medium", later, [_v(top)]))
    return acts


def _categories(t: dict, eps: list) -> list:
    if not t["pcts"]:
        return []
    cats: dict = {}
    for v in eps:
        if v["avg_pct"] is not None and v["category"]:
            cats.setdefault(v["category"], []).append(v["avg_pct"])
    ranked = sorted(((c, statistics.mean(x), len(x)) for c, x in cats.items() if len(x) >= 2), key=lambda r: -r[1])
    if len(ranked) < 2 or ranked[0][1] - ranked[-1][1] < 10:
        return []
    return [_act("retention", "categories", f"'{ranked[0][0]}' holds children best, '{ranked[-1][0]}' worst",
                 f"Average watched: {ranked[0][1]:.0f}% vs {ranked[-1][1]:.0f}% (channel median {_med(t['pcts']):.0f}%).",
                 "The planner already weights categories by watch time; nothing to do unless you want to drop "
                 f"'{ranked[-1][0]}' entirely.", "medium", "auto")]


# --- subscribers: which videos turn viewers into subscribers
def _converters(vids: list) -> list:
    conv = [v for v in vids if (v["views"] or 0) >= 100 and v["subs"] is not None]
    if not conv:
        return []
    for v in conv:
        v["subs_per_1k"] = round(1000 * v["subs"] / v["views"], 2)
    top = sorted(conv, key=lambda v: -v["subs_per_1k"])[:3]
    if top[0]["subs_per_1k"] <= 0:
        return []
    return [_act("subscribers", "converters", f"Best subscriber converter: {top[0]['title'][:50]}",
                 "; ".join(f"{v['title'][:40]}: {v['subs_per_1k']} subs per 1,000 views" for v in top),
                 "Feature it as the channel trailer and first in the series playlist; give it a sequel.",
                 "high", "needs_yes", [_v(v) for v in top], weight=1.2)]


def _subscribers(t: dict, vids: list, eps: list) -> list:
    acts = _converters(vids)
    views, subs = t["views"], t["subs"]
    if views and subs / max(views, 1) < 0.001:
        acts.append(_act("subscribers", "rate", f"{subs} subscribers from {views:,} views ({1000 * subs / max(views, 1):.1f} per 1,000)",
                         "Made-for-kids videos have no subscribe button prompts, cards or end screens; series and "
                         "playlists are what bring viewers back.", "Keep every episode in a series playlist (automatic) "
                         "and put the best converter on the channel page.", "medium", "auto"))
    mv = _med([x["views_total"] for x in eps]) or 0
    breaks = [v for v in eps if not v["has_sequel"] and v["views_total"] >= 300 and v["views_total"] >= 5 * mv]
    if breaks:
        acts.append(_act("subscribers", "sequels", f"{len(breaks)} breakout(s) will get a sequel",
                         "Views ≥ 300 and ≥ 5x the median: suggested traffic follows a series.",
                         "The planner queues the sequel on its own.", "medium", "auto", [_v(v) for v in breaks[:4]]))
    return acts


# --- traffic sources
def _traffic(t: dict, later: str) -> list:
    share = t["share"]
    if not share:
        return []
    acts = []
    if share.get("search", 0) < 2:
        acts.append(_act("traffic", "search", f"Search brings {share.get('search', 0)}% of views",
                         "Parents search phrases like 'bedtime story for kids' or 'learn colors for toddlers'; the "
                         "titles don't use them.", "Put one searched phrase in every new title and description.",
                         "medium", later))
    if share.get("suggested", 0) > 80:
        acts.append(_act("traffic", "suggested", f"{share['suggested']}% of views come from suggested",
                         "The channel lives off being recommended next to other videos; that rewards CTR and the "
                         "first 30 seconds above everything else.", "Fix the packaging and opening actions first.",
                         "low", "auto"))
    if share.get("browse", 0) < 10:
        acts.append(_act("traffic", "browse", f"Browse (home page, returning viewers) is {share.get('browse', 0)}%",
                         "Few viewers come back on their own: there is no habit yet.",
                         "Post at the same hours every day and keep series going.", "low", "auto"))
    return acts


# --- languages (dubbed channel)
def _languages(dubs: dict, s: dict) -> list:
    if not dubs:
        return []
    acts = []
    per = sorted(((lg, d["views"] / max(d["videos"], 1), d) for lg, d in dubs.items()), key=lambda r: -r[1])
    focus = s.get("dub_focus") or ""
    focus_views = {lg: x for lg, x, _ in per}.get(focus, 0)
    if per[0][0] != focus and per[0][1] >= 1.5 * max(focus_views, 1):
        acts.append(_act("languages", "focus", f"'{per[0][0]}' dubs earn the most views per video",
                         "; ".join(f"{lg}: {x:.0f} views/video ({d['videos']} videos)" for lg, x, d in per),
                         f"Make '{per[0][0]}' the dub focus language (now '{focus or 'none'}').", "medium", "needs_yes"))
    dead = [lg for lg, x, d in per if d["videos"] >= 8 and x < 5]
    if dead:
        acts.append(_act("languages", "drop", f"Dubs in {', '.join(dead)} get almost no views",
                         "Fewer than 5 views per video after 8+ videos.",
                         f"Drop {', '.join(dead)} from the dub rotation to spend the time elsewhere.", "low", "needs_yes"))
    return acts


# --- Shorts and the made-for-kids setting
def _shorts(t: dict, shorts: list, eps: list, s: dict) -> list:
    acts = []
    sv = _med([v["views"] for v in shorts if v["views"] is not None]) if shorts and eps else None
    ev = _med([v["views"] for v in eps if v["views"] is not None]) if shorts and eps else None
    if sv is not None and ev is not None:
        ss = sum(v["subs"] or 0 for v in shorts)
        acts.append(_act("shorts", "value", f"Shorts: median {sv:.0f} views, episodes {ev:.0f}",
                         f"Shorts brought {ss} of the {t['subs']} new subscribers in {t['days']} days.",
                         "Keep one Short per story with the full-episode link (automatic).", "low", "auto"))
    if s.get("shorts_made_for_kids") is False:
        acts.append(_act("risk", "coppa", "Shorts are uploaded as 'not made for kids'",
                         "Content aimed at children must be marked made for kids (COPPA); YouTube can reclassify it "
                         "and fines are possible.", "Decide whether to keep this setting.", "medium", "needs_yes"))
    return acts


# --- momentum (from the daily history)
def _momentum(history: list | None) -> tuple:
    hist = [h for h in (history or []) if h.get("views") is not None]
    if len(hist) < 8:
        return None, []
    a, b = hist[-1]["views"], hist[-8]["views"]
    trend = round(100 * (a - b) / b, 1) if b else None
    if trend is None or trend > -15:
        return trend, []
    return trend, [_act("momentum", "down", f"28-day views fell {abs(trend)}% in a week",
                        f"{b:,} → {a:,}.", "Check the newest uploads' CTR and 0:30 hold first.", "high", "do")]


def _rank(acts: list) -> list:
    for a in acts:                       # what AJ can act on beats what already happens
        a["score"] = round(a["score"] * KIND_FACTOR[a["kind"]], 2)
    acts.sort(key=lambda a: -a["score"])
    for i, a in enumerate(acts, 1):
        a["rank"] = i
    return acts


KIND_FACTOR = {"needs_yes": 1.0, "do": 1.0, "later": 0.8, "auto": 0.3}


def analyze(snap: dict, s: dict | None = None, history: list | None = None) -> dict:
    s = s or {}
    vids = snap.get("videos") or []
    eps = [v for v in vids if v["kind"] == "episode"]
    shorts = [v for v in vids if v["kind"] == "short"]
    freeze = s.get("pipeline_freeze_until") or ""
    frozen = bool(freeze) and date.today().isoformat() < freeze
    later = "later" if frozen else "do"
    t = _totals(snap, vids, eps)
    trend, down = _momentum(history)
    acts = _rank(_packaging(t, vids, eps, later) + _openings(t, eps, later) + _categories(t, eps)
                 + _subscribers(t, vids, eps) + _traffic(t, later) + _languages(snap.get("dubs") or {}, s)
                 + _shorts(t, shorts, eps, s) + down)
    holds, pcts = t["holds"], t["pcts"]
    return {"at": snap.get("at") or now_iso(), "days": t["days"], "freeze_until": freeze if frozen else None,
            "summary": {"views": t["views"], "subs": t["subs"], "impressions": t["imp"] or None, "ctr": t["ctr"],
                        "avg_pct": round(_med(pcts), 1) if pcts else None, "hold30": round(_med(holds), 3) if holds else None,
                        "subscribers": (snap.get("channel") or {}).get("subscribers"), "traffic": t["share"],
                        "videos": len(vids), "trend_7d": trend},
            "actions": acts, "missing": snap.get("missing") or []}


# ---------------------------------------------------------------- 3. run + store
def run(log=print) -> dict:
    db = get_db()
    snap = collect()
    hist = list(db.get_setting("insights_history", []) or [])
    today = datetime.now(timezone.utc).date().isoformat()
    rep = analyze(snap, app_settings(), hist)
    sm = rep["summary"]
    hist = [h for h in hist if h.get("day") != today] + [{"day": today, "views": sm["views"], "subs": sm["subs"],
                                                          "ctr": sm["ctr"], "hold30": sm["hold30"], "avg_pct": sm["avg_pct"]}]
    db.set_setting("insights_history", hist[-90:])
    db.set_setting("insights_report", rep)
    top = rep["actions"][0]["title"] if rep["actions"] else "nothing to fix"
    log(f"Channel report: {len(rep['actions'])} actions; top: {top[:120]}")
    return rep


def latest() -> dict:
    db = get_db()
    return {**(db.get_setting("insights_report", {}) or {}), "history": db.get_setting("insights_history", []) or []}
