"""The dubbed channel: one picture, many languages.

The main channel is English only. Each finished English episode is dubbed into every language in
Settings → editions and uploaded to a second YouTube channel (Channel page → Connect dubbed channel). Nothing is drawn
again: the episode's own picture is reused, only the voices are new, fitted line by line into the original's timing.
The state lives on the English episode: editions[lang] = {status, youtube, publish_at, error, tries}.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import time
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config, storage
from .db import get_db
from .kids import google_translate, languages, meta as metamod, safety
from .settings import app_settings, secret

TOKEN = "YT_DUB_REFRESH_TOKEN"
LEAD_DAYS = 3          # an approved episode is dubbed this many days before it goes live in English
MAX_TRIES = 3
LIMIT_PAUSE_H = 24     # YouTube's daily upload cap for the channel was hit: no dubbing until it resets
SHORTEN_ROUNDS = 2     # tries at saying the too-long lines shorter before the dub counts as failed
TIGHT_MAX = .12        # more lines than this that don't fit their time: the dub is not good enough to publish
BACKLOG_LANGS = ("pt", "id", "hi", "es")   # by views 2-28 Nov: Brazil 3.1K, Indonesia 1.7K, India 0.9K, Mexico 0.4K
BACKLOG_MIN_S = 2400   # a backlog episode needs a fresh 1080p picture (~20 min) + its dubs: start one only with this much time


def token() -> str:
    return secret(TOKEN)


def _turn(ep: dict, s: dict) -> list[str]:
    """The languages this episode is dubbed into: `dub_focus` (the language that finds viewers) plus ONE other, in turn
    from episode to episode. A language the episode already has counts as its turn. No focus set: every language."""
    langs, focus = list(s.get("editions") or []), s.get("dub_focus")
    if not focus or focus not in langs:
        return langs
    rest = [lg for lg in langs if lg != focus]
    have = any(((ep.get("editions") or {}).get(lg) or {}).get("status") == "published" for lg in rest)
    return [focus] + ([rest[zlib.crc32(str(ep.get("id")).encode()) % len(rest)]] if rest and not have else [])


def day_language(day, s: dict) -> str | None:
    """The one language the dubbed channel posts on this date (`dub_days`, Monday first); None = any."""
    days = s.get("dub_days") or []
    return days[day.weekday()] if len(days) == 7 else None


def wanted(ep: dict, s: dict | None = None) -> list[str]:
    """Languages this episode still has to be dubbed into."""
    if ep.get("kind", "episode") not in (None, "episode") or ep.get("language", "en") != "en" or ep.get("edition_of"):
        return []
    s = s or app_settings()
    eds = ep.get("editions") or {}
    langs = _turn(ep, s) + [lg for lg, e in eds.items() if e.get("status") == "planned"]
    out = []
    for lg in dict.fromkeys(langs):
        e = eds.get(lg) or {}
        if lg == "en" or lg not in languages.LANGS or e.get("status") == "published" or int(e.get("tries") or 0) >= MAX_TRIES:
            continue
        out.append(lg)
    return out


def keep_picture(ep: dict) -> bool:
    """The full-quality picture is still needed (the cleanup must not shrink it yet): until 10 days after it was drawn or
    4 days after the episode goes live, whichever is later (dubs start LEAD_DAYS before that day)."""
    if not token() or ep.get("archived") or not wanted(ep):
        return False
    at, live, now = _parse(ep.get("rendered_at")), live_at(ep), datetime.now(timezone.utc)
    return bool(at and (now - at < timedelta(days=10) or (live and now - live < timedelta(days=4))))


def stranded(rows: list[dict] | None = None) -> list[dict]:
    """Episodes with dubs still waiting whose full picture is already gone: due() can't use them any more, so their
    picture has to be drawn again. Soonest live first."""
    rows = rows if rows is not None else get_db().query("episodes", eq={"status": "published"}, limit=500)
    out = [e for e in rows if e.get("archived") and e.get("script") and e.get("timeline") and waiting_langs(e)]
    return sorted(out, key=lambda e: str(live_at(e)))


def waiting_langs(ep: dict) -> list[str]:
    return [lg for lg, ed in (ep.get("editions") or {}).items() if isinstance(ed, dict) and ed.get("status") == "planned"
            and lg in languages.LANGS and int(ed.get("tries") or 0) < MAX_TRIES]



class VoiceBusy(RuntimeError):
    """The online voice service refused some lines (the robot voice was used): try again in a later run."""


VOICE_WAITS = 3        # runs a dub may wait for the voice service before it counts as a failed try


def _parse(v) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def live_at(ep: dict) -> datetime | None:
    return _parse(ep.get("published_at") if ep.get("status") == "published" else ep.get("publish_at"))


# ---------------------------------------------------------------- voices on the existing picture
def line_times(ep: dict, work: Path, rs: dict) -> dict:
    """When every line starts and ends in the finished picture. Older renders didn't store it: the English voices are
    recorded once more and each segment is scaled onto its stored start and end (they differ by ~0.2%)."""
    from .render import audio
    tl, script = ep.get("timeline") or [], ep["script"]
    if len(tl) != len(script["segments"]):
        raise ValueError("The script changed after the render: render the episode again before dubbing it")
    if all(len(g.get("lines") or []) == len(seg["scenes"]) for g, seg in zip(tl, script["segments"])):
        return {"segs": [g["start"] for g in tl], "lines": [g["lines"] for g in tl]}
    snd = audio.build(script, {**rs, "human_voices": False}, work / "en.wav", config.RENDER_FPS, lambda m: None)
    lines = []
    for g, h in zip(tl, snd["segments"]):
        k = (g["end"] - g["start"]) / max(.1, h["end"] - h["start"])
        at = lambda x: round(g["start"] + (x - h["start"]) * k, 3)   # noqa: E731
        lines.append([[at(a), at(b), at(c), [at(r) for r in rv]] for a, b, c, rv in h["lines"]])
    return {"segs": [g["start"] for g in tl], "lines": lines}


def render(ep: dict, lang: str, picture: Path, work: Path, log=print, backup: bool = False) -> tuple[Path, dict]:
    """The dubbed video: the episode's picture (copied, not redrawn) with a new soundtrack. Returns (file, script)."""
    from .pipeline import palette_for
    from .render import audio
    s = app_settings()
    var = ep.get("variant") or {}
    rs = {**s, "_pace": var.get("pace") or s.get("pace"), "_palette": palette_for(ep, s)}
    times = line_times(ep, work, rs)
    rs["voice_rate"] = s.get("dub_voice_rate", "+0%")   # dub voices a touch brisker than the English (-4%): wordier languages fit
    secs = [[round(max(r[1] - r[0], .8), 1) for r in g] for g in times["lines"]]
    script = metamod.translate_script(ep["script"], lang, secs, **({"backup": True} if backup else {}))
    gate = safety.check_episode({"script": script, "meta": {}})
    if not gate["ok"]:
        raise ValueError("Safety gate blocked the translation: " + "; ".join(
            f"{i['rule']}: {i['word']}" for i in gate["issues"] if i["level"] == "block")[:200])
    wav = work / f"{lang}.wav"
    snd = audio.build(script, {**rs, "_dub": times}, wav, config.RENDER_FPS, log)
    if "espeak" in snd["engines"]:
        raise VoiceBusy(f"No natural {languages.name(lang)} voice was available")
    n = sum(len(g["scenes"]) for g in script["segments"])
    for rnd in range(SHORTEN_ROUNDS):                   # too many lines don't fit: say just those shorter, voice again
        if len(snd["tight"]) <= TIGHT_MAX * n:
            break
        over = snd.get("over") or {}
        at = [(si, ci) for si, g in enumerate(script["segments"]) for ci, sc in enumerate(g["scenes"]) if sc["text"][:60] in over]
        keep = [max(.45, min(.85, audio.DUB_MAX_TEMPO / over[script["segments"][si]["scenes"][ci]["text"][:60]] * (.9 - .1 * rnd)))
                for si, ci in at]
        short = metamod.shorten_lines([script["segments"][si]["scenes"][ci]["text"] for si, ci in at],
                                      [secs[si][ci] for si, ci in at], lang, keep)
        for (si, ci), t in zip(at, short):
            script["segments"][si]["scenes"][ci]["text"] = t
        gate = safety.check_episode({"script": script, "meta": {}})
        if not gate["ok"]:
            raise ValueError("Safety gate blocked the shortened lines")
        log(f"{languages.name(lang)} dub: {len(at)} lines were too long for the picture; said shorter (round {rnd + 1}), "
            "voicing again")
        snd = audio.build(script, {**rs, "_dub": times}, wav, config.RENDER_FPS, log)
    if len(snd["tight"]) > TIGHT_MAX * n:
        raise RuntimeError(f"{len(snd['tight'])} of {n} dubbed lines are too long for the picture")
    out = work / f"{lang}.mp4"
    subprocess.run([config.FFMPEG, "-y", "-v", "error", "-i", str(picture), "-i", str(wav), "-map", "0:v", "-map", "1:a",
                    "-c:v", "copy", "-af", "loudnorm=I=-15:TP=-1.5:LRA=11,apad", "-ar", "48000", "-ac", "2", "-c:a", "aac",
                    "-b:a", "160k", "-movflags", "+faststart", "-shortest", str(out)], check=True)
    wav.unlink(missing_ok=True)
    return out, script


