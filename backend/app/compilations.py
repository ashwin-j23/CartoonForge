"""Long compilations: the best-kept episodes of one theme, drawn again in 1080p and joined.

Suggested videos reward watch time, and a compilation is what a parent leaves playing. The stored copies of published
episodes are only 540p previews, so every part is rendered again from its script: greetings, quizzes and recaps left
out, one goodbye at the very end. That takes 1-3 hours, so it runs as its own GitHub job (.github/workflows/
compilation.yml: Tuesday, Thursday, Saturday), not inside the two-hourly worker. The finished file goes straight to
YouTube; it is never stored (it would fill the storage).
"""
from __future__ import annotations

import copy
import shutil
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import config, storage
from .db import get_db
from .kids import writer
from .settings import app_settings

# what each compilation is made of; the next one is always the theme that waited longest
THEMES = {
    "bedtime": {"title": "Bedtime Stories", "emoji": "🌙", "cats": ("bedtime",), "word": "bedtime",
                "about": "calm bedtime stories with Hoppy the little frog and his friends"},
    "stories": {"title": "Story Time for Kids", "emoji": "📚", "cats": ("stories", "books"), "word": "",
                "about": "gentle fables and stories with Hoppy the little frog and his friends"},
    "learning": {"title": "Learning Videos for Kids", "emoji": "🌈", "word": "",
                 "cats": ("numbers", "abc", "colors_shapes", "animals", "science", "space", "dinosaurs", "vehicles",
                          "habits", "feelings", "world"),
                 "about": "colours, counting, animals and kind habits with Hoppy the little frog and his friends"},
}
LEAVE_OUT = ("hello", "recap", "game", "movement")     # a compilation part is the story and its song
MIN_PARTS = 3
PUBLISH_AT = "17:00"                                   # channel time: away from the morning episode and its Short


def kept(ep: dict) -> float:
    """How well an episode holds its viewers: average % watched, pulled towards the channel's usual 7% when only a
    few people watched (a 40-view episode at 35% says little)."""
    st = ep.get("stats") or {}
    v = float(st.get("views") or 0)
    return (float(st.get("avg_pct") or 0) * v + 7.0 * 500) / (v + 500)


def in_theme(ep: dict, theme: str) -> bool:
    t = THEMES[theme]
    title = str((ep.get("meta") or {}).get("title") or ep.get("topic") or "").lower()
    return ep.get("category") in t["cats"] or bool(t["word"] and t["word"] in title)


def next_theme(done: list[dict]) -> str:
    """The theme whose last compilation is oldest (never made = first)."""
    last = {t: max((str(c.get("published_at") or "") for c in done if (c.get("meta") or {}).get("theme") == t), default="")
            for t in THEMES}
    return min(THEMES, key=lambda t: last[t])


def pick(eps: list[dict], done: list[dict], theme: str, minutes: float) -> list[dict]:
    """The best-kept episodes of the theme, up to `minutes` of story. Episodes of the last two compilations sit out,
    unless that leaves too few."""
    from .kids.planner import story_key
    done = sorted(done, key=lambda c: str(c.get("published_at") or ""), reverse=True)
    used = {i for c in done[:2] for i in c.get("parts") or []}
    now = datetime.now(timezone.utc).isoformat()
    pool = [e for e in eps if e.get("kind", "episode") in (None, "episode") and e.get("status") == "published"
            and e.get("script") and e.get("language", "en") == "en" and str(e.get("published_at") or "") <= now
            and in_theme(e, theme)]
    pool.sort(key=lambda e: (e["id"] in used, -kept(e)))
    out, total, seen = [], 0.0, set()
    for e in pool:
        key = story_key(e.get("topic"))
        if key and key in seen:
            continue
        if total >= minutes * 60 or (e["id"] in used and len(out) >= MIN_PARTS):
            break
        seen.add(key)
        out.append(e)
        total += part_seconds(e)
    return out


