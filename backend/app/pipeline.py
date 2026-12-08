"""The Supervisor: moves every episode through the agents, with retry limits and atomic claims.

planned → writing → (Writer ⇄ Critic, Safety gate) → scripted → rendering → (QA) → review
       → approved (publish_at) → publishing → published          side exits: failed, rejected

Episode kinds: "episode" (10-15 min), "short" (the song cut vertical, for discovery), "compilation" (long,
for watch time). Dubbed language editions hang off an episode (episode.editions[lang]).
"""
from __future__ import annotations

import shutil
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config, storage
from .db import get_db, now_iso
from .kids import categories, critic, meta as metamod, planner, safety, writer
from .llm.router import LLMBusy, PROVIDERS
from .settings import app_settings, secret

ACTIVE = ("writing", "rendering", "publishing")
_lock = threading.Lock()
_current: dict = {}


def log(msg: str, level: str = "info", ep: str | None = None):
    get_db().log(msg, level, ep)


def has_ai() -> bool:
    return any(secret(p.key_env) for p in PROVIDERS.values())


def _progress(eid: str):
    def f(stage: str, pct: int):
        _current.update({"id": eid, "stage": stage, "pct": pct})
        try:
            get_db().update("episodes", eid, {"progress": {"stage": stage, "pct": pct}})
        except Exception:  # noqa: BLE001
            pass
    return f


# ---------------------------------------------------------------- create
def create(category: str | None = None, topic: str | None = None, age_band: str | None = None,
           minutes: float | None = None, why: str = "Requested", source: dict | None = None,
           art_style: str | None = None, animation: str | None = None, ai_budget_usd: float | None = None,
           palette: str | None = None) -> dict:
    s = app_settings()
    if source:
        category, topic = "books", source["title"]
    plan = planner.next_episode(age_band, category, topic)
    from .kids import optimizer
    var = optimizer.variant(plan["age_band"])
    ep = get_db().insert("episodes", {
        "kind": "episode", "status": "planned", "category": plan["category"], "topic": plan["topic"],
        "age_band": plan["age_band"], "language": s.get("language", "en"),
        "minutes": float(minutes or var["minutes"] or s.get("target_minutes", 12)), "variant": var,
        "why": ((why if why.startswith("Book series") else f"Book: {source['book']}") if source else plan.get("why")) or why, "source": source,
        "angle": plan.get("angle", ""),
        "art_style": art_style or s.get("art_style", "auto"), "animation": animation or s.get("animation", "code"),
        "palette": palette or s.get("palette", "auto"),
        **({"ai_budget_usd": float(ai_budget_usd)} if ai_budget_usd is not None else {}),
        "editions": {}, "progress": {"stage": "planned", "pct": 0}})
    planner.remember(plan["topic"], plan["category"], ep["id"])
    log(f"Planned: {plan['topic']} ({plan['category']}, {plan['age_band']}) — {plan.get('why')}", ep=ep["id"])
    return ep


# ---------------------------------------------------------------- write
def write(eid: str) -> dict:
    db = get_db()
    ep = db.claim("episodes", eid, ["planned", "failed", "review", "scripted", "rejected"],
                  {"status": "writing", "error": None, "progress": {"stage": "writing", "pct": 5}})
    if not ep:
        return db.get("episodes", eid)
    s = app_settings()
    prog = _progress(eid)
    try:
        lg = lambda m: log(m, ep=eid)   # noqa: E731
        if has_ai():
            from .kids import optimizer
            script = writer.write_episode(ep["category"], ep["topic"], ep["age_band"], ep["minutes"], ep.get("language", "en"),
                                          lg, source=ep.get("source"),
                                          hints=(optimizer.writer_hints() + (f" OUR ORIGINAL ANGLE for this trending "
                                                 f"topic: {ep['angle']}" if ep.get("angle") else "")).strip())
        else:
            log("No AI key yet: using the built-in template writer (add a free Gemini/Groq key in Settings for real "
                "episodes on any topic).", "warn", eid)
            # the template only knows counting: label it honestly so title/description match the content
            script = writer.template_script("numbers", "Counting with Hoppy and Friends", ep["age_band"], ep["minutes"])
            db.update("episodes", eid, {"category": "numbers", "topic": "Counting with Hoppy and Friends (demo)"})
            ep.update(category="numbers", topic="Counting with Hoppy and Friends (demo)")
        prog("writing", 40)
        review = critic.review(script, ep["age_band"])
        bar = float(s.get("quality_bar", 7.5))
        for attempt in range(int(s.get("max_revisions", 2))):
            if review["score"] >= bar or script.get("writer") != "ai":
                break
            notes = review["segment_notes"] or critic.notes_from_metrics(script, review["metrics"])
            if not notes:
                break
            log(f"Critic {review['score']}/10 < {bar}: rewriting {len(notes)} segment(s) (round {attempt + 1})", ep=eid)
            script = writer.rewrite_segments(script, notes, lg)
            review = critic.review(script, ep["age_band"])
        prog("writing", 70)
        sim, twin = similarity_to_recent(script, eid)
        if sim > float(s.get("variety_max", .32)) and script.get("writer") == "ai":
            log(f"Too similar to a recent episode ({sim:.0%} of lines overlap {twin}): rewriting for variety", "warn", eid)
            note = ("This episode repeats too many lines from a recent one. Use NEW jokes, a NEW song with new words, "
                    "new examples and new wording; keep the rituals (hello/goodbye) but say them freshly.")
            script = writer.rewrite_segments(script, {i: note for i in range(len(script["segments"]))
                                                      if script["segments"][i]["kind"] not in ("hello", "goodbye")}, lg)
            sim, twin = similarity_to_recent(script, eid)
        review["variety"] = {"overlap": round(sim, 3), "closest": twin}
        writer.short_ending(writer.cold_open(script))
        _growth_line(script, s)
        try:
            from .kids import library
            library.attach(script)
        except Exception as e:  # noqa: BLE001
            log(f"Character library not applied: {e}", "warn", eid)
        meta = metamod.build(script, {**s, "_variant": ep.get("variant") or {}})
        gate = safety.check_episode({"script": script, "meta": meta})
        status = "scripted" if gate["ok"] else "failed"
        patch = {"script": script, "critic": review, "safety": gate, "meta": meta, "status": status,
                 "progress": {"stage": status, "pct": 75}}
        if not gate["ok"]:
            blocks = [f"{i['rule']}: '{i['word']}' in {i.get('where', '')}" for i in gate["issues"] if i["level"] == "block"]
            patch["error"] = "Safety gate blocked: " + "; ".join(blocks[:4])
            log(patch["error"], "error", eid)
        else:
            log(f"Script ready: critic {review['score']}/10, ~{review['metrics']['est_minutes']} min, "
                f"{review['metrics']['questions']} questions", ep=eid)
        out = db.update("episodes", eid, patch)
        try:
            from .kids import library
            ids = library.harvest(script, eid, ep.get("source"))
            if ids:
                log(f"Characters saved to the library: {', '.join(ids)}", ep=eid)
        except Exception as e:  # noqa: BLE001
            log(f"Could not save characters to the library: {e}", "warn", eid)
        return out
    except LLMBusy as e:
        log(f"AI providers busy, will retry: {str(e)[:200]}", "warn", eid)
        return db.update("episodes", eid, {"status": "planned", "progress": {"stage": "waiting for AI", "pct": 0}})
    except Exception as e:  # noqa: BLE001
        log(f"Writing failed: {e}\n{traceback.format_exc()[-800:]}", "error", eid)
        return db.update("episodes", eid, {"status": "failed", "error": f"Writing failed: {str(e)[:300]}"})