# ---------------------------------------------------------------- words around the video
def dub_meta(ep: dict, lang: str, script: dict | None = None, backup: bool = False) -> dict:
    """Title, description (with the chapters named in the dub's language) and tags for the dubbed channel."""
    m = ep.get("meta") or {}
    loc = (m.get("localizations") or {}).get(lang) or metamod.localize(m, [lang]).get(lang) or {}
    if not loc.get("title") and backup and google_translate.ready():
        title, text = google_translate.translate([m["title"], (m.get("description") or "")[:2500]], lang)
        loc = {"title": title, "description": text}
    if not loc.get("title"):
        from .llm.router import LLMBusy
        raise LLMBusy(f"Title not translated into {languages.name(lang)} (AI busy)")
    native = languages.LANGS[lang][1]
    name = channel_name()
    main = app_settings().get("channel_name", "Croakaboo")
    rebrand = lambda t: re.sub(r"Hoppy ?Hop ?Hop(?: World)?", main, t or "")   # noqa: E731  (translations saved before the rename)
    loc = {**loc, "title": rebrand(loc["title"]), "description": rebrand(loc.get("description"))}
    desc = re.sub(r"\S*youtube\.com/@\S+", "", loc.get("description") or "").replace("👉 \n", "\n").strip()
    if name != main:                                        # 'subscribe to …' means this channel, not the English one
        desc = re.sub(rf"{re.escape(main)}(?! World)", name, desc, count=1)
    if script and len(ep.get("timeline") or []) == len(script["segments"]):
        ch = metamod.chapters([{**g, "title": seg["title"]} for g, seg in zip(ep["timeline"], script["segments"])])
        desc = re.sub(r"(?m)^\d+:\d\d .*(?:\n\d+:\d\d .*)+", lambda _: ch, desc, count=1) if ch else desc
    tags = [f"{native} cartoon", f"{languages.name(lang)} cartoon for kids", f"{languages.name(lang)} kids songs",
            f"{languages.name(lang)} stories for kids"] + list(m.get("tags") or [])
    return {"title": loc["title"][:100], "description": desc, "tags": tags, "playlist": f"{native} · {name}"}


def channel_name() -> str:
    """The dubbed channel's own name (from YouTube, cached by status()); the English name + ' World' until then."""
    db = get_db()
    ch = db.get_setting("dub_channel_cache") or {}
    if token() and time.time() - float(ch.get("t") or 0) > 6 * 3600:     # renamed on YouTube? read it again
        try:
            from .publish import youtube
            ch = {**youtube.channel_info(token()), "t": time.time()}
            db.set_setting("dub_channel_cache", ch)
        except Exception:  # noqa: BLE001
            pass
    want = f"{app_settings().get('channel_name', 'Croakaboo')} World"
    return want if want.split()[0] not in (ch.get("title") or "") else (ch.get("title") or want)   # after a rebrand: the new name


def thumb(ep: dict, lang: str, out: Path) -> Path:
    """The episode's thumbnail without English words (the fonts can't draw every script; faces work everywhere)."""
    from .pipeline import palette_for
    from .render import episode as epr
    m = ep.get("meta") or {}
    var = ep.get("variant") or {}
    return epr.thumbnail(ep["script"], {**app_settings(), "_meta": m, "_thumb": var.get("thumb", "face"), "_style": "classic",
                                        "_palette": palette_for(ep, app_settings()), "_no_words": True}, out)