def part_script(ep: dict, last: bool) -> dict:
    sc = copy.deepcopy(ep["script"])
    segs = [g for g in sc["segments"] if g["kind"] not in LEAVE_OUT and (g["kind"] != "goodbye" or last)]
    if len([g for g in segs if g["kind"] != "goodbye"]) < 2:         # a quiz-only episode: keep its middle
        segs = [g for g in sc["segments"] if g["kind"] != "hello" and (g["kind"] != "goodbye" or last)]
    first = segs[0]["scenes"]
    while len(first) > 3 and writer.SLOW_START.search(first[0]["text"]):
        first.pop(0)
    sc["segments"] = segs
    return writer.short_ending(sc)


def part_seconds(ep: dict) -> float:
    return writer.template_seconds(part_script(ep, False)["segments"], ep.get("age_band") or "preschool")


def short_title(ep: dict) -> str:
    import re
    t = str((ep.get("meta") or {}).get("title") or ep.get("topic") or "")
    t = re.split(r"\s*(?:[|(]|[\U0001F300-\U0001FAFF\u2600-\u27BF])", t)[0].strip(" -–:!")
    return re.sub(r"^Bedtime Story for Kids:\s*", "", t)


def packaging(theme: str, parts: list[dict], lengths: list[float], channel: str) -> dict:
    """Title, description with chapters. The title names the first stories, so no two compilations share one."""
    t, mins = THEMES[theme], int(round(sum(lengths) / 60))
    names = [short_title(p) for p in parts]
    head = f"{mins} Minutes of {t['title']} {t['emoji']}"
    title = head
    for n in names[:3]:
        longer = f"{title}{' | ' if title == head else ', '}{n}"
        if len(longer) > 88:
            break
        title = longer
    if title == head:
        title = f"{head} | {names[0][:85 - len(head)].rsplit(' ', 1)[0]}"
    title = f"{title} & More"[:100]
    rows, at = [], 0.0
    for n, secs in zip(names, lengths):
        rows.append(f"{int(at) // 60}:{int(at) % 60:02d} {n[:70]}")
        at += secs
    desc = (f"{mins} minutes of {t['about']}, for ages 3-5. Press play and let the stories keep going.\n\n"
            "Chapters:\n" + "\n".join(rows) + f"\n\n👉 Grown-ups: subscribe to {channel} for new stories every week.\n\n"
            f"#KidsStories #{t['title'].split()[0]}{t['title'].split()[1]} #{channel.replace(' ', '')}")
    return {"title": title, "description": desc, "category_id": "27", "theme": theme, "playlist": f"⭐ Long Videos | {channel}",
            "tags": ["kids stories", "bedtime stories for kids", "story time for kids", "compilation", "preschool",
                     "toddler learning", "kids cartoons", channel]}


def slot(s: dict) -> str:
    """Today's or the next day's PUBLISH_AT, at least an hour from now."""
    tz = ZoneInfo(s.get("timezone") or "UTC")
    hh, mm = (int(x) for x in PUBLISH_AT.split(":"))
    t = datetime.now(tz).replace(hour=hh, minute=mm, second=0, microsecond=0)
    if t < datetime.now(tz) + timedelta(hours=1):
        t += timedelta(days=1)
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def due(s: dict | None = None, today=None) -> bool:
    s = s or app_settings()
    today = today or datetime.now(ZoneInfo(s.get("timezone") or "UTC")).date()
    return bool(s.get("compilation_weekly", True)) and not s.get("kill_switch") and \
        today.weekday() in (s.get("compilation_weekdays") or [])