def _growth_line(script: dict, s: dict):
    """One gentle, parent-directed subscribe line just before the final goodbye (growth_cta)."""
    if not s.get("growth_cta", True) or not script.get("segments"):
        return
    last = script["segments"][-1]
    if last["kind"] != "goodbye" or any(sc.get("_cta") for sc in last["scenes"]):
        return
    line = s.get("cta_line") or "Grown-ups, tap subscribe so we can play again soon!"
    last["scenes"].insert(max(0, len(last["scenes"]) - 1), {
        "speaker": "sunny", "text": line, "kind": "line", "emotion": "happy", "action": "wave",
        "cast": last["scenes"][-1].get("cast") or ["pip", "mimi"], "card": None, "_cta": True})


# ---------------------------------------------------------------- render
def render(eid: str) -> dict:
    db = get_db()
    ep = db.claim("episodes", eid, ["scripted", "review", "failed", "approved"],
                  {"status": "rendering", "error": None, "progress": {"stage": "rendering", "pct": 5}})
    if not ep:
        return db.get("episodes", eid)
    if not ep.get("script"):
        return db.update("episodes", eid, {"status": "planned"})
    s = app_settings()
    work = config.WORK_DIR / eid
    prog = _progress(eid)
    try:
        from .render import episode as epr
        var = ep.get("variant") or {}
        rs = {**s, "_meta": ep.get("meta") or {}, "_pace": var.get("pace") or s.get("pace"), "_thumb": var.get("thumb", "face"),
              "_style": style_for(ep, s), "_animation": ep.get("animation") or s.get("animation", "code"),
              "_ai_budget": ep.get("ai_budget_usd"), "_palette": palette_for(ep, s)}
        if s.get("ai_backgrounds"):
            from .render import aiart
            rs["_bg_images"] = aiart.prepare(ep["script"], work, rs["_style"], lambda m: log(m, ep=eid))
        out = epr.render(ep["script"], rs, work, lambda m: log(m, ep=eid), prog)
        ai_video = {"mode": "code"}
        if rs["_animation"] in ("hero", "full"):
            from .render import aivideo
            prog("AI animation", 88)
            ai_video = aivideo.enhance(ep["script"], out, rs, work, lambda m, lvl="info": log(m, lvl, eid))
        prog("uploading", 92)
        key = f"{eid}/episode-{int(time.time())}.mp4"
        video_url = storage.put(out["video"], key, "video/mp4")
        thumb_url = storage.put(out["thumb"], f"{eid}/thumb-{int(time.time())}.jpg", "image/jpeg")
        timeline = out["segments"]
        meta = dict(ep.get("meta") or metamod.build(ep["script"], s))
        meta = {**metamod.build(ep["script"], {**s, "_variant": var}, timeline),
                **{k: meta[k] for k in ("title", "tags", "thumb_text") if meta.get(k)}}
        meta["localizations"] = metamod.localize(meta, s.get("localize_languages") or []) if has_ai() else {}
        qa = run_qa(ep, out, s)
        patch = {"video_url": video_url, "thumb_url": thumb_url, "duration": round(out["duration"], 1), "timeline": timeline,
                 "song_regions": out["song_regions"], "meta": meta, "qa": qa, "engines": out["engines"],
                 "ai_video": ai_video, "rendered_style": rs["_style"], "rendered_palette": rs["_palette"],
                 "status": "review", "progress": {"stage": "review", "pct": 100}, "rendered_at": now_iso()}
        old = [u for u in (ep.get("video_url"), ep.get("thumb_url")) if u and u not in (video_url, thumb_url)]
        ep = db.update("episodes", eid, patch)
        if old:
            try:                                   # the replaced render is never used again: free its space now
                from . import janitor
                storage.remove([k for k in map(janitor.key_of, old) if k])
            except Exception as e:  # noqa: BLE001
                log(f"Old render not removed (the daily cleanup will retry): {e}", "warn", eid)
        log(f"Rendered {out['duration'] / 60:.1f} min ({'all checks passed' if qa['ok'] else 'QA issues'})", ep=eid)
        if s.get("autopilot") or s.get("full_auto"):
            from . import automation
            why = automation.gates(ep, s)
            if why:
                ep = db.update("episodes", eid, {"auto_hold": why})
                log("Auto: kept in Review — " + "; ".join(why), ep=eid)
            else:
                ep = approve(eid, None)
                log("Auto: approved (all gates passed) for the next posting slot", ep=eid)
        return ep
    except Exception as e:  # noqa: BLE001
        log(f"Render failed: {e}\n{traceback.format_exc()[-1200:]}", "error", eid)
        return db.update("episodes", eid, {"status": "failed", "error": f"Render failed: {str(e)[:300]}"})
    finally:
        shutil.rmtree(work, ignore_errors=True)
        _current.clear()


def style_for(ep: dict, s: dict) -> str:
    """The episode's look: its own choice, else the optimizer's pick (auto), else the channel default."""
    from .render.styles import STYLES
    own = ep.get("art_style")
    if own in STYLES:
        return own
    var = ep.get("variant") or {}
    if var.get("style") in STYLES:
        return var["style"]
    return s.get("art_style") if s.get("art_style") in STYLES else "classic"


def palette_for(ep: dict, s: dict) -> str:
    """The episode's colour palette: its own choice, else the channel default, else picked from category + age."""
    from .render import palette
    fixed = ep.get("palette") if ep.get("palette") in palette.PALETTES else \
        (s.get("palette") if s.get("palette") in palette.PALETTES else None)
    return palette.choose(ep.get("category"), ep.get("age_band"), fixed)


def run_qa(ep: dict, out: dict, s: dict) -> dict:
    checks = []
    dur = out["duration"] / 60
    # honest length check against the episode's own target (no free pass for template/demo scripts)
    try:
        target = float(ep.get("minutes") or s.get("target_minutes") or 12)
    except (TypeError, ValueError):
        target = 12.0
    lo, hi = target * .8, target * 1.35                  # 12 min target -> 9.6-16.2 min
    demo = (ep.get("script") or {}).get("writer") != "ai"
    checks.append({"name": "Length (demo)" if demo else f"Length {lo:.0f}-{hi:.0f} min", "ok": lo <= dur <= hi,
                   "detail": f"{dur:.1f} min (target {target:g}, ok {lo:.1f}-{hi:.1f})"})
    checks.append({"name": "Flash safety (≤3 big flashes/s)", "ok": out["flash"]["max_per_s"] <= 3,
                   "detail": f"max {out['flash']['max_per_s']}/s"})
    checks.append({"name": "Human-like voices", "ok": "espeak" not in out["engines"],
                   "detail": ", ".join(out["engines"])})
    checks.append({"name": "Resolution", "ok": out["H"] >= 720, "detail": f"{out['W']}x{out['H']} @ {out['fps']} fps"})
    sf = ep.get("safety") or {}
    checks.append({"name": "Safety gate", "ok": bool(sf.get("ok", True)),
                   "detail": f"{len(sf.get('issues', []))} note(s)"})
    cr = ep.get("critic") or {}
    checks.append({"name": "Child-psychology score", "ok": cr.get("score", 0) >= float(s.get("quality_bar", 7.5)),
                   "detail": f"{cr.get('score')}/10"})
    return {"ok": all(c["ok"] for c in checks), "checks": checks}