# ---------------------------------------------------------------- schedule
def next_slot(rows: list[dict], after: datetime, booked: set | None = None, lang: str = "") -> str:
    """The dubbed channel's next free time (dub_times, on a day that posts `lang`), never before the English episode.
    `booked`: extra times (ISO, to the minute) to treat as taken."""
    s = app_settings()
    tz = ZoneInfo(s.get("timezone") or "UTC")
    taken = {str((e or {}).get("publish_at"))[:16] for r in rows for e in (r.get("editions") or {}).values() if isinstance(e, dict)} | \
        {str(((e or {}).get("short") or {}).get("publish_at"))[:16] for r in rows for e in (r.get("editions") or {}).values()
         if isinstance(e, dict)} | set(booked or ())
    start = max(after, datetime.now(timezone.utc)) + timedelta(hours=1)
    for d in range(400):
        one = day_language((start.astimezone(tz) + timedelta(days=d)).date(), s)
        if lang and one and one != lang and lang in s["dub_days"]:
            continue
        for tm in sorted(s.get("dub_times") or ["09:00", "17:00"]):
            hh, mm = (int(x) for x in tm.split(":"))
            t = (start.astimezone(tz) + timedelta(days=d)).replace(hour=hh, minute=mm, second=0, microsecond=0).astimezone(timezone.utc)
            iso = t.isoformat(timespec="seconds")
            if t > start and iso[:16] not in taken:
                return iso
    raise RuntimeError("No free time on the dubbed channel")


# ---------------------------------------------------------------- one language a day for what is already uploaded
MOVES_A_DAY = 60       # 50 quota units each, of the 10,000 both channels share


def _planned_times() -> set[str]:
    return {str(x["to"])[:16] for x in (get_db().get_setting("dub_plan") or {}).get("moves", []) if x.get("to")}


def plan_schedule(rows: list[dict], s: dict, now: datetime | None = None) -> list[dict]:
    """The changes that put the uploads still waiting on YouTube on their language's days, soonest first:
    {episode, lang, kind, id, from, to}. Each language keeps its own order; a dub never goes out before its English
    episode. With `dub_shorts` off a waiting Short loses its date (`to` None) and stays private."""
    now = now or datetime.now(timezone.utc)
    tz, soon = ZoneInfo(s.get("timezone") or "UTC"), now + timedelta(hours=3)
    dubs_, moves = [], []
    for e in rows:
        for lg, ed in (e.get("editions") or {}).items():
            if not isinstance(ed, dict):
                continue
            for kind, x in (("dub", ed), ("short", ed.get("short") or {})):
                at, vid = _parse(x.get("publish_at")), (x.get("youtube") or {}).get("id")
                if x.get("status") != "published" or not vid or not at or at <= soon:
                    continue
                it = {"episode": e["id"], "lang": lg, "kind": kind, "id": vid, "from": x["publish_at"]}
                if kind == "short" and not s.get("dub_shorts", True):
                    moves.append({**it, "to": None})
                else:
                    dubs_.append({**it, "after": live_at(e)})
    ok = lambda it: day_language(_parse(it["from"]).astimezone(tz).date(), s) in (None, it["lang"]) \
        and _parse(it["from"]).astimezone(tz).strftime("%H:%M") in (s.get("dub_times") or [])          # noqa: E731
    if not all(ok(it) for it in dubs_):
        taken: set[str] = set()
        for it in sorted(dubs_, key=lambda i: _parse(i["from"])):
            after = max(soon, it["after"] or soon)
            to = next_slot([], after - timedelta(hours=1), taken, lang=it["lang"])
            taken.add(to[:16])
            if to[:16] != _parse(it["from"]).isoformat()[:16]:
                moves.append({k: v for k, v in it.items() if k != "after"} | {"to": to})
    return sorted(moves, key=lambda m: _parse(m["from"]))


def tidy_schedule(log=print, limit: int = MOVES_A_DAY) -> int:
    """Carry out plan_schedule() on YouTube, at most `limit` changes a day (quota). The plan is kept between runs."""
    from .publish import youtube
    db, s = get_db(), app_settings()
    if not token():
        return 0
    plan = db.get_setting("dub_plan") or {}
    if not plan.get("moves"):
        rows = db.query("episodes", in_={"status": ["approved", "published"]}, limit=1000, light=True)
        plan = {"moves": plan_schedule(rows, s)}
        if not plan["moves"]:
            return 0
        log(f"Dubbed channel: {len(plan['moves'])} waiting uploads change to one language a day, {limit} a day")
    today = datetime.now(timezone.utc).date().isoformat()
    used = int(plan.get("used") or 0) if plan.get("day") == today else 0
    moves, done = list(plan["moves"]), 0
    try:
        while moves and used < limit:
            m = moves[0]
            ed = ((db.get("episodes", m["episode"]) or {}).get("editions") or {}).get(m["lang"]) or {}
            x = ed if m["kind"] == "dub" else (ed.get("short") or {})
            gone = _parse(m["from"]) <= datetime.now(timezone.utc) + timedelta(minutes=20)        # public by now: leave it
            late = m["to"] and _parse(m["to"]) <= datetime.now(timezone.utc) + timedelta(minutes=20)
            if (x.get("youtube") or {}).get("id") == m["id"] and x.get("publish_at") == m["from"] and not gone and not late:
                if m["to"]:
                    youtube.update_video(m["id"], token(), publish_at=m["to"].replace("+00:00", "Z"))
                    _save(m["episode"], m["lang"], {"publish_at": m["to"], "published_at": m["to"]} if m["kind"] == "dub"
                          else {"short": {**x, "publish_at": m["to"]}})
                else:
                    youtube.update_video(m["id"], token(), privacy="private")
                    _save(m["episode"], m["lang"], {"short": {**x, "status": "parked", "publish_at": None, "was": m["from"]}})
                used += 1
                done += 1
            moves.pop(0)
            db.set_setting("dub_plan", {"moves": moves, "day": today, "used": used})
    except Exception as e:  # noqa: BLE001  (quota or sign-in: the rest waits for the next run)
        log(f"Dubbed channel schedule: {len(moves)} changes wait for the next run ({str(e)[:140]})")
    if done:
        log(f"Dubbed channel: {done} waiting uploads rescheduled (one language a day), {len(moves)} to go")
    return done