def make(theme: str | None = None, budget_s: float = 4.5 * 3600) -> dict:
    """Render the parts, join them, upload (scheduled). Raises ValueError when there aren't enough episodes."""
    from .pipeline import BINGE, log, palette_for
    from .publish import youtube
    from .render import episode as epr
    db, s, t0 = get_db(), app_settings(), time.time()
    if s.get("kill_switch"):
        raise ValueError("Kill switch is on: nothing is published")
    claim = db.get_setting("compilation_claim") or {}
    if float(claim.get("until") or 0) > time.time():
        raise ValueError("A compilation is already being made")
    db.set_setting("compilation_claim", {"until": time.time() + budget_s + 1800})
    work = config.WORK_DIR / f"comp-{int(time.time())}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        eps = db.query("episodes", eq={"status": "published"}, limit=1000)
        done = [e for e in eps if e.get("kind") == "compilation"]
        theme = theme if theme in THEMES else next_theme(done)
        minutes = float(s.get("compilation_minutes", 30))
        parts = pick(eps, done, theme, minutes)
        if len(parts) < MIN_PARTS:
            raise ValueError(f"Only {len(parts)} published {theme} episodes: a compilation needs {MIN_PARTS}")
        log(f"Compilation ({theme}): drawing {len(parts)} episodes again in 1080p: " + ", ".join(short_title(p)[:30] for p in parts))
        files, lengths = [], []
        for n, p in enumerate(parts):
            # no time for another part: finish with what is there (the last part drawn then has no goodbye; fine)
            if files and len(files) >= MIN_PARTS and (time.time() - t0) / len(files) * (len(files) + 1) > budget_s:
                parts = parts[:len(files)]
                break
            var = p.get("variant") or {}
            rs = {**s, "_meta": p.get("meta") or {}, "_pace": var.get("pace") or s.get("pace"), "_style": "classic",
                  "_animation": "code", "_palette": p.get("rendered_palette") or palette_for(p, s), "human_voices": False}
            w = work / f"p{n}"
            w.mkdir()
            r = epr.render(part_script(p, n == len(parts) - 1), rs, w, lambda m: None)
            f = work / f"part{n}.mp4"
            shutil.move(str(r["video"]), f)
            shutil.rmtree(w, ignore_errors=True)
            files.append(f)
            lengths.append(float(r["duration"]))
            log(f"Compilation part {n + 1}/{len(parts)} drawn: {short_title(p)[:50]} ({r['duration'] / 60:.1f} min)")
        out = epr.compile_videos(files, work / "compilation.mp4")
        total = epr.probe_duration(out)
        if abs(total - sum(lengths)) > 5 + 2 * len(files):
            raise RuntimeError(f"Joined file is {total:.0f}s, its parts are {sum(lengths):.0f}s: not uploaded")
        name = s.get("channel_name", "Croakaboo")
        meta, lead = packaging(theme, parts, lengths, name), parts[0]
        thumb = epr.thumbnail({**lead["script"], "title_idea": f"{int(round(total / 60))} Minutes"},
                              {**s, "_meta": {**(lead.get("meta") or {}), "thumb_text": f"{int(round(total / 60))} Minutes"},
                               "_style": "classic", "_thumb": "duo", "_palette": lead.get("rendered_palette") or palette_for(lead, s)},
                              work / "thumb.jpg")
        when = slot(s)
        res = youtube.upload(out, meta["title"], meta["description"], meta["tags"], "private", thumb, "en", None, "", "27",
                             made_for_kids=True, synthetic=bool(s.get("ai_disclosure")), publish_at=when.replace("+00:00", "Z"))
        ep = db.insert("episodes", {
            "kind": "compilation", "status": "published", "category": lead["category"], "topic": meta["title"],
            "age_band": lead.get("age_band"), "language": "en", "meta": meta, "video_url": None, "duration": round(total, 1),
            "parts": [p["id"] for p in parts], "timeline": [], "editions": {}, "safety": {"ok": True, "issues": []},
            "publish_at": when, "published_at": when, "archived": True,
            "youtube": {**res, "privacy": "public", "scheduled_for": when}})
        try:
            db.update("episodes", ep["id"], {"thumb_url": storage.put(thumb, f"compilations/{ep['id']}.jpg", "image/jpeg")})
        except Exception:  # noqa: BLE001  (only the dashboard's small picture)
            pass
        log(f"Compilation uploaded ({total / 60:.0f} min, {len(parts)} episodes), public at {when}: {res['url']}", ep=ep["id"])
        for title, about in ((meta["playlist"], f"Long videos from {name}."), BINGE["episode"]):
            try:
                youtube.add_to_playlist(youtube.ensure_playlist(title, about, ""), res["id"], "")
            except Exception as e:  # noqa: BLE001
                log(f"Playlist add failed ({title}): {str(e)[:120]}", "warn", ep["id"])
        return db.get("episodes", ep["id"])
    finally:
        db.set_setting("compilation_claim", {})
        shutil.rmtree(work, ignore_errors=True)