# ---------------------------------------------------------------- variety guard (inauthentic-content policy)
def _shingles(script: dict) -> set:
    import re as _re
    words = _re.findall(r"[a-z']+", " ".join(sc["text"].lower() for g in script.get("segments", [])
                                              if g["kind"] not in ("hello", "goodbye") for sc in g["scenes"]))
    return {" ".join(words[i:i + 4]) for i in range(max(0, len(words) - 3))}


def similarity_to_recent(script: dict, eid: str = "", n: int = 15) -> tuple[float, str]:
    """Share of this script's 4-word phrases that already appeared in one of the last n episodes.
    YouTube demonetises channels whose videos differ only superficially; this keeps every episode genuinely new."""
    mine = _shingles(script)
    if not mine:
        return 0.0, ""
    best, twin = 0.0, ""
    for e in get_db().query("episodes", limit=n + 5):
        if e["id"] == eid or not e.get("script") or e.get("kind", "episode") != "episode" or e.get("edition_of"):
            continue
        other = _shingles(e["script"])
        if other:
            sim = len(mine & other) / len(mine)
            if sim > best:
                best, twin = sim, e["id"]
    return best, twin


# ---------------------------------------------------------------- schedule + publish
def free_slots(n: int = 6) -> list[str]:
    """Next free publishing times: every post_time on every post_day (3 a day by default), in the channel's zone."""
    s = app_settings()
    tz = ZoneInfo(s.get("timezone") or "UTC")
    days = set(s.get("post_days") or range(7))
    times = s.get("post_times") or [s.get("post_time") or "07:30"]
    times = sorted(times)[: max(1, int(s.get("episodes_per_day", len(times))))]
    db = get_db()
    taken = {(e.get("publish_at") or "")[:16] for e in db.query("episodes", in_={"status": ["approved", "publishing"]}, light=True)}
    soon = datetime.now(timezone.utc).isoformat(timespec="seconds")
    taken |= {(e.get("published_at") or "")[:16] for e in db.query("episodes", eq={"status": "published"}, limit=200, light=True)
              if e.get("kind", "episode") in ("episode", "compilation") and (e.get("published_at") or "") > soon}   # uploaded, goes live later
    out, now = [], datetime.now(tz)
    for i in range(0, 120):
        base = now + timedelta(days=i)
        if base.weekday() not in days:
            continue
        for tm in times:
            hh, mm = (int(x) for x in tm.split(":"))
            slot = base.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if slot <= now + timedelta(hours=1):
                continue
            iso = slot.astimezone(timezone.utc).isoformat(timespec="seconds")
            if iso[:16] not in taken:
                out.append(iso)
            if len(out) >= n:
                return out
    return out


def slot_for(ep: dict) -> str:
    """Next free slot; bedtime episodes take the day's last posting time (closest to bedtime)."""
    slots = free_slots(9)
    if ep.get("category") == "bedtime" or "bedtime" in str((ep.get("meta") or {}).get("title", "")).lower():
        s = app_settings()
        tz = ZoneInfo(s.get("timezone") or "UTC")
        last = s.get("bedtime_post_time") or max(s.get("post_times") or ["16:00"])   # the evening slot of the main audience
        late = [x for x in slots if datetime.fromisoformat(x).astimezone(tz).strftime("%H:%M") == last]
        if late:
            return late[0]
    return slots[0]


def approve(eid: str, publish_at: str | None) -> dict:
    db = get_db()
    ep = db.get("episodes", eid)
    if not ep or not ep.get("video_url"):
        raise ValueError("Episode has no rendered video yet")
    when = publish_at or slot_for(ep)
    ep = db.update("episodes", eid, {"status": "approved", "publish_at": when})
    log(f"Approved — publishes {when}", ep=eid)
    return ep


BINGE = {   # every video also lands in one of these, so a child who finishes one gets the next on autoplay
    "episode": ("🐰 All Croakaboo Episodes | Songs, Stories & Learning for Kids",
                "Every Croakaboo cartoon in one place: songs, bedtime stories, counting, colours, animals and more "
                "for toddlers and preschoolers. Press play and let Hoppy keep the fun going!"),
    "short": ("🎵 Sing-Along Shorts for Toddlers | Nursery Rhymes & Kids Songs",
              "Short, happy sing-along clips from Croakaboo for toddlers and preschoolers."),
}


OPENING_MAX = 20.0     # seconds of greeting before the story; longer openings lost 4 in 5 viewers


def trim_opening(local: Path, timeline: list[dict], desc: str) -> tuple[Path, str, float]:
    """Safety net for the hook: if the first segment is a greeting longer than OPENING_MAX, start the video on the
    next segment (re-encoded so it begins on a clean frame) and move the description's chapters to match."""
    import re
    import subprocess
    from .kids import meta as kmeta
    if len(timeline) < 2 or timeline[0].get("kind") != "hello":
        return local, desc, 0.0
    cut = float(timeline[1]["start"])
    if cut <= OPENING_MAX:
        return local, desc, 0.0
    out = local.with_name(local.stem + "_hook.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{cut:.2f}", "-i", str(local), "-c:v", "libx264",
                    "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
                    "-movflags", "+faststart", str(out)], check=True)
    ch = kmeta.chapters([{**g, "start": g["start"] - cut, "end": g["end"] - cut} for g in timeline[1:]])
    paras = [p for p in desc.split("\n\n")]
    paras = [ch if re.match(r"^0:00 ", p) else p for p in paras] if ch else [p for p in paras if not re.match(r"^0:00 ", p)]
    return out, "\n\n".join(paras), cut