def _save(eid: str, lang: str, patch: dict) -> dict:
    db = get_db()
    eds = dict(db.get("episodes", eid).get("editions") or {})
    eds[lang] = {**(eds.get(lang) or {}), **patch}
    db.update("episodes", eid, {"editions": eds})
    return eds[lang]


def make(eid: str, lang: str, picture: Path | None = None, log=print, base: dict | None = None, short: bool = True,
         backup: bool = False) -> dict:
    """Dub one episode into one language and upload it, scheduled, to the dubbed channel.
    base: script + timeline of a picture rendered again for dubbing (backlog), used instead of the stored ones.
    backup: let Google Translate do what the AI can't right now."""
    from .publish import youtube
    db = get_db()
    ep = {**db.get("episodes", eid), **(base or {})}
    tries = int(((ep.get("editions") or {}).get(lang) or {}).get("tries") or 0) + 1
    _save(eid, lang, {"status": "rendering", "tries": tries, "error": None, "started": time.time()})
    work = config.WORK_DIR / f"dub-{eid}-{lang}"
    work.mkdir(parents=True, exist_ok=True)
    own = None
    try:
        if not token():
            raise RuntimeError("The dubbed channel is not connected")
        if picture is None:
            picture = own = storage.fetch(ep["video_url"])
        if _height(picture) < 720:
            raise RuntimeError("Only the small preview of this episode is left; render it again to dub it")
        video, script = render(ep, lang, picture, work, log, **({"backup": True} if backup else {}))
        meta = dub_meta(ep, lang, script, **({"backup": True} if backup else {}))
        th = thumb(ep, lang, work / "thumb.jpg")
        rows = db.query("episodes", in_={"status": ["approved", "published"]}, limit=500, light=True)
        when = next_slot(rows, live_at(ep) or datetime.now(timezone.utc), _planned_times(), lang=lang)
        res = youtube.upload(video, meta["title"], meta["description"], meta["tags"], "private", th, lang, None, token(),
                             (ep.get("meta") or {}).get("category_id", "27"), made_for_kids=True,
                             synthetic=bool(app_settings().get("ai_disclosure")), publish_at=when.replace("+00:00", "Z"))
        ed = _save(eid, lang, {"status": "published", "youtube": res, "publish_at": when, "published_at": when, "error": None,
                               "voice_waits": 0,
                               "title": meta["title"]})
        log(f"{languages.name(lang)} dub uploaded to the dubbed channel, public at {when}: {res['url']}")
        try:
            youtube.add_to_playlist(youtube.ensure_playlist(meta["playlist"], meta["playlist"], token()), res["id"], token())
        except Exception as e:  # noqa: BLE001  (a playlist is a bonus)
            log(f"Dub playlist: {str(e)[:120]}")
        try:                                                    # its Short goes out later, after the dub
            if short:
                ed = make_short({**get_db().get("episodes", eid), **(base or {})}, lang, video, script, work, log) or ed
        except Exception as e:  # noqa: BLE001  (a Short is a bonus: the dub itself is out)
            log(f"{languages.name(lang)} dub Short not cut: {str(e)[:200]}")
        return ed
    except Exception as e:  # noqa: BLE001
        if "exceeded the number of videos" in str(e) or "quota" in str(e).lower():   # YouTube's caps, not this dub's fault
            until = quota_reset() if "quota" in str(e).lower() else time.time() + LIMIT_PAUSE_H * 3600
            get_db().set_setting("dub_paused_until", until)
            log(f"{languages.name(lang)} dub waits: YouTube's daily upload limit for the dubbed channel was reached; "
                f"dubbing resumes in {LIMIT_PAUSE_H} h")
            return _save(eid, lang, {"status": "planned", "tries": tries - 1, "error": "Waiting: the dubbed channel's daily upload limit"})
        if "token refresh failed" in str(e) or "invalid_grant" in str(e):     # the channel's sign-in, not this dub
            log(f"{languages.name(lang)} dub waits: the dubbed channel's YouTube sign-in expired; reconnect it on the "
                "Channel page and the dub goes up in the next run")
            return _save(eid, lang, {"status": "planned", "tries": tries - 1,
                                     "error": "Waiting: reconnect the dubbed channel (YouTube sign-in expired)"})
        if isinstance(e, VoiceBusy):
            ed0 = (get_db().get("episodes", eid).get("editions") or {}).get(lang) or {}
            waits = int(ed0.get("voice_waits") or 0) + 1
            if waits <= VOICE_WAITS:
                log(f"{languages.name(lang)} dub waits: the online voice service refused some lines; "
                    f"tried again in the next run ({waits} of {VOICE_WAITS})")
                return _save(eid, lang, {"status": "planned", "tries": tries - 1, "voice_waits": waits,
                                         "error": "Waiting: the voice service was busy"})
        from .llm.router import LLMBusy
        if isinstance(e, LLMBusy) or "Daily AI call budget" in str(e) or "rate-limited" in str(e):
            log(f"{languages.name(lang)} dub waits: the AI translator is busy or today's AI budget is used; it is tried again later")
            return _save(eid, lang, {"status": "planned", "tries": tries - 1, "error": "Waiting: the AI translator (busy or today's budget used)"})
        log(f"{languages.name(lang)} dub failed (try {tries} of {MAX_TRIES}): {str(e)[:250]}")
        return _save(eid, lang, {"status": "failed" if tries >= MAX_TRIES else "planned", "error": str(e)[:250]})
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if own and str(own).startswith(str(config.WORK_DIR)):
            Path(own).unlink(missing_ok=True)


def _height(p: Path) -> int:
    r = subprocess.run([config.FFMPEG, "-hide_banner", "-i", str(p)], capture_output=True, text=True)
    m = re.search(r"Video:.*?, \d{2,5}x(\d{2,5})", r.stderr)
    return int(m.group(1)) if m else 0


def quota_reset() -> float:
    """When YouTube's daily API quota comes back: midnight Pacific time (+5 min)."""
    now = datetime.now(ZoneInfo("America/Los_Angeles"))
    return (now + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0).timestamp()


def paused() -> bool:
    """True while the dubbed channel waits for YouTube's daily upload limit to reset."""
    return time.time() < float(get_db().get_setting("dub_paused_until") or 0)