def publish(eid: str, force: bool = False) -> dict:
    db = get_db()
    s = app_settings()
    if s.get("kill_switch"):
        raise RuntimeError("Kill switch is on: nothing is published")
    ep = db.claim("episodes", eid, ["approved"] + (["review"] if force else []), {"status": "publishing"})
    if not ep:
        return db.get("episodes", eid)
    from .publish import youtube
    local = None
    try:
        meta = ep.get("meta") or {}
        local = storage.fetch(ep["video_url"])
        thumb = storage.fetch(ep["thumb_url"]) if ep.get("thumb_url") else None
        if thumb:
            thumb = thumb.rename(thumb.with_suffix(".jpg"))
        lang = ep.get("language", "en")
        if lang != s.get("language", "en") or ep.get("edition_of"):
            raise RuntimeError("The main channel is English only: dubs go to the dubbed channel (Channel page)")
        rt = ""
        from .kids import feedback
        privacy, when = s.get("youtube_privacy", "public"), None
        slot = _parse(ep.get("publish_at"))
        if privacy == "public" and slot and slot > datetime.now(timezone.utc) + timedelta(minutes=20):
            # uploaded early as a scheduled video: YouTube itself makes it public exactly at the slot
            privacy, when = "private", slot.isoformat(timespec="seconds").replace("+00:00", "Z")
        desc = meta.get("description", "") if ep.get("kind") == "short" else feedback.with_link(meta.get("description", ""), ep["id"])
        if ep.get("kind") in (None, "episode"):
            fetched = local
            local, desc, cut = trim_opening(local, ep.get("timeline") or [], desc)
            if cut:
                if str(fetched).startswith(str(config.WORK_DIR)):
                    Path(fetched).unlink(missing_ok=True)
                log(f"Opening was {cut:.0f}s: the video now starts on the story (viewers leave long greetings)", ep=eid)
        res = youtube.upload(local, meta.get("title", ep["topic"]), desc, meta.get("tags", []),
                             privacy, thumb, lang.split("-")[0], meta.get("localizations"),
                             rt, meta.get("category_id", "27"),
                             made_for_kids=bool(s.get("shorts_made_for_kids", False)) if ep.get("kind") == "short" else True,
                             synthetic=bool(s.get("ai_disclosure")), short=ep.get("kind") == "short", publish_at=when)
        if when:
            res = {**res, "privacy": "public", "scheduled_for": when}
        ep = db.update("episodes", eid, {"status": "published", "youtube": res, "error": None,
                                         "published_at": slot.isoformat(timespec="seconds") if when else now_iso()})
        log(f"Uploaded; YouTube makes it public at {when}: {res['url']}" if when else f"Published on YouTube: {res['url']}", ep=eid)
        if s.get("series_playlists", True):
            # the series playlist + one binge playlist (all episodes / all Shorts): autoplay keeps kids watching
            lists = [(meta["playlist"], f"{meta['playlist']} — every episode in order.")] \
                if meta.get("playlist") and ep.get("kind") != "short" else []
            lists.append(BINGE["short" if ep.get("kind") == "short" else "episode"])
            linked = False
            for title, about in lists:
                try:
                    pid = youtube.ensure_playlist(title, about, rt)
                    youtube.add_to_playlist(pid, res["id"], rt)
                    if not linked and ep.get("kind") != "short":      # the first list is the series: link it up top
                        youtube.update_video(res["id"], rt, description=youtube.playlist_link(desc, pid, f"More: {title}"))
                        linked = True
                except Exception as e:  # noqa: BLE001
                    log(f"Playlist add failed ({title}): {e}", "warn", eid)
        if ep.get("kind", "episode") == "episode" and s.get("shorts_from_episodes", True):
            for n in range(shorts_wanted(eid)):           # ~shorts_per_week across the week's episodes
                try:
                    make_short(eid, n)
                except Exception as e:  # noqa: BLE001
                    log(f"Short not made: {e}", "warn", eid)
                    break
        return ep
    except Exception as e:  # noqa: BLE001
        quota = "quota" in str(e).lower()        # YouTube's daily API quota: resets at midnight Pacific, keep the slot
        log(f"Publish {'waits for the YouTube API quota' if quota else 'failed'}: {str(e)[:200]}", "warn" if quota else "error", eid)
        retry = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(timespec="seconds")
        return db.update("episodes", eid, {"status": "approved", "error": f"Publish failed: {str(e)[:300]}",
                                            "publish_at": max(ep.get("publish_at") or retry, retry)})
    finally:
        if local and str(local).startswith(str(config.WORK_DIR)):
            Path(local).unlink(missing_ok=True)


PREUPLOAD_HOURS = 72      # upload this far ahead as a YouTube-scheduled video: goes live on time whatever the runners
                          # do, and its full copy leaves our 1 GB storage as soon as it is approved


def _parse(iso: str | None) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def publish_due() -> list[str]:
    s = app_settings()
    if s.get("kill_switch"):
        return []
    # daily cap per slot day (published_at holds the go-live time, so early uploads count for their own day)
    per_day: dict[str, int] = {}
    for e in get_db().query("episodes", eq={"status": "published"}, limit=100):
        d = (e.get("published_at") or "")[:10]
        per_day[d] = per_day.get(d, 0) + 1
    cap = int(s.get("max_posts_per_day", 2)) + 3                          # shorts ride along (+3)
    out = []
    ahead = (datetime.now(timezone.utc) + timedelta(hours=PREUPLOAD_HOURS)).isoformat(timespec="seconds")
    for ep in get_db().query("episodes", eq={"status": "approved"}, lte={"publish_at": ahead}, order="publish_at", desc=False):
        day = (ep.get("publish_at") or "")[:10]
        if per_day.get(day, 0) >= cap:
            if (ep.get("publish_at") or "") < datetime.now(timezone.utc).isoformat(timespec="seconds"):
                # its day filled up and the slot has passed: move it to the next free slot instead of waiting forever
                nxt = (short_slot(datetime.now(timezone.utc) + timedelta(hours=1)) if ep.get("kind") == "short"
                       else slot_for(ep))
                get_db().update("episodes", ep["id"], {"publish_at": nxt})
                log(f"Its day was full: moved to {nxt}", ep=ep["id"])
            continue
        publish(ep["id"])
        out.append(ep["id"])
        per_day[day] = per_day.get(day, 0) + 1
    if out:
        try:                                   # uploaded videos no longer need their full copy here
            from . import janitor
            janitor.cleanup()
        except Exception as e:  # noqa: BLE001
            log(f"Storage cleanup skipped: {e}", "warn")
    return out


# ---------------------------------------------------------------- growth: shorts, compilations, editions
SHORT_GAP = timedelta(minutes=60)    # no two videos go live closer than this: each gets its own first viewers


def short_slot(at: datetime, per_day: int | None = None) -> str:
    """`at`, or the first later time with no other video within SHORT_GAP and fewer than `shorts_per_day` Shorts
    that day: each still gets hours of the Shorts feed's test window to itself."""
    db = get_db()
    per_day = per_day or max(1, int(app_settings().get("shorts_per_day", 2)))
    rows = db.query("episodes", in_={"status": ["approved", "publishing"]}, limit=500)
    rows += db.query("episodes", eq={"status": "published"}, limit=200)
    used = [(_parse(e.get("publish_at") if e.get("status") != "published" else e.get("published_at")),
             e.get("kind") == "short") for e in rows]
    used = [(u, short) for u, short in used if u]
    at = at.astimezone(timezone.utc).replace(second=0, microsecond=0)
    for _ in range(24 * 60):
        if sum(1 for u, short in used if short and u.date() == at.date()) >= per_day:
            at += timedelta(days=1)
        elif any(abs(at - u) < SHORT_GAP for u, _ in used):
            at += timedelta(minutes=30)
        else:
            break
    return at.isoformat(timespec="seconds")


def _short_cuts(p: dict) -> list[tuple[float, float, bool]]:
    """(start, end, is_song) candidates for Shorts, best first: each song, then the liveliest segments.
    Cuts start ON the first beat/line (no lead-in): Shorts viewers decide in the first second."""
    out = [(r["start"], r["end"], True) for r in (p.get("song_regions") or [])]
    for g in p.get("timeline", []):
        if g["kind"] in ("movement", "game", "learn", "story", "explore"):
            if not any(a < g["end"] and g["start"] < b for a, b, _ in out):
                out.append((g["start"], g["end"], False))
    return [(s, min(e, s + 58), song) for s, e, song in out] or [(30, 85, False)]