def due() -> list[tuple[str, str]]:
    """(episode, language) pairs to dub now: English episodes live, or going live within LEAD_DAYS, picture still here."""
    if not token():
        return []
    s = app_settings()
    soon = datetime.now(timezone.utc) + timedelta(days=LEAD_DAYS)
    rows = get_db().query("episodes", in_={"status": ["approved", "published"]}, limit=200, light=True)
    ready = [e for e in rows if e.get("video_url") and not e.get("archived") and wanted(e, s)
             and (live_at(e) or soon + timedelta(days=1)) <= soon]
    ready.sort(key=lambda e: str(live_at(e)))
    out = []
    for e in ready:
        for lg in wanted(e, s):
            ed = (e.get("editions") or {}).get(lg) or {}
            if ed.get("status") == "rendering" and time.time() - float(ed.get("started") or 0) < 3 * 3600:
                continue                                   # another worker is on it
            out.append((e["id"], lg))
    return out


def clear_stuck(log=print) -> list[str]:
    """Delete the dubbed channel's stuck uploads: when YouTube turns an upload away for the daily limit it can still
    leave a private stub ('Processing will begin shortly') that never processes and isn't linked to any dub.
    Only stubs older than 6 h that no dub or Short points to are removed; the dub itself stays queued and goes up
    again. Checked at most every 6 h."""
    from .publish import youtube
    db = get_db()
    if not token() or time.time() - float(db.get_setting("dub_stuck_checked") or 0) < 6 * 3600:
        return []
    db.set_setting("dub_stuck_checked", time.time())
    gone, known = [], set()
    try:
        for e in db.query("episodes", in_={"status": ["approved", "published"]}, limit=500, light=True):
            for ed in (e.get("editions") or {}).values():
                if isinstance(ed, dict):
                    known |= {(ed.get("youtube") or {}).get("id"), ((ed.get("short") or {}).get("youtube") or {}).get("id")}
        for v in youtube.stuck_uploads(token()):
            if v["id"] in known:
                continue
            youtube.delete(v["id"], token())
            gone.append(v["id"])
            log(f"Removed a stuck upload on the dubbed channel ({v['title'][:60]}): YouTube never processed it; "
                "its dub stays queued and goes up again")
    except Exception as e:  # noqa: BLE001
        log(f"Dubbed channel stuck-upload check: {str(e)[:160]}")
    return gone


def backlog_queue(rows: list[dict] | None = None, s: dict | None = None) -> list[dict]:
    """Published episodes that are only kept as a 540p preview and still miss dubs, in the order they get dubbed:
    episodes already partly dubbed first (finish what was started), then the most-watched in English."""
    s = s or app_settings()
    rows = rows if rows is not None else get_db().query("episodes", eq={"status": "published"}, limit=500)
    out = [e for e in rows if e.get("archived") and e.get("script") and e.get("timeline") and wanted(e, s)]
    started = lambda e: any((x or {}).get("status") == "published" for x in (e.get("editions") or {}).values() if isinstance(x, dict))  # noqa: E731
    out.sort(key=lambda e: (not started(e), -int((e.get("stats") or {}).get("views") or 0), str(live_at(e))))
    return out


BACKLOG_AI = 120       # AI calls that must be left today before a backlog episode starts (the English channel keeps its share)


def ai_room() -> int:
    """AI calls left today (the app's daily budget), 0 while every provider is cooling down."""
    from datetime import date
    from .llm import router
    if router.busy_until() > time.time():
        return 0
    cap = int(app_settings().get("llm_daily_budget", 300) or 0)
    if cap <= 0:
        return 10 ** 6
    return cap - int(get_db().get_setting(f"llm_usage_{date.today().isoformat()}", 0) or 0)


def _order(langs: list[str]) -> list[str]:
    return sorted(langs, key=lambda lg: BACKLOG_LANGS.index(lg) if lg in BACKLOG_LANGS else len(BACKLOG_LANGS))


def backlog(budget_s: float, log=print, lang: str | None = None, queue: list[dict] | None = None) -> list[str]:
    """One older episode per run: its stored copy is only a 540p preview, so the picture is drawn again in 1080p from
    the stored script (the long greeting left out, the new first seconds), every missing language is dubbed from it,
    then the picture is deleted. Nothing is stored. With `lang` only that language is dubbed (the day that needs it)."""
    import copy
    from .kids import writer
    from .pipeline import palette_for
    from .render import episode as epr
    if not token() or paused() or budget_s < BACKLOG_MIN_S or ai_room() < BACKLOG_AI:
        return []
    db = get_db()
    claim = db.get_setting("dub_backlog_claim") or {}
    busy = claim.get("episode") if float(claim.get("until") or 0) > time.time() else None   # another worker has it
    if queue is not None:                                          # dubs left waiting when their picture was deleted
        q = queue
    elif lang:                                                     # whatever the episode's turn was, this day needs `lang`
        q = backlog_queue(s={**app_settings(), "dub_focus": "", "editions": [lang]})
        q = [e for e in q if lang in wanted(e, {"editions": [lang]})]
    else:
        q = backlog_queue()
    q = [e for e in q if e["id"] != busy]
    if not q:
        return []
    ep, t0, s, done = q[0], time.time(), app_settings(), []
    db.set_setting("dub_backlog_claim", {"episode": ep["id"], "until": time.time() + budget_s + 600})
    sc = copy.deepcopy(ep["script"])
    segs = [g for g in sc["segments"] if g["kind"] != "hello"] or sc["segments"]
    first = segs[0]["scenes"]
    while len(first) > 3 and writer.SLOW_START.search(first[0]["text"]):
        first.pop(0)
    sc["segments"] = segs
    writer.short_ending(sc)                                    # the dub ends ~15 s after its story too
    var = ep.get("variant") or {}
    rs = {**s, "_meta": ep.get("meta") or {}, "_pace": var.get("pace") or s.get("pace"), "_thumb": var.get("thumb", "face"),
          "_style": "classic", "_animation": "code", "_palette": ep.get("rendered_palette") or palette_for(ep, s),
          # the English voice only sets the picture's timing here (it is replaced): slower English = room for languages
          # that need more syllables (Indonesian, Hindi), so no line has to be rushed or cut
          "voice_rate": s.get("dub_picture_rate", "-20%"), "human_voices": False}
    work = config.WORK_DIR / f"dubpic-{ep['id']}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    try:
        log(f"Dub backlog: drawing '{(ep.get('meta') or {}).get('title', ep.get('topic', ''))[:60]}' again in 1080p for its dubs", ep["id"])
        r = epr.render(sc, rs, work, lambda m: None)
        base = {"script": sc, "timeline": r["segments"]}
        for lg in _order(waiting_langs(ep)) if queue is not None else [lang] if lang else _order(wanted(ep, s)):
            if paused() or time.time() - t0 > budget_s - 420:
                break
            ed = make_patiently(ep["id"], lg, budget_s - (time.time() - t0), lambda m, e=ep["id"]: log(m, e), picture=r["video"],
                                base=base, short=bool(app_settings().get("backlog_shorts", True)))
            done.append(f"{ep['id']}:{lg}:{ed['status']}")
    except Exception as e:  # noqa: BLE001
        log(f"Dub backlog: '{ep['id']}' not drawn again: {str(e)[:200]}", ep["id"])
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if (db.get_setting("dub_backlog_claim") or {}).get("episode") == ep["id"]:
            db.set_setting("dub_backlog_claim", {})
    return done