def shorts_wanted(parent_id: str) -> int:
    """Shorts to cut from a newly published episode so the channel posts about `shorts_per_week`:
    1-4 per episode (two long episodes a week -> about a Short a day). Shorts are the channel's discovery engine."""
    week = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
    others = [e for e in get_db().query("episodes", eq={"kind": "short"}, gte={"created_at": week}, limit=50)
              if e.get("parent_id") != parent_id]
    parent = get_db().get("episodes", parent_id) or {}
    distinct = len(_short_cuts(parent)) if parent.get("timeline") or parent.get("song_regions") else 4
    return max(1, min(4, distinct, int(app_settings().get("shorts_per_week", 7)) - len(others)))   # never a repeat clip


def _short_record(p: dict, out: Path, n: int, song: bool, dur: float, source: str = "Cut from approved episode") -> dict:
    """Store a cut Short and add it as an episode row (kind short) for its parent `p`."""
    from .kids import hashtags
    from .kids.meta import plain_words
    db = get_db()
    url = storage.put(out, f"{p['id']}/short-{n}-{int(time.time())}.mp4", "video/mp4")
    m = p.get("meta") or {}
    cat = categories.get(p["category"])
    idea = (p['script'] or {}).get('title_idea') or p['topic']
    # say what the Short really is: a sing-along only when it IS the song; otherwise the topic's search phrase
    # the 3 Shorts that took off of the first 14 all ended "🎵 Sing Along! #shorts" (Nov 21 Studio report)
    tail = "🎵 Sing Along! #shorts" if song else f"| {cat['name'].split('&')[0].strip()} for Kids #shorts"
    title = plain_words(f"{idea} {tail}")[:100]
    full = int((p.get('duration') or 600) // 60)
    desc = (f"{'Sing along' if song else 'Watch'} with Hoppy and friends! The full {full}-minute episode "
            f"\"{m.get('title', idea)}\" is on our channel.\n\n{(m.get('description') or '').split(chr(10))[0]}\n\n"
            + hashtags.line(p["category"], p.get("script"), short=True))
    ep = db.insert("episodes", {
        "kind": "short", "parent_id": p["id"], "short_n": n, "status": "review", "category": p["category"], "topic": p["topic"],
        "age_band": p["age_band"], "language": p.get("language", "en"), "script": p.get("script"),
        "meta": {"title": title, "description": desc, "tags": (m.get("tags") or [])[:10] + ["shorts"],
                 "category_id": "10" if song else m.get("category_id", "27")},
        "video_url": url, "thumb_url": p.get("thumb_url"), "duration": round(dur, 1), "timeline": [],
        "safety": p.get("safety"), "critic": p.get("critic"), "editions": {},
        "qa": {"ok": True, "checks": [{"name": source, "ok": True, "detail": p["id"]}]}})
    log(f"Short cut from '{p['topic']}' ({dur:.0f}s){'' if source.startswith('Cut from approved') else ' — ' + source}", ep=ep["id"])
    return ep


def make_short(parent_id: str, n: int = 0) -> dict:
    """Cut number `n` of the episode (its song first, then its liveliest segment) as a vertical Short."""
    from .render import episode as epr
    db = get_db()
    p = db.get("episodes", parent_id)
    if not p or not p.get("video_url"):
        raise ValueError("Parent episode has no video")
    cuts = _short_cuts(p)
    start, end, song = cuts[min(n, len(cuts) - 1)]
    work = config.WORK_DIR / f"short-{parent_id}-{n}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        src = storage.fetch(p["video_url"])
        m = p.get("meta") or {}
        hook = m.get("thumb_text") or (p['script'] or {}).get('title_idea') or p['topic']
        out = epr.cut_short(src, max(0, start), end, work / "short.mp4", hook)
        ep = _short_record(p, out, n, song, end - start)
        if app_settings().get("autopilot") or p.get("status") in ("published", "approved"):
            at = max(datetime.now(timezone.utc), _parse(p.get("publish_at")) or datetime.now(timezone.utc)) \
                + timedelta(hours=26 + 24 * n)                       # one a day from the day after
            ep = db.update("episodes", ep["id"], {"status": "approved", "publish_at": short_slot(at)})
        return ep
    finally:
        shutil.rmtree(work, ignore_errors=True)


CATALOGUE_KINDS = ("song", "movement", "game", "story", "explore", "learn")   # what a catalogue Short is drawn from, best first


def catalogue_short(at: datetime, log_=None) -> dict | None:
    """A Short from an episode that is already live (its stored copy is only a 540p preview): the one segment is drawn
    again in 1080p from the script (its song first: the sing-along Shorts were the hits), cut vertical and booked at
    `at`. Most-watched episodes first; an episode gives at most one Short a week, a different segment each time
    (its earlier Shorts are counted, so no clip repeats)."""
    import copy
    from .render import episode as epr
    db = get_db()
    s = app_settings()
    since = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")   # a week between its Shorts
    recent = {e.get("parent_id") for e in db.query("episodes", eq={"kind": "short"}, gte={"created_at": since}, limit=500)}
    pool = [e for e in db.query("episodes", eq={"status": "published"}, limit=500)
            if e.get("kind", "episode") == "episode" and e.get("script") and e["id"] not in recent
            and e.get("language", "en") == s.get("language", "en")]
    pool.sort(key=lambda e: -int((e.get("stats") or {}).get("views") or 0))
    for p in pool[:6]:
        segs = [g for g in p["script"]["segments"] if g["kind"] in CATALOGUE_KINDS]
        segs.sort(key=lambda g: CATALOGUE_KINDS.index(g["kind"]))
        done = len([e for e in db.query("episodes", eq={"kind": "short"}, limit=500) if e.get("parent_id") == p["id"]])
        if not segs:
            continue
        seg = segs[done % len(segs)]
        sc = copy.deepcopy(p["script"])
        sc["segments"] = [seg]
        var = p.get("variant") or {}
        rs = {**s, "_meta": p.get("meta") or {}, "_pace": var.get("pace") or s.get("pace"), "_style": "classic",
              "_animation": "code", "_palette": p.get("rendered_palette") or palette_for(p, s)}
        work = config.WORK_DIR / f"catshort-{p['id']}"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        try:
            r = epr.render(sc, rs, work, lambda m: None)
            song = seg["kind"] == "song"
            reg = (r.get("song_regions") or [{}])[0] if song else {}
            start = float(reg.get("start", 0.0))
            end = min(float(reg.get("end", r["duration"])), start + 58, r["duration"] - 0.2)
            m = p.get("meta") or {}
            hook = m.get("thumb_text") or (p['script'] or {}).get('title_idea') or p['topic']
            out = epr.cut_short(r["video"], start, end, work / "short.mp4", hook)
            ep = _short_record(p, out, done, song, end - start, "Catalogue Short (segment drawn again in 1080p)")
            return db.update("episodes", ep["id"], {"status": "approved", "publish_at": short_slot(at, per_day=3)})
        except Exception as e:  # noqa: BLE001
            log(f"Catalogue Short from '{p['topic']}' not made: {str(e)[:150]}", "warn", p["id"])
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return None


def _reel_caption(e: dict) -> str:
    """The Reel's caption, written for the grown-up scrolling: what it is, who it's for, where the full episode is."""
    import re as _re
    m = e.get("meta") or {}
    title = _re.sub(r"\s*#\S+", "", m.get("title") or e.get("topic") or "").strip(" |")
    desc = (m.get("description") or "").split("\n")
    first = next((ln for ln in desc[2:] if ln.strip() and not ln.startswith("#")), "") if len(desc) > 2 else ""
    tags = " ".join(sorted({t for t in _re.findall(r"#\w+", m.get("description") or "") if t.lower() != "#shorts"}))
    name = app_settings().get("channel_name", "Croakaboo")
    return (f"{title} 🐸🎵\n\n{first}\n\n▶ Full episode on YouTube: {name} (link in bio)\n"
            f"Made for little ones ages 3-5 — watch together!\n\n{tags} #{name} #KidsSongs #KidsCartoon #Preschool #Reels").strip()


def instagram_reels(max_n: int = 2) -> list[str]:
    """Every main-channel Short that is live on YouTube also goes out as an Instagram Reel (at most
    `instagram_per_day` a day, newest first). The video is fetched by Instagram from its public storage link."""
    from .publish import instagram
    if not instagram.token():
        return []
    db = get_db()
    s = app_settings()
    if time.time() - float(db.get_setting("ig_refreshed_at") or 0) > 6 * 86400:   # 60-day token: renew weekly
        try:
            instagram.refresh()
            db.set_setting("ig_refreshed_at", time.time())
        except Exception as e:  # noqa: BLE001
            log(f"Instagram token not renewed: {str(e)[:150]}", "warn")
    now = datetime.now(timezone.utc)
    shorts = [e for e in db.query("episodes", eq={"kind": "short"}, limit=300)
              if e.get("status") == "published" and e.get("video_url")]
    today = now.date().isoformat()
    done_today = sum(1 for e in shorts if str(((e.get("meta") or {}).get("instagram") or {}).get("posted_at", "")).startswith(today))
    room = max(0, int(s.get("instagram_per_day", 3)) - done_today)
    due = [e for e in shorts if not (e.get("meta") or {}).get("instagram")
           and (_parse(e.get("published_at")) or now) <= now]
    due.sort(key=lambda e: e.get("published_at") or "", reverse=True)
    out = []
    for e in due[:min(max_n, room)]:
        try:
            res = instagram.post_reel(e["video_url"], _reel_caption(e))
            meta = {**(e.get("meta") or {}), "instagram": {**res, "posted_at": now.isoformat(timespec="seconds")}}
            db.update("episodes", e["id"], {"meta": meta})
            log(f"Posted as an Instagram Reel: {res.get('permalink') or res['id']}", ep=e["id"])
            out.append(e["id"])
        except Exception as ex:  # noqa: BLE001
            log(f"Instagram Reel not posted: {str(ex)[:200]}", "warn", e["id"])
            break
    return out


def daily_minimum(days: int = 3, budget_s: float = 1800) -> list[str]:
    """The main channel posts at least `daily_min_videos` (3) a day: for today and the next days, count the episodes,
    compilations and Shorts that go live; any day short of it gets catalogue Shorts (at most 3 a day in all)."""
    s = app_settings()
    want = int(s.get("daily_min_videos", 3))
    if not want:
        return []
    tz = ZoneInfo(s.get("timezone") or "UTC")
    db = get_db()
    t0, made = time.time(), []
    first = (datetime.now(tz) + timedelta(hours=1)).date()   # in a day's last hour a new Short can only go tomorrow
    for d in range(days):
        day = first + timedelta(days=d)
        rows = db.query("episodes", in_={"status": ["approved", "publishing", "published"]}, limit=500, light=True)

        def on_day(e):
            w = _parse(e.get("published_at") if e.get("status") == "published" else e.get("publish_at"))
            return w and w.astimezone(tz).date() == day and e.get("kind", "episode") in ("episode", "short", "compilation")
        have = sum(1 for e in rows if on_day(e))
        for _ in range(max(0, want - have)):
            if time.time() - t0 > budget_s:
                return made
            noon = datetime(day.year, day.month, day.day, 12, tzinfo=tz).astimezone(timezone.utc)
            at = max(noon, datetime.now(timezone.utc) + timedelta(hours=1))
            ep = catalogue_short(at)
            if not ep:
                return made
            if _parse(ep.get("publish_at")).astimezone(tz).date() != day:
                log(f"Daily minimum: {day} has {have} videos; the extra Short landed on {ep['publish_at'][:10]}", "warn")
            made.append(ep["id"])
            have += 1
        if have < want:
            log(f"Daily minimum: {day} has only {have} of {want} videos", "warn")
    return made


def make_compilation(minutes: int | None = None) -> dict:
    """Best published episodes back to back (parents leave long videos playing = watch time)."""
    from .render import episode as epr
    s = app_settings()
    target = (minutes or int(s.get("compilation_minutes", 45))) * 60
    db = get_db()
    eps = [e for e in db.query("episodes", eq={"status": "published"}, limit=200)
           if e.get("kind", "episode") == "episode" and e.get("video_url") and not e.get("archived")]
    if len(eps) < 2:
        raise ValueError("Need at least 2 published episodes for a compilation")
    eps.sort(key=lambda e: ((e.get("stats") or {}).get("avg_pct", 0), (e.get("stats") or {}).get("views", 0)), reverse=True)
    picked, total = [], 0.0
    for e in eps:
        if total >= target:
            break
        picked.append(e)
        total += e.get("duration") or 600
    work = config.WORK_DIR / f"comp-{int(time.time())}"
    work.mkdir(parents=True, exist_ok=True)
    try:
        files = [storage.fetch(e["video_url"]) for e in picked]
        out = epr.compile_videos(files, work / "compilation.mp4")
        url = storage.put(out, f"compilations/{out.parent.name}.mp4", "video/mp4")
        name = s.get("channel_name", "Croakaboo")
        rows, t = [], 0.0
        for e in picked:
            rows.append(f"{int(t) // 60}:{int(t) % 60:02d} {(e.get('meta') or {}).get('title', e['topic'])[:60]}")
            t += e.get("duration") or 600
        cats = sorted({categories.get(e["category"])["name"] for e in picked})[:3]
        title = f"{int(total // 60)} Minutes of Learning Songs & Stories for Kids | {', '.join(cats)} | {name}"[:100]
        desc = (f"{int(total // 60)} minutes of calm, happy learning with Pip, Mimi, Bo, Zuzu and Nana Owl.\n\n"
                f"👉 Grown-ups: subscribe to {name} for new episodes every week!\n\nEpisodes:\n" + "\n".join(rows))
        thumb_url = picked[0].get("thumb_url")
        ep = db.insert("episodes", {
            "kind": "compilation", "status": "review", "category": picked[0]["category"], "topic": title,
            "age_band": picked[0]["age_band"], "language": picked[0].get("language", "en"),
            "meta": {"title": title, "description": desc, "tags": ["kids songs", "learning videos for kids", "compilation",
                                                                   "toddler learning", "preschool", name],
                     "category_id": "27", "playlist": f"⭐ Long Videos | {name}"},
            "video_url": url, "thumb_url": thumb_url, "duration": round(total, 1), "parts": [e["id"] for e in picked],
            "timeline": [], "editions": {}, "safety": {"ok": True, "issues": []},
            "qa": {"ok": True, "checks": [{"name": "Built from published episodes", "ok": True, "detail": f"{len(picked)} episodes"}]}})
        log(f"Compilation ready: {len(picked)} episodes, {total / 60:.0f} min", ep=ep["id"])
        if s.get("autopilot"):
            ep = approve(ep["id"], None)
        return ep
    finally:
        shutil.rmtree(work, ignore_errors=True)


def make_edition(eid: str, lang: str) -> dict:
    """Queue a dub: the worker puts new voices on the episode's own picture and uploads it to the dubbed channel."""
    from . import dubs
    ep = get_db().get("episodes", eid)
    if not ep or not ep.get("script"):
        raise ValueError("Episode has no script")
    if not has_ai():
        raise ValueError("Dubbed editions need an AI key (translation)")
    if not dubs.token():
        raise ValueError("Connect the dubbed channel first (Channel page)")
    if ep.get("archived") or not ep.get("video_url"):
        raise ValueError("Only the small preview of this episode is left; render it again to dub it")
    if ((ep.get("editions") or {}).get(lang) or {}).get("status") == "published":
        raise ValueError("Already on the dubbed channel")
    dubs._save(eid, lang, {"status": "planned", "tries": 0, "error": None})
    log(f"{lang} dub queued", ep=eid)
    return get_db().get("episodes", eid)


# ---------------------------------------------------------------- analytics
def refresh_analytics() -> dict:
    from .publish import youtube
    db = get_db()
    pub = [e for e in db.query("episodes", eq={"status": "published"}, limit=500) if (e.get("youtube") or {}).get("id")]
    ids = [e["youtube"]["id"] for e in pub]
    if not ids:
        return {"updated": 0}
    stats = youtube.video_stats(ids)
    try:
        ret = youtube.retention(ids)
    except Exception:  # noqa: BLE001 - analytics scope may be missing
        ret = {}
    perf: dict = {}
    for e in pub:
        vid = e["youtube"]["id"]
        st = {**stats.get(vid, {}), **ret.get(vid, {})}
        if st:
            db.update("episodes", e["id"], {"stats": st})
        if e.get("kind", "episode") == "episode" and "avg_pct" in st:
            p = perf.setdefault(e["category"], {"sum": 0.0, "n": 0, "mins": 0.0})
            p["sum"] += st["avg_pct"]
            p["n"] += 1
            p["mins"] += float(st.get("views") or 0) * float(st.get("avg_s") or 0) / 60
    try:
        from . import dubs
        dubs.refresh_stats()
    except Exception as e:  # noqa: BLE001
        log(f"Dubbed channel stats not read: {str(e)[:150]}", "warn")
    db.set_setting("category_perf", {k: {"avg_pct": v["sum"] / v["n"], "n": v["n"], "mins_per_ep": round(v["mins"] / v["n"], 1)}
                                     for k, v in perf.items()})
    # reinforcement: re-score the variants, then learn which segment kinds hold children (retention curves)
    from .kids import optimizer
    learned = optimizer.learn()
    curves = {}
    recent = [e for e in db.query("episodes", eq={"status": "published"}, limit=40)
              if e.get("kind", "episode") == "episode" and (e.get("youtube") or {}).get("id") and e.get("timeline")][:20]
    for e in recent:
        try:
            curves[e["youtube"]["id"]] = youtube.retention_curve(e["youtube"]["id"])
        except Exception:  # noqa: BLE001 - needs the analytics scope; fine to skip
            break
    segs = optimizer.learn_segments(curves, recent) if curves else {}
    return {"updated": len(stats), "optimizer_episodes": learned.get("episodes"), "segments": segs}


# ---------------------------------------------------------------- the heartbeat
def process(eid: str) -> dict:
    ep = get_db().get("episodes", eid)
    if not ep:
        return {}
    if ep["status"] == "planned":
        ep = write(eid)
    if ep and ep.get("status") == "scripted":
        ep = render(eid)
    return ep


def _recover():
    """Rows stuck in an active state for 90+ min (worker died) go back one step."""
    db = get_db()
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=90)).isoformat(timespec="seconds")
    for e in db.query("episodes", in_={"status": list(ACTIVE)}, lte={"updated_at": cutoff}):
        back = {"writing": "planned", "rendering": "scripted", "publishing": "approved"}[e["status"]]
        db.update("episodes", e["id"], {"status": back})
        log(f"Recovered stuck episode ({e['status']} → {back})", "warn", e["id"])