def _ai_back(left_s: float) -> bool:
    """The AI translators rest about 10 minutes after a rate limit. Wait for the first one to come back (True) instead of
    failing every dub of the episode in the same minute; not when there is too little time left, or the budget is used."""
    from .llm import router
    wait = router.busy_until() - time.time()
    if not 0 < wait < 900 or wait + 600 > left_s:
        return False
    time.sleep(wait + 5)
    return True


def make_patiently(eid: str, lang: str, left_s: float, log=print, **kw) -> dict:
    """One dub: the AI translates; if it is busy, wait for it once and ask again; still busy: Google Translate does it."""
    def busy(ed):
        return str(ed.get("error") or "").startswith("Waiting: the AI translator")
    t0 = time.time()
    ed = make(eid, lang, log=log, backup=False, **kw)
    if busy(ed) and _ai_back(left_s):
        ed = make(eid, lang, log=log, backup=False, **kw)
    if busy(ed) and time.time() - t0 < left_s and google_translate.ready():
        log(f"{languages.name(lang)} dub: every AI translator is busy, so Google Translate does it")
        ed = make(eid, lang, log=log, backup=True, **kw)
    return ed


def run(budget_s: float = 3600) -> list[str]:
    """Worker step: dub what is due until the time is used up."""
    from .pipeline import log
    t0, done = time.time(), []
    if app_settings().get("kill_switch"):
        return done
    done += [f"{v}:stuck-removed" for v in clear_stuck(lambda m: log(m))]
    n = tidy_schedule(lambda m: log(m))
    done += [f"{n}:rescheduled"] if n else []
    if paused():
        return done
    for eid, lang in due():
        if time.time() - t0 > budget_s or paused():
            break
        say = lambda m, e=eid: log(m, ep=e) if "dub" in m.lower() else None   # noqa: E731
        ed = make_patiently(eid, lang, budget_s - (time.time() - t0), say)
        done.append(f"{eid}:{lang}:{ed['status']}")
    if time.time() - t0 < budget_s and not paused():
        done += upload_shorts(budget_s - (time.time() - t0), lambda m: log(m))
    left = stranded() if time.time() - t0 < budget_s and not paused() else []
    if left:
        done += backlog(budget_s - (time.time() - t0), lambda m, e=None: log(m, ep=e), queue=left)
    thin = short_days()
    for day, n in thin:
        log(f"Dubbed channel: {day} has only {n} of {_day_min(app_settings())} videos so far; "
            "dubbing older episodes to fill it", level="warn")
    if time.time() - t0 < budget_s and not paused() and thin:      # only to fill an empty day, never in bulk
        one = day_language(datetime.fromisoformat(thin[0][0]).date(), app_settings())
        done += backlog(budget_s - (time.time() - t0), lambda m, e=None: log(m, ep=e), lang=one)
    return done


def _day_min(s: dict) -> int:
    return int(s.get("dub_min_videos", s.get("daily_min_videos", 3)))


def short_days(rows: list[dict] | None = None, days: int = 3) -> list[tuple[str, int]]:
    """Days (today and the next ones, channel time) when the dubbed channel has fewer than `dub_min_videos`
    dubs and Shorts going live. A Short already cut but not yet uploaded counts: it is given a slot on upload."""
    s = app_settings()
    want = _day_min(s)
    if not token() or not want:
        return []
    tz = ZoneInfo(s.get("timezone") or "UTC")
    rows = rows if rows is not None else get_db().query("episodes", in_={"status": ["approved", "published"]}, limit=500, light=True)
    count: dict = {}
    waiting = 0
    for e in rows:
        for ed in (e.get("editions") or {}).values():
            if not isinstance(ed, dict):
                continue
            for x in (ed, ed.get("short") or {}):
                w = _parse(x.get("publish_at")) if x.get("status") == "published" else None
                if w:
                    count[w.astimezone(tz).date()] = count.get(w.astimezone(tz).date(), 0) + 1
                elif x is not ed and x.get("status") == "planned" and x.get("video_url") and s.get("dub_shorts", True):
                    waiting += 1
    out = []
    today = datetime.now(tz).date()
    for d in range(days):
        day = today + timedelta(days=d)
        n = count.get(day, 0)
        if n < want:
            fill = min(waiting, want - n)                    # stored Shorts take the first free slots
            waiting -= fill
            if n + fill < want:
                out.append((day.isoformat(), n))
    return out


_STATUS = {"published": "published", "rendering": "rendering", "failed": "failed", "planned": "scripted"}


def items(rows: list[dict], s: dict | None = None) -> list[dict]:
    """Every dub as its own row for the dashboard (channel 'world'), shaped like an episode summary.
    Languages still to come on approved/published episodes are listed as queued once the channel is connected."""
    s = s or app_settings()
    connected = bool(token())
    out = []
    for e in rows:
        if e.get("kind", "episode") not in (None, "episode") or e.get("edition_of"):
            continue
        eds = {lg: ed for lg, ed in (e.get("editions") or {}).items() if isinstance(ed, dict) and lg in languages.LANGS}
        todo = wanted(e, s) if connected and e.get("status") in ("approved", "published") and not e.get("archived") else []
        for lg in list(eds) + [lg for lg in todo if lg not in eds]:
            ed = eds.get(lg) or {}
            st = _STATUS.get(ed.get("status") or "planned", "scripted")
            m = e.get("meta") or {}
            out.append({
                "id": f"{e['id']}-{lg}", "episode_id": e["id"], "channel": "world", "kind": "dub", "lang": lg,
                "lang_name": languages.name(lg), "lang_native": languages.LANGS[lg][1],
                "title": ed.get("title") or m.get("title") or e.get("topic"), "topic": e.get("topic"),
                "status": st, "publish_at": ed.get("publish_at"), "published_at": ed.get("publish_at") if st == "published" else None,
                "created_at": e.get("created_at"), "category": e.get("category"), "age_band": e.get("age_band"),
                "duration": e.get("duration"), "thumb_url": e.get("thumb_url"), "youtube": ed.get("youtube"),
                "url": (ed.get("youtube") or {}).get("url"), "views": (ed.get("stats") or {}).get("views"),
                "likes": (ed.get("stats") or {}).get("likes"), "error": (
                    "Waiting: its picture is drawn again for the dub in the next worker run"
                    if e.get("archived") and lg in waiting_langs(e) else ed.get("error")), "tries": ed.get("tries"),
                "progress": {"stage": "dubbing", "pct": 50} if st == "rendering" else None,
                "parent_live_at": (live_at(e) or datetime.now(timezone.utc)).isoformat(timespec="seconds")})
            sh = ed.get("short") or {}
            if sh:                                           # its Short, also on the dubbed channel
                up = sh.get("status") == "published"
                out.append({**out[-1], "id": f"{e['id']}-{lg}-short", "kind": "short", "title": sh.get("title") or out[-1]["title"],
                            "status": "published" if up else "approved", "publish_at": sh.get("publish_at") or ed.get("publish_at"),
                            "published_at": sh.get("publish_at") if up else None, "duration": sh.get("duration"),
                            "youtube": sh.get("youtube"), "url": (sh.get("youtube") or {}).get("url"), "error": sh.get("error"),
                            "views": (sh.get("stats") or {}).get("views"), "progress": None})
    _estimate_short_times(rows, out)
    return out


def _estimate_short_times(rows: list[dict], out: list[dict]) -> None:
    """A stored Short isn't booked yet: it goes up 12 h or more after its dub (and after any upload-limit pause),
    in the next free slot. Show it there, not on its dub's time, so a day never lists a Short as due that can't be."""
    waiting = [d for d in out if d["kind"] == "short" and d["status"] == "approved"]
    if not waiting:
        return
    try:
        pause = datetime.fromtimestamp(float(get_db().get_setting("dub_paused_until") or 0), timezone.utc)
    except Exception:  # noqa: BLE001
        pause = datetime.fromtimestamp(0, timezone.utc)
    booked: set = set()
    for d in sorted(waiting, key=lambda d: str(d.get("publish_at"))):
        dub = _parse(d.get("publish_at")) or datetime.now(timezone.utc)
        try:
            iso = next_slot(rows, max(dub + timedelta(hours=12), pause), booked)
        except Exception:  # noqa: BLE001
            continue
        booked.add(iso[:16])
        d["publish_at"] = iso
        d["error"] = d.get("error") or "Waiting: goes up after its dub, in the next free slot (estimated time)"


def refresh_stats() -> int:
    """Views/likes of the dubbed channel's videos, saved on each episode's editions (daily, with the main analytics)."""
    from .publish import youtube
    if not token():
        return 0
    db = get_db()
    rows = [e for e in db.query("episodes", in_={"status": ["approved", "published"]}, limit=500, light=True)
            if any(isinstance(ed, dict) and (ed.get("youtube") or {}).get("id") for ed in (e.get("editions") or {}).values())]
    ids = [ed["youtube"]["id"] for e in rows for ed in e["editions"].values() if isinstance(ed, dict) and (ed.get("youtube") or {}).get("id")]
    stats = youtube.video_stats(ids, token()) if ids else {}
    n = 0
    for e in rows:
        eds = dict(e["editions"])
        for lg, ed in eds.items():
            vid = (ed.get("youtube") or {}).get("id") if isinstance(ed, dict) else None
            if vid and vid in stats:
                eds[lg] = {**ed, "stats": stats[vid]}
                n += 1
        db.update("episodes", e["id"], {"editions": eds})
    return n


# ---------------------------------------------------------------- Shorts on the dubbed channel
# Title patterns and hashtags the big kids channels in each language use on their Shorts (research, Nov 2026)
SING = {"es": "¡Canta con nosotros!", "pt": "Cante Junto!", "hi": "गाओ साथ में!", "id": "Ayo Nyanyi Bersama!",
        "fr": "Chante avec nous !", "ar": "غنِّ معنا!", "de": "Sing mit!", "it": "Canta con noi!", "ta": "சேர்ந்து பாடு!",
        "bn": "একসাথে গাই!", "fil": "Kumanta Tayo!", "vi": "Hát cùng nhé!", "th": "ร้องไปด้วยกัน!", "tr": "Birlikte Söyle!"}


TAGS = {"es": "#cancionesinfantiles #paraniños", "hi": "#HindiRhymes #KidsSongs", "id": "#laguanak #laguanakanak",
        "pt": "#musicainfantil #desenhoinfantil", "fr": "#comptines #chansonspourenfants", "ar": "#اغاني_اطفال"}
SHORT_MAX = 40.0       # songs work best short (15-30 s guidance); a chorus and a verse fit in 40 s


def short_cut(ep: dict, script: dict) -> tuple[float, float, str]:
    """Where the dubbed Short comes from (the song, else the liveliest segment) and its caption: the chorus line in
    the dub's language. Scripts without Latin letters get no caption (the caption font can't draw them)."""
    from .kids import writer
    from .pipeline import _short_cuts
    start, end, _ = _short_cuts(ep)[0]
    end = min(end, start + SHORT_MAX)
    line = next((c["text"] for c in writer.chorus(script)), "")
    cap = "" if script.get("language") in languages.NON_LATIN else line
    return start, end, cap


def make_short(ep: dict, lang: str, video: Path, script: dict, work: Path, log=print) -> dict | None:
    """Cut the dub's Short and keep it in storage until upload_shorts() sends it (after the dub, within the daily limit)."""
    from .render import episode as epr
    if not app_settings().get("dub_shorts", True):
        return None
    start, end, cap = short_cut(ep, script)
    out = epr.cut_short(video, max(0, start), end, work / f"short-{lang}.mp4", cap, crop_bottom=.17)   # English lyric line off
    url = storage.put(out, f"{ep['id']}/dub-short-{lang}-{int(time.time())}.mp4", "video/mp4")
    title = f"{short_name(_title_of(ep, lang))} 🎵 {SING.get(lang, '🎵')}".strip()
    ed = _save(ep["id"], lang, {"short": {"status": "planned", "video_url": url, "title": title[:100],
                                          "duration": round(end - start, 1)}})
    log(f"{languages.name(lang)} Short cut for the dubbed channel ({end - start:.0f}s)")
    return ed