BREAKOUT_MIN_VIEWS = 300       # a video this far ahead of the rest gets a sequel: Suggested traffic follows a series
BREAKOUT_X_MEDIAN = 5


def breakouts() -> list[dict]:
    """Published episodes with views >= max(300, 5x the channel median) that have no sequel yet, best first."""
    pub = [e for e in get_db().query("episodes", eq={"status": "published"}, limit=500)
           if e.get("kind", "episode") == "episode" and (e.get("stats") or {}).get("views") is not None]
    if len(pub) < 5:
        return []
    views = sorted(int(e["stats"]["views"]) for e in pub)
    bar = max(BREAKOUT_MIN_VIEWS, BREAKOUT_X_MEDIAN * views[len(views) // 2])
    hits = [e for e in pub if int(e["stats"]["views"]) >= bar and not e.get("sequel_id")]
    return sorted(hits, key=lambda e: -int(e["stats"]["views"]))


def _follow_breakouts(room: int) -> int:
    """Plan one sequel per breakout (at most `room`): same category, same lead and theme, a new story."""
    made = 0
    for hit in breakouts()[:room]:
        title = (hit.get("meta") or {}).get("title") or hit.get("topic")
        lesson = (hit.get("script") or {}).get("lesson") or hit.get("topic")
        ep = create(category=hit["category"], age_band=hit.get("age_band"),
                    why=f"Sequel to a breakout ({hit['stats']['views']} views): {title[:60]}")
        get_db().update("episodes", ep["id"], {
            "sequel_of": hit["id"],
            "angle": (f"SEQUEL to our most-watched video '{title}'. Children loved it: keep the same lead character, "
                      f"the same theme ({lesson}) and the same feel, but tell a NEW story with a new setting and a new "
                      "song. The title should follow the same pattern: lead character doing something + what kids learn.")})
        get_db().update("episodes", hit["id"], {"sequel_id": ep["id"]})
        made += 1
    return made


def _keep_full():
    s = app_settings()
    if not s.get("auto_generate", True):
        return
    db = get_db()
    soon = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat(timespec="seconds")
    pending = [e for e in db.query("episodes", in_={"status": ["planned", "writing", "scripted", "rendering", "review", "approved"]})
               if e.get("kind", "episode") == "episode" and e.get("language", "en") == s.get("language", "en")
               and not (e["status"] == "approved" and (e.get("publish_at") or "") > soon)]   # booked days ahead: not the buffer
    want = int(s.get("episodes_per_day", 3)) * 2 + 1          # two days of episodes in the pipe
    if not has_ai():
        want = 1                      # without an AI writer every plan is the same demo: keep just one, don't churn
    room = min(3, max(0, want - len(pending)))                 # at most 3 new plans per heartbeat
    if room:
        try:                                   # every waiting episode holds its full video: plan only what fits
            from . import janitor
            u = janitor.usage()
            if u["pct"] is not None and u["pct"] >= 100 * janitor.SOFT:
                janitor.cleanup()              # published videos are on YouTube: free their copies first
                u = janitor.usage()
            if u["pct"] is not None:
                fits = int((u["limit_mb"] * 0.9 - u["used_mb"]) // janitor.EPISODE_MB)
                if fits < room:
                    log(f"Storage {u['used_mb']:.0f} of {u['limit_mb']} MB: planning {max(0, fits)} of {room} new episodes", "warn")
                    room = max(0, fits)
        except Exception:  # noqa: BLE001
            pass
    if room and has_ai():
        room -= _follow_breakouts(room)
    if room and s.get("book_series") and has_ai():
        from .kids import series
        book_want = min(want, int(s.get("book_series_per_day", 1)) * 2)
        books = max(1, room // 2)              # the book series never takes every new slot: keep the topic mix
        for _ in range(min(books, max(0, book_want - series.pending_count(pending)))):
            try:
                series.plan_one()
                room -= 1
            except Exception as e:  # noqa: BLE001  (Gutenberg unreachable etc.: plan a normal episode instead)
                log(f"Book series: could not plan the next story ({e})", "warn")
                break
    for _ in range(room):
        create(why="Autopilot: keeping two days of episodes ready")


def _weekly_compilation():
    s = app_settings()
    if not s.get("compilation_weekly", True):
        return
    now = datetime.now(ZoneInfo(s.get("timezone") or "UTC"))
    if now.weekday() != int(s.get("compilation_weekday", 5)):
        return
    db = get_db()
    key = f"compilation_{now.date().isoformat()}"
    if db.get_setting(key):
        return
    db.set_setting(key, True)
    try:
        make_compilation()
    except ValueError as e:
        log(f"No compilation this week: {e}", "info")


def tick(render_work: bool = True, budget_s: int = 2700) -> dict:
    """One heartbeat. Safe to run from several places: every state change is an atomic claim."""
    if not _lock.acquire(blocking=False):
        return {"skipped": "busy"}
    t0 = time.time()
    out: dict = {"published": [], "processed": []}
    try:
        _recover()
        from . import automation
        out["retried"] = automation.auto_retry()
        out["published"] = publish_due()
        try:                                       # the live Shorts also go out as Instagram Reels
            out["instagram"] = instagram_reels()
        except Exception as e:  # noqa: BLE001
            out["instagram"] = f"skipped: {str(e)[:120]}"
        _keep_full()
        if render_work:
            db = get_db()
            for e in db.query("episodes", in_={"status": ["planned", "scripted"]}, order="created_at", desc=False, limit=10):
                if time.time() - t0 > budget_s:
                    break
                process(e["id"])
                out["processed"].append(e["id"])
            out["approved"] = automation.auto_approve()
            out["auto_review"] = automation.auto_review()
            out["published"] += publish_due()
            try:                                   # at least 3 videos every day on the main channel
                out["daily_min"] = daily_minimum(budget_s=max(600, min(2400, budget_s - (time.time() - t0))))
            except Exception as e:  # noqa: BLE001
                out["daily_min"] = f"skipped: {str(e)[:120]}"
            try:                                   # the dubbed channel: new voices on finished pictures
                from . import dubs
                out["dubs"] = dubs.run(max(600, min(4000, budget_s - (time.time() - t0))))
            except Exception as e:  # noqa: BLE001
                out["dubs"] = f"skipped: {str(e)[:120]}"
        db = get_db()
        day = datetime.now(timezone.utc).date().isoformat()
        if db.get_setting("analytics_day") != day:
            db.set_setting("analytics_day", day)
            try:
                out["analytics"] = refresh_analytics()
            except Exception as e:  # noqa: BLE001
                out["analytics"] = f"skipped: {str(e)[:120]}"
            try:
                from .kids import growth
                out["timezone"] = growth.tune_timezone()
            except Exception as e:  # noqa: BLE001
                out["timezone"] = f"skipped: {str(e)[:120]}"
            try:
                db.prune()
            except Exception:  # noqa: BLE001
                pass
            try:                                   # daily: what are children watching / parents searching now?
                from .kids import trends
                out["trends"] = trends.scan(lambda m: log(m)).get("ideas")
            except Exception as e:  # noqa: BLE001
                out["trends"] = f"skipped: {str(e)[:120]}"
        from .settings import secret
        if time.time() - float(db.get_setting("mfk_checked_at") or 0) > 6 * 3600 and secret("YT_REFRESH_TOKEN"):
            db.set_setting("mfk_checked_at", time.time())     # every 6 h: no long video may lose 'made for kids' (Shorts: owner's choice)
            try:
                from .publish import youtube
                shorts = {(e.get("youtube") or {}).get("id") for e in db.query("episodes", eq={"kind": "short"}, limit=500, light=True)}
                fixed = youtube.enforce_made_for_kids(skip=shorts - {None})
                if fixed:
                    log(f"Made for kids was off on {len(fixed)} video(s) on YouTube; switched back on: {', '.join(fixed)}", level="warn")
                if secret("YT_DUB_REFRESH_TOKEN"):
                    fixed += youtube.enforce_made_for_kids(secret("YT_DUB_REFRESH_TOKEN"))
                out["made_for_kids"] = fixed
            except Exception as e:  # noqa: BLE001
                out["made_for_kids"] = f"skipped: {str(e)[:120]}"
            try:                                   # one public copy per episode: old copies stay private, unscheduled
                from .publish import youtube
                keep = {(e.get("youtube") or {}).get("id"): (e.get("meta") or {}).get("title") or e.get("topic") or ""
                        for e in db.query("episodes", in_={"status": ["published"]}, limit=500)
                        if e.get("kind", "episode") in (None, "episode", "compilation") and (e.get("youtube") or {}).get("id")}
                hid = youtube.hide_old_copies(keep)
                for v in hid:
                    log(f"Old copy of '{v['title'][:60]}' ({v['id']}) was {'scheduled to go public' if v['scheduled'] else v['was']} "
                        "next to the current episode; set to Private so the channel has it once", level="warn")
                out["old_copies"] = [v["id"] for v in hid]
                stuck = youtube.stuck_uploads(older_than_h=12)      # an upload YouTube never finished never goes public
                for v in stuck:
                    ours = v["id"] in keep
                    log(f"'{v['title'][:60]}' ({v['id']}) is stuck on YouTube ('Processing will begin shortly' since "
                        f"{v['uploaded'][:16]}): {'it will not go public; upload it again' if ours else 'an unfinished upload'}",
                        level="error" if ours else "warn")
                out["stuck_uploads"] = [v["id"] for v in stuck]
            except Exception as e:  # noqa: BLE001
                out["old_copies"] = f"skipped: {str(e)[:120]}"
        try:                                       # every heartbeat: clean at 85%+, deep clean every 3 days
            from . import janitor
            out["storage"] = janitor.maintain()
        except Exception as e:  # noqa: BLE001
            out["storage"] = f"skipped: {str(e)[:120]}"
        if render_work:
            _weekly_compilation()
        return out
    finally:
        _lock.release()


def current() -> dict:
    return dict(_current)


def overview_warnings() -> list[str]:
    s = app_settings()
    w = []
    if not has_ai():
        w.append("No AI key: episodes use the built-in template. Add a free Gemini or Groq key in Settings → Keys.")
    if not (secret("YT_CLIENT_ID") and secret("YT_REFRESH_TOKEN")):
        w.append("YouTube is not connected yet (Channel → Connect YouTube).")
    if s.get("kill_switch"):
        w.append("Kill switch is ON — nothing will be published.")
    if not s.get("made_for_kids", True):
        w.append("made_for_kids is off — content for children must be declared made for kids (COPPA).")
    if config.IS_PROD and not config.SUPABASE_URL:
        w.append("Production without Supabase: videos are stored on local disk.")
    return w