def short_name(title: str, limit: int = 42) -> str:
    """The episode's own name for a Short title: before the first emoji / '|' / ':' / ' - ', never cut mid-word."""
    t = re.split(r"\s*(?:[|:–]| - |[\U0001F300-\U0001FAFF\u2600-\u27BF])", str(title or ""))[0].strip()
    m = re.match(r"^(.{6,}?[!?！？])\s", t + " ")             # 'Hoppy Helps the Wagoner! Videos for…' -> the name
    t = m.group(1) if m else t
    while len(t) > limit and " " in t:
        t = t.rsplit(" ", 1)[0].rstrip(",;")
    return t[:limit]


def _title_of(ep: dict, lang: str) -> str:
    ed = (ep.get("editions") or {}).get(lang) or {}
    return ed.get("title") or ((ep.get("meta") or {}).get("localizations") or {}).get(lang, {}).get("title") or ""


def upload_shorts(budget_s: float = 600, log=print) -> list[str]:
    """Send the stored dub Shorts to the dubbed channel: each after its language's dub, in the next free slot."""
    from .publish import youtube
    if not token() or paused() or not app_settings().get("dub_shorts", True):
        return []
    db, done, t0 = get_db(), [], time.time()
    rows = db.query("episodes", in_={"status": ["approved", "published"]}, limit=300, light=True)
    queue = sorted(((e, lg, ed) for e in rows for lg, ed in (e.get("editions") or {}).items() if isinstance(ed, dict)),
                   key=lambda x: str(x[2].get("publish_at")))
    for e, lg, ed in queue:
        sh = (ed or {}).get("short") if isinstance(ed, dict) else None
        if not sh or sh.get("status") != "planned" or ed.get("status") != "published" or time.time() - t0 > budget_s:
            continue
        work = config.WORK_DIR / f"dubshort-{e['id']}-{lg}"
        work.mkdir(parents=True, exist_ok=True)
        try:
            f = storage.fetch(sh["video_url"])
            after = _parse(ed.get("publish_at")) or datetime.now(timezone.utc)
            when = next_slot(db.query("episodes", in_={"status": ["approved", "published"]}, limit=500, light=True),
                             after + timedelta(hours=12), lang=lg)
            desc = (f"{SING.get(lg, '')} 🎵\n\n{(ed.get('youtube') or {}).get('url', '')}\n\n"
                    f"{languages.LANGS[lg][1]} · {channel_name()}\n\n{TAGS.get(lg, '')} #Croakaboo #shorts").strip()
            s = app_settings()
            mfk = s.get("dub_shorts_made_for_kids")
            res = youtube.upload(f, sh["title"], desc, ["shorts", languages.name(lg)] + list((e.get("meta") or {}).get("tags") or [])[:8],
                                 "private", None, lg, None, token(), "10", short=True,
                                 made_for_kids=bool(s.get("shorts_made_for_kids", False) if mfk is None else mfk),
                                 synthetic=bool(s.get("ai_disclosure")), publish_at=when.replace("+00:00", "Z"))
            _save(e["id"], lg, {"short": {**sh, "status": "published", "youtube": res, "publish_at": when}})
            storage.remove([k for k in [__import__("app.janitor", fromlist=["key_of"]).key_of(sh["video_url"])] if k])
            log(f"{languages.name(lg)} Short uploaded to the dubbed channel, public at {when}: {res['url']}")
            done.append(f"{e['id']}:{lg}:short")
        except Exception as ex:  # noqa: BLE001
            if "exceeded the number of videos" in str(ex) or "quota" in str(ex).lower():
                db.set_setting("dub_paused_until", quota_reset() if "quota" in str(ex).lower() else time.time() + LIMIT_PAUSE_H * 3600)
                log("Dub Shorts wait: YouTube's daily upload limit for the dubbed channel was reached")
                return done
            _save(e["id"], lg, {"short": {**sh, "error": str(ex)[:200]}})
            log(f"{languages.name(lg)} dub Short not uploaded: {str(ex)[:200]}")
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return done


def status() -> dict:
    """For the Channel page."""
    from .publish import youtube
    db = get_db()
    s = app_settings()
    out: dict = {"connected": False, "languages": s.get("editions") or [], "upcoming": [], "recent": [], "failed": [], "waiting": [],
                 "paused_until": float(db.get_setting("dub_paused_until") or 0) if paused() else None}
    if token():
        ch = db.get_setting("dub_channel_cache") or {}
        if time.time() - ch.get("t", 0) > 3600:
            try:
                ch = {**youtube.channel_info(token()), "t": time.time()}
                db.set_setting("dub_channel_cache", ch)
            except Exception as e:  # noqa: BLE001
                ch = {"error": str(e)[:200]}
        out.update({k: v for k, v in ch.items() if k != "t"}, connected="id" in ch)
    now = datetime.now(timezone.utc).isoformat()
    for e in db.query("episodes", in_={"status": ["approved", "published"]}, limit=300, light=True):
        for lg, ed in (e.get("editions") or {}).items():
            if not isinstance(ed, dict):
                continue
            row = {"episode": e["id"], "lang": lg, "title": ed.get("title") or (e.get("meta") or {}).get("title"),
                   "status": ed.get("status"), "publish_at": ed.get("publish_at"), "url": (ed.get("youtube") or {}).get("url"),
                   "error": ed.get("error")}
            if ed.get("status") == "published":
                out["upcoming" if str(ed.get("publish_at")) > now else "recent"].append(row)
            elif str(ed.get("error") or "").startswith("Waiting"):      # queued (e.g. YouTube's daily limit): nothing to fix
                out["waiting"].append({**row, "publish_at": None, "goes_at": out["paused_until"]})
            elif ed.get("error"):
                out["failed"].append(row)
    out["upcoming"].sort(key=lambda r: str(r["publish_at"]))
    out["recent"].sort(key=lambda r: str(r["publish_at"]), reverse=True)
    out["recent"], out["failed"] = out["recent"][:10], out["failed"][:10]
    return out
