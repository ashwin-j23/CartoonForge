"""The dubbed channel: one picture, new voices; English never goes there and dubs never go to the main channel."""
import subprocess
from datetime import datetime, timedelta, timezone

import numpy as np

from app import dubs


def _sc(text, kind="line", spk="hoppy"):
    return {"speaker": spk, "text": text, "kind": kind, "emotion": "happy", "action": "idle", "cast": [spk], "card": None}


def _script():
    return {"age_band": "preschool", "category": "stories", "topic": "t", "title_idea": "t", "key_words": ["push"], "segments": [
        {"kind": "hello", "title": "Go", "set": "road", "scenes": [_sc("Oh no!"), _sc("Can you push?", "question")]},
        {"kind": "story", "title": "Mud", "set": "road", "scenes": [_sc("It is deep."), _sc("Help!")]},
        {"kind": "song", "title": "Song", "set": "stage", "scenes": [_sc("Push, push!", "sing"), _sc("Never stop!", "sing")]}]}


def _fake_voice(monkeypatch, secs):
    from app import tts
    from app.render import audio
    monkeypatch.setattr(tts, "synth", lambda text, *a, **k: (np.full(int(secs["v"] * audio.SR), .1, np.float32), [], "fake"))
    monkeypatch.setattr(tts, "trim_silence", lambda a: (a, 0.0))
    monkeypatch.setattr(audio, "voice_chain", lambda v: v)
    return audio


def test_dub_soundtrack_keeps_the_pictures_timing_even_with_longer_lines(monkeypatch, tmp_path):
    secs = {"v": 1.2}
    audio = _fake_voice(monkeypatch, secs)
    en = audio.build(_script(), {}, tmp_path / "en.wav", 24, lambda m: None)
    times = {"segs": [g["start"] for g in en["segments"]], "lines": [g["lines"] for g in en["segments"]]}
    secs["v"] = 1.6                                                        # Spanish needs more words
    es = audio.build({**_script(), "language": "es"}, {"_dub": times}, tmp_path / "es.wav", 24, lambda m: None)
    assert abs(es["duration"] - en["duration"]) < .01
    assert [s["start"] for s in es["scenes"]] == [s["start"] for s in en["scenes"]]
    assert es["tight"] == []
    secs["v"] = 6.0                                                        # far too long: reported, not hidden
    bad = audio.build({**_script(), "language": "es"}, {"_dub": times}, tmp_path / "x.wav", 24, lambda m: None)
    assert len(bad["tight"]) >= 4 and abs(bad["duration"] - en["duration"]) < .01


def test_old_renders_without_line_times_are_scaled_onto_the_stored_segments(monkeypatch, tmp_path):
    audio = _fake_voice(monkeypatch, {"v": 1.2})
    en = audio.build(_script(), {}, tmp_path / "en.wav", 24, lambda m: None)
    tl = [{k: v for k, v in g.items() if k != "lines"} for g in en["segments"]]
    t = dubs.line_times({"timeline": tl, "script": _script()}, tmp_path, {})
    assert abs(t["lines"][1][0][0] - en["segments"][1]["lines"][0][0]) < .05 and len(t["lines"]) == 3


def test_which_languages_are_still_wanted():
    s = {"editions": ["es", "hi", "en", "xx"]}
    assert dubs.wanted({"editions": {}}, s) == ["es", "hi"]
    assert dubs.wanted({"editions": {"es": {"status": "published"}, "ta": {"status": "planned"}}}, s) == ["hi", "ta"]
    assert dubs.wanted({"editions": {"hi": {"status": "failed", "tries": 3}}}, s) == ["es"]
    assert dubs.wanted({"kind": "short"}, s) == [] and dubs.wanted({"kind": "compilation"}, s) == []


def test_a_dub_goes_live_after_english_in_its_own_slot(monkeypatch):
    monkeypatch.setattr(dubs, "app_settings", lambda: {"timezone": "UTC", "dub_times": ["09:00", "17:00"]})
    live = (datetime.now(timezone.utc) + timedelta(days=2)).replace(hour=13, minute=0, second=0, microsecond=0)
    a = dubs.next_slot([], live)
    assert a == live.replace(hour=17).isoformat(timespec="seconds")
    b = dubs.next_slot([{"editions": {"es": {"publish_at": a}}}], live)
    assert b == (live + timedelta(days=1)).replace(hour=9).isoformat(timespec="seconds")


def test_upload_uses_the_dubbed_channel_with_the_same_picture(monkeypatch, tmp_path):
    from app import config
    from app.publish import youtube
    from app.render import audio as audiomod
    audio = _fake_voice(monkeypatch, {"v": 1.2})
    monkeypatch.setattr(config, "WORK_DIR", tmp_path)
    en = audio.build(_script(), {}, tmp_path / "en.wav", 24, lambda m: None)
    pic = tmp_path / "pic.mp4"
    subprocess.run([config.FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=blue:s=1280x720:r=24:d={en['duration']:.2f}",
                    "-pix_fmt", "yuv420p", str(pic)], check=True)
    ep = {"id": "e1", "status": "published", "published_at": "2026-11-20T13:00:00+00:00", "script": _script(), "timeline": en["segments"],
          "meta": {"title": "T", "tags": ["a"], "localizations": {"es": {"title": "Hola", "description": "Desc"}}}, "editions": {}}

    class DB:
        def get(self, t, i):
            return ep

        def update(self, t, i, p):
            ep.update(p)

        def query(self, *a, **k):
            return [ep]

        def get_setting(self, k, d=None):
            return {"title": "Hoppy World", "t": 9e12}
    monkeypatch.setattr(dubs, "get_db", lambda: DB())
    monkeypatch.setattr(dubs, "token", lambda: "DUB")
    monkeypatch.setattr(dubs, "app_settings", lambda: {"timezone": "UTC", "editions": ["es"]})
    monkeypatch.setattr(dubs.metamod, "translate_script", lambda s, lg, secs=None: {**s, "language": lg})
    monkeypatch.setattr(dubs, "thumb", lambda ep, lg, out: out)
    sent = {}

    def upload(path, title, desc, tags, privacy, th, lang, loc, rt, cat, **kw):
        sent.update(title=title, privacy=privacy, lang=lang, rt=rt, h=dubs._height(path), **kw)
        return {"id": "V1", "url": "https://youtu.be/V1"}
    monkeypatch.setattr(youtube, "upload", upload)
    monkeypatch.setattr(youtube, "ensure_playlist", lambda *a: "P")
    monkeypatch.setattr(youtube, "add_to_playlist", lambda *a: None)
    ed = dubs.make("e1", "es", picture=pic)
    assert ed["status"] == "published", ed
    assert (sent["rt"], sent["lang"], sent["title"], sent["privacy"], sent["made_for_kids"], sent["h"]) == ("DUB", "es", "Hola", "private", True, 720)
    assert sent["publish_at"].endswith("Z") and dubs.wanted(ep) == [] and pic.exists()
    assert audiomod.DUB_MAX_TEMPO < 1.5


def test_dub_description_has_the_chapters_in_its_own_language(monkeypatch):
    monkeypatch.setattr(dubs, "app_settings", lambda: {"channel_name": "Hoppy"})
    monkeypatch.setattr(dubs, "channel_name", lambda: "Hoppy World")
    tl = [{"title": t, "kind": "story", "start": s, "end": s + 60} for t, s in (("Go", 0.3), ("Mud", 60), ("Song", 120))]
    ep = {"timeline": tl, "meta": {"localizations": {"es": {"title": "Hola", "description":
          "Uno. Subscribe to Hoppy!\n\n0:00 Go\n1:00 Mud\n2:00 Song\n\nDos youtube.com/@X?sub_confirmation=1"}}}}
    script = {"segments": [{"title": t} for t in ("Vamos", "Barro", "Canción")]}
    d = dubs.dub_meta(ep, "es", script)["description"]
    assert "1:00 Barro" in d and "2:00 Canción" in d and "Mud" not in d and "youtube.com" not in d and d.startswith("Uno. Subscribe to Hoppy World!") and "Dos" in d
    assert dubs.dub_meta(ep, "es", script)["playlist"].endswith("· Hoppy World")


def test_the_main_channel_refuses_other_languages():
    import inspect
    from app import pipeline
    src = inspect.getsource(pipeline.publish)
    assert "The main channel is English only" in src and "edition_channels" not in src


def test_story_animals_are_never_silently_drawn_as_bears():
    from app.render import designer
    key = lambda s: designer.normalize({"species": s, "kind": "animal", "outfit": "feathers"})   # noqa: E731
    assert [key(s)["_key"] for s in ("eagle", "spider", "ox", "red fox", "elephant", "lamb", "jackdaw")] == \
        ["eagle", "spider", "cow", "fox", "elephant", "sheep", "crow"]
    assert key("eagle")["outfit"] == "none"


def test_daily_upload_limit_pauses_the_channel_without_using_up_tries(monkeypatch, tmp_path):
    from app import config
    store = {"e": {"id": "e", "editions": {"es": {"status": "planned", "tries": 0}}}, "settings": {}}

    class DB:
        def get(self, t, i):
            return store["e"]

        def update(self, t, i, p):
            store["e"].update(p)

        def get_setting(self, k, d=None):
            return store["settings"].get(k, d)

        def set_setting(self, k, v):
            store["settings"][k] = v
    monkeypatch.setattr(dubs, "get_db", lambda: DB())
    monkeypatch.setattr(dubs, "token", lambda: "DUB")
    monkeypatch.setattr(config, "WORK_DIR", tmp_path)

    def boom(*a, **k):
        raise RuntimeError('YouTube init failed 400: {"message": "The user has exceeded the number of videos they may upload."}')
    monkeypatch.setattr(dubs, "_height", boom)
    ed = dubs.make("e", "es", picture=tmp_path / "p.mp4")
    assert ed["status"] == "planned" and ed["tries"] == 0 and "upload limit" in ed["error"]
    assert dubs.paused()
    monkeypatch.setattr(dubs, "due", lambda: [("e", "es")])
    monkeypatch.setattr(dubs, "tidy_schedule", lambda log: 0)
    monkeypatch.setattr(dubs, "app_settings", lambda: {})
    assert dubs.run() == []                    # nothing is dubbed (and nothing wasted) until the limit resets


def test_dub_short_is_cut_stored_and_uploaded_after_its_dub(monkeypatch, tmp_path):
    from app import config, storage
    from app.publish import youtube
    from app.render import episode as epr
    ep = {"id": "e", "status": "published", "song_regions": [{"start": 100, "end": 180}], "timeline": [],
          "meta": {"tags": ["a"], "localizations": {"es": {"title": "Hola Hoppy | para niños"}}},
          "editions": {"es": {"status": "published", "publish_at": "2026-12-01T14:00:00+00:00",
                              "youtube": {"url": "https://youtu.be/D"}}}}
    store = {"settings": {}}

    class DB:
        def get(self, t, i):
            return ep

        def update(self, t, i, p):
            ep.update(p)

        def query(self, *a, **k):
            return [ep]

        def get_setting(self, k, d=None):
            return store["settings"].get(k, d) if k != "dub_channel_cache" else {"title": "Hoppy World", "t": 9e12}

        def set_setting(self, k, v):
            store["settings"][k] = v
    monkeypatch.setattr(dubs, "get_db", lambda: DB())
    monkeypatch.setattr(dubs, "token", lambda: "DUB")
    monkeypatch.setattr(dubs, "app_settings", lambda: {"timezone": "UTC", "shorts_made_for_kids": False, "dub_shorts_made_for_kids": True})
    monkeypatch.setattr(config, "WORK_DIR", tmp_path)
    cuts = {}
    monkeypatch.setattr(epr, "cut_short", lambda v, s, e, out, cap, crop_bottom=0: cuts.update(s=s, e=e, cap=cap) or out)
    monkeypatch.setattr(storage, "put", lambda f, k, t: "https://x/storage/v1/object/public/b/" + k)
    monkeypatch.setattr(storage, "fetch", lambda u: tmp_path / "s.mp4")
    monkeypatch.setattr(storage, "remove", lambda ks: None)
    script = {"language": "es", "segments": [{"kind": "song", "scenes": [
        {"kind": "sing", "text": "¡Gracias, gracias!"}, {"kind": "sing", "text": "Sí, es verdad"},
        {"kind": "sing", "text": "¡Gracias, gracias!"}, {"kind": "sing", "text": "Sí, es verdad"}]}]}
    dubs.make_short(ep, "es", tmp_path / "dub.mp4", script, tmp_path)
    sh = ep["editions"]["es"]["short"]
    assert cuts == {"s": 100, "e": 140, "cap": "¡Gracias, gracias!"} and sh["status"] == "planned"
    assert sh["title"] == "Hola Hoppy 🎵 ¡Canta con nosotros!"
    assert dubs.short_name("¡Hoppy ayuda al carretero! Vídeos educativos 🚜 Esfuérzate") == "¡Hoppy ayuda al carretero!"
    assert dubs.short_name("हॉपी ने की मदद! बच्चों के लिए शैक्षिक वीडियो 🚜 अपनी पूरी") == "हॉपी ने की मदद!"
    assert dubs.short_name("Petualangan Rumah Tikus - Cerita Pengantar Tidur") == "Petualangan Rumah Tikus"
    sent = {}
    monkeypatch.setattr(youtube, "upload", lambda f, title, desc, tags, privacy, th, lang, loc, rt, cat, **kw:
                        sent.update(title=title, desc=desc, rt=rt, lang=lang, **kw) or {"id": "S", "url": "https://youtube.com/shorts/S"})
    assert dubs.upload_shorts() == ["e:es:short"]
    assert sent["rt"] == "DUB" and sent["short"] and sent["made_for_kids"] is True and "#cancionesinfantiles" in sent["desc"]
    assert sent["publish_at"] > "2026-12-02T02:00" and ep["editions"]["es"]["short"]["status"] == "published"
    script["language"] = "hi"
    assert dubs.short_cut(ep, script)[2] == ""                 # no caption the font can't draw


def test_stuck_uploads_turned_away_by_the_limit_are_removed_but_tracked_dubs_never(monkeypatch):
    from app.publish import youtube

    class DB:
        s = {}
        def get_setting(self, k): return self.s.get(k)
        def set_setting(self, k, v): self.s[k] = v
        def query(self, *a, **k):
            return [{"id": "e1", "editions": {"es": {"youtube": {"id": "LIVE"}, "short": {"youtube": {"id": "SHORT"}}}}}]
    db = DB()
    monkeypatch.setattr(dubs, "get_db", lambda: db)
    monkeypatch.setattr(dubs, "token", lambda: "tok")
    monkeypatch.setattr(youtube, "stuck_uploads", lambda *a, **k: [{"id": "STUB", "title": "t"}, {"id": "LIVE", "title": "t"},
                                                                    {"id": "SHORT", "title": "t"}])
    gone = []
    monkeypatch.setattr(youtube, "delete", lambda vid, tok="": gone.append(vid))
    assert dubs.clear_stuck(lambda m: None) == ["STUB"] and gone == ["STUB"]
    assert dubs.clear_stuck(lambda m: None) == []          # checked at most every 6 h


def test_waiting_dub_shorts_are_shown_when_they_can_go_not_on_their_dubs_time(monkeypatch):
    class DB:
        def get_setting(self, k): return None
    monkeypatch.setattr(dubs, "get_db", lambda: DB())
    monkeypatch.setattr(dubs, "app_settings", lambda: {"timezone": "UTC", "dub_times": ["09:00", "17:00"]})
    dub = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    out = [{"kind": "short", "status": "approved", "publish_at": dub.isoformat()},
           {"kind": "short", "status": "approved", "publish_at": dub.isoformat()},
           {"kind": "short", "status": "published", "publish_at": dub.isoformat()}]
    dubs._estimate_short_times([], out)
    a, b = out[0]["publish_at"], out[1]["publish_at"]
    assert a >= (dub + timedelta(hours=12)).isoformat() and b > a          # after its dub, one per slot
    assert out[0]["error"].startswith("Waiting") and out[2]["publish_at"] == dub.isoformat()


def test_a_dub_waiting_for_the_upload_limit_is_not_listed_as_needing_attention(monkeypatch):
    class DB:
        def get_setting(self, k): return {"dub_paused_until": 4e9}.get(k)
        def set_setting(self, k, v): pass
        def query(self, *a, **k):
            return [{"id": "e", "meta": {"title": "T"}, "editions": {
                "id": {"status": "planned", "error": "Waiting: the dubbed channel's daily upload limit"},
                "hi": {"status": "failed", "error": "No natural voice"}}}]
    monkeypatch.setattr(dubs, "get_db", lambda: DB())
    monkeypatch.setattr(dubs, "token", lambda: "")
    monkeypatch.setattr(dubs, "app_settings", lambda: {})
    s = dubs.status()
    assert [r["lang"] for r in s["waiting"]] == ["id"] and s["waiting"][0]["goes_at"] == 4e9
    assert [r["lang"] for r in s["failed"]] == ["hi"]


def _bl_ep(i, views, eds=None, archived=True):
    return {"id": i, "status": "published", "kind": "episode", "archived": archived, "language": "en",
            "script": _script(), "timeline": [{"start": 0}], "stats": {"views": views}, "editions": eds or {},
            "published_at": "2026-11-20T13:00:00+00:00", "meta": {"title": i}}


def test_backlog_order_finishes_started_episodes_then_most_watched(monkeypatch):
    s = {"editions": ["es", "hi", "pt", "id"]}
    rows = [_bl_ep("low", 10), _bl_ep("top", 3000), _bl_ep("part", 0, {"es": {"status": "published"}}),
            _bl_ep("fresh", 9999, archived=False), _bl_ep("done", 5000, {lg: {"status": "published"} for lg in s["editions"]})]
    assert [e["id"] for e in dubs.backlog_queue(rows, s)] == ["part", "top", "low"]
    assert dubs._order(["es", "hi", "pt", "id"]) == ["pt", "id", "hi", "es"]


def test_backlog_draws_one_picture_and_dubs_every_language_with_its_shorts(monkeypatch, tmp_path):
    from app import config
    from app.render import episode as epr
    monkeypatch.setattr(config, "WORK_DIR", tmp_path)
    monkeypatch.setattr(dubs, "token", lambda: "tok")
    monkeypatch.setattr(dubs, "paused", lambda: False)
    monkeypatch.setattr(dubs, "ai_room", lambda: 300)
    monkeypatch.setattr(dubs, "app_settings", lambda: {"editions": ["es", "hi", "pt", "id"]})
    monkeypatch.setattr(dubs, "backlog_queue", lambda: [_bl_ep("top", 3000)])

    class DB:
        st = {}
        def get_setting(self, k, d=None): return self.st.get(k, d)
        def set_setting(self, k, v): self.st[k] = v
    monkeypatch.setattr(dubs, "get_db", lambda: DB())
    import app.pipeline as pl
    monkeypatch.setattr(pl, "palette_for", lambda ep, s: "x")
    drawn, rates = [], []
    monkeypatch.setattr(epr, "render", lambda sc, rs, work, log: drawn.append(sc) or rates.append(rs["voice_rate"]) or {"video": tmp_path / "p.mp4", "segments": [{"start": 0, "lines": []}]})
    calls = []
    monkeypatch.setattr(dubs, "make", lambda eid, lg, picture=None, log=None, base=None, short=True, backup=False: calls.append((lg, short, base["timeline"])) or {"status": "published"})
    out = dubs.backlog(4000, lambda *a: None)
    assert len(drawn) == 1 and all(g["kind"] != "hello" for g in drawn[0]["segments"])      # greeting left out
    assert rates == ["-20%"]                                     # slower English timing leaves room for every language
    assert [c[0] for c in calls] == ["pt", "id", "hi", "es"] and all(c[1] for c in calls)   # Shorts keep 3 a day
    assert out == [f"top:{lg}:published" for lg in ("pt", "id", "hi", "es")]
    monkeypatch.setattr(dubs, "ai_room", lambda: 50)                                         # English keeps its AI share
    assert dubs.backlog(4000, lambda *a: None) == []
    monkeypatch.setattr(dubs, "ai_room", lambda: 300)
    assert dubs.backlog(1000, lambda *a: None) == []                                         # not enough time for a picture


def test_ai_busy_does_not_use_up_a_dubs_tries(monkeypatch, tmp_path):
    from app import config
    from app.llm.router import LLMError
    store = {"e": {"id": "e", "editions": {"hi": {"status": "planned", "tries": 1}}}}

    class DB:
        def get(self, t, i): return store[i]
        def update(self, t, i, p): store[i] = {**store[i], **p}
        def get_setting(self, k, d=None): return d
        def set_setting(self, k, v): pass
    monkeypatch.setattr(config, "WORK_DIR", tmp_path)
    monkeypatch.setattr(dubs, "get_db", lambda: DB())
    monkeypatch.setattr(dubs, "token", lambda: "tok")
    monkeypatch.setattr(dubs, "_height", lambda p: 1080)
    monkeypatch.setattr(dubs, "render", lambda *a, **k: (_ for _ in ()).throw(LLMError("Daily AI call budget reached (300).")))
    ed = dubs.make("e", "hi", tmp_path / "p.mp4", log=lambda m: None)
    assert ed["status"] == "planned" and ed["tries"] == 1 and ed["error"].startswith("Waiting")


def test_backlog_skips_the_episode_another_worker_is_dubbing(monkeypatch):
    import time as _t

    class DB:
        def get_setting(self, k, d=None): return {"episode": "top", "until": _t.time() + 999} if k == "dub_backlog_claim" else d
        def set_setting(self, k, v): pass
    monkeypatch.setattr(dubs, "get_db", lambda: DB())
    monkeypatch.setattr(dubs, "token", lambda: "tok")
    monkeypatch.setattr(dubs, "paused", lambda: False)
    monkeypatch.setattr(dubs, "ai_room", lambda: 300)
    monkeypatch.setattr(dubs, "backlog_queue", lambda: [_bl_ep("top", 3000)])
    assert dubs.backlog(4000, lambda *a: None) == []


def test_lines_too_long_for_the_picture_are_said_shorter_before_the_dub_gives_up(monkeypatch, tmp_path):
    from app.kids import meta as metamod
    from app.render import audio
    import app.pipeline as pl
    monkeypatch.setattr(pl, "palette_for", lambda ep, s: "x")
    monkeypatch.setattr(dubs, "app_settings", lambda: {})
    ep = {"script": _script(), "timeline": [{"start": 0, "lines": [[0, 1, 1.5, []]] * len(g["scenes"])} for g in _script()["segments"]]}
    monkeypatch.setattr(metamod, "translate_script", lambda sc, lg, secs: {**sc, "language": lg})
    asked = []
    monkeypatch.setattr(metamod, "shorten_lines", lambda lines, secs, lg, keep=None: asked.append(lines) or [t[:3] for t in lines])
    builds = []

    def build(script, rs, wav, fps, log):
        builds.append(1)
        long = [sc["text"][:60] for g in script["segments"] for sc in g["scenes"] if len(sc["text"]) > 3]
        return {"engines": {"kokoro"}, "tight": long, "over": {t: 1.8 for t in long}}
    monkeypatch.setattr(audio, "build", build)
    monkeypatch.setattr(dubs.subprocess, "run", lambda *a, **k: None)
    out, script = dubs.render(ep, "id", tmp_path / "p.mp4", tmp_path, lambda m: None)
    assert len(builds) == 2 and asked and all(len(sc["text"]) <= 3 for g in script["segments"] for sc in g["scenes"])


def test_youtube_api_quota_pauses_dubbing_until_it_resets_without_using_a_try(monkeypatch, tmp_path):
    from app import config
    store = {"e": {"id": "e", "editions": {"hi": {"status": "planned", "tries": 0}}}, "s": {}}

    class DB:
        def get(self, t, i): return store[i]
        def update(self, t, i, p): store[i] = {**store[i], **p}
        def get_setting(self, k, d=None): return store["s"].get(k, d)
        def set_setting(self, k, v): store["s"][k] = v
    monkeypatch.setattr(config, "WORK_DIR", tmp_path)
    monkeypatch.setattr(dubs, "get_db", lambda: DB())
    monkeypatch.setattr(dubs, "token", lambda: "tok")
    monkeypatch.setattr(dubs, "_height", lambda p: 1080)
    monkeypatch.setattr(dubs, "render", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("403 you have exceeded your quota")))
    ed = dubs.make("e", "hi", tmp_path / "p.mp4", log=lambda m: None)
    assert ed["tries"] == 0 and ed["status"] == "planned"
    assert store["s"]["dub_paused_until"] == dubs.quota_reset()


def test_a_second_tighter_shortening_round_runs_when_the_first_is_not_enough(monkeypatch, tmp_path):
    from app.kids import meta as metamod
    from app.render import audio
    import app.pipeline as pl
    monkeypatch.setattr(pl, "palette_for", lambda ep, s: "x")
    monkeypatch.setattr(dubs, "app_settings", lambda: {})
    ep = {"script": _script(), "timeline": [{"start": 0, "lines": [[0, 1, 1.5, []]] * len(g["scenes"])} for g in _script()["segments"]]}
    monkeypatch.setattr(metamod, "translate_script", lambda sc, lg, secs: {**sc, "language": lg})
    keeps = []

    def shorten(lines, secs, lg, keep=None):
        keeps.append(keep)
        return [t[:max(3, len(t) // 2)] for t in lines]
    monkeypatch.setattr(metamod, "shorten_lines", shorten)
    rates = []

    def build(script, rs, wav, fps, log):
        rates.append(rs.get("voice_rate"))
        long = [sc["text"][:60] for g in script["segments"] for sc in g["scenes"] if len(sc["text"]) > 3]
        return {"engines": {"kokoro"}, "tight": long, "over": {t: 2.0 for t in long}}
    monkeypatch.setattr(audio, "build", build)
    monkeypatch.setattr(dubs.subprocess, "run", lambda *a, **k: None)
    dubs.render(ep, "hi", tmp_path / "p.mp4", tmp_path, lambda m: None)
    assert len(keeps) == 2 and all(0.45 <= k <= 0.85 for k in keeps[0]) and keeps[1][0] < keeps[0][0]
    assert set(rates) == {"+0%"}                            # dub voices not slowed like the English


def test_dub_titles_saved_before_the_rename_use_the_new_brand(monkeypatch):
    monkeypatch.setattr(dubs, "app_settings", lambda: {"channel_name": "Croakaboo"})
    monkeypatch.setattr(dubs, "channel_name", lambda: "Croakaboo World")
    ep = {"meta": {"localizations": {"es": {"title": "Hoppy y el amigo | Cuentos | Hoppy Hop Hop",
                                             "description": "Suscríbete a Hoppy Hop Hop"}}}}
    m = dubs.dub_meta(ep, "es")
    assert "Hoppy Hop Hop" not in m["title"] and m["title"].endswith("Croakaboo")
    assert "Croakaboo World" in m["description"] and "Hoppy Hop Hop" not in m["description"]


def test_dubbed_channel_days_under_three_videos_are_found_and_stored_shorts_count(monkeypatch):
    from datetime import datetime, timedelta, timezone
    monkeypatch.setattr(dubs, "token", lambda: "tok")
    monkeypatch.setattr(dubs, "app_settings", lambda: {"timezone": "UTC", "daily_min_videos": 3})
    now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    at = lambda d, h: (now + timedelta(days=d)).replace(hour=h).isoformat()   # noqa: E731
    rows = [{"editions": {
        "es": {"status": "published", "publish_at": at(0, 13), "short": {"status": "published", "publish_at": at(0, 15)}},
        "hi": {"status": "published", "publish_at": at(0, 17), "short": {"status": "planned", "video_url": "s.mp4"}},
        "pt": {"status": "published", "publish_at": at(1, 13)},
        "id": {"status": "published", "publish_at": at(2, 13), "short": {"status": "published", "publish_at": at(2, 15)}}}}]
    thin = dubs.short_days(rows, days=3)
    # today has 3; tomorrow 1 + the stored Short = 2 (short); the day after has 2
    assert [n for _, n in thin] == [1, 2]


def test_a_thin_dubbed_channel_runs_the_backlog_even_with_dubs_due(monkeypatch):
    monkeypatch.setattr(dubs, "app_settings", lambda: {})
    monkeypatch.setattr(dubs, "clear_stuck", lambda log: [])
    monkeypatch.setattr(dubs, "paused", lambda: False)
    monkeypatch.setattr(dubs, "due", lambda: [("e", "hi")])
    monkeypatch.setattr(dubs, "make", lambda *a, **k: {"status": "planned"})
    monkeypatch.setattr(dubs, "upload_shorts", lambda *a: [])
    monkeypatch.setattr(dubs, "short_days", lambda: [("2026-12-06", 2)])
    monkeypatch.setattr(dubs, "tidy_schedule", lambda log: 0)
    monkeypatch.setattr(dubs, "stranded", lambda: [])
    ran = []
    monkeypatch.setattr(dubs, "backlog", lambda b, log, lang=None: ran.append(1) or ["x:pt:published"])
    import app.pipeline as pl
    monkeypatch.setattr(pl, "log", lambda *a, **k: None)
    assert "x:pt:published" in dubs.run(3600) and ran


def test_voice_service_refusals_wait_for_a_later_run_without_using_a_try(monkeypatch, tmp_path):
    from app import config
    store = {"e": {"id": "e", "editions": {"id": {"status": "planned", "tries": 0}}}, "s": {}}

    class DB:
        def get(self, t, i): return store[i]
        def update(self, t, i, p): store[i] = {**store[i], **p}
        def get_setting(self, k, d=None): return store["s"].get(k, d)
        def set_setting(self, k, v): store["s"][k] = v
    monkeypatch.setattr(config, "WORK_DIR", tmp_path)
    monkeypatch.setattr(dubs, "get_db", lambda: DB())
    monkeypatch.setattr(dubs, "token", lambda: "tok")
    monkeypatch.setattr(dubs, "_height", lambda p: 1080)
    monkeypatch.setattr(dubs, "render", lambda *a, **k: (_ for _ in ()).throw(dubs.VoiceBusy("No natural Indonesian voice was available")))
    for n in range(1, dubs.VOICE_WAITS + 1):
        ed = dubs.make("e", "id", tmp_path / "p.mp4", log=lambda m: None)
        assert ed["tries"] == 0 and ed["status"] == "planned" and ed["voice_waits"] == n and ed["error"].startswith("Waiting")
    ed = dubs.make("e", "id", tmp_path / "p.mp4", log=lambda m: None)      # it keeps failing: now it counts
    assert ed["tries"] == 1 and "voice" in ed["error"]


def test_a_line_with_nothing_to_say_is_a_short_pause_not_the_robot_voice(monkeypatch):
    from app import tts
    monkeypatch.setattr(tts, "_espeak_tts", lambda *a, **k: (_ for _ in ()).throw(AssertionError("robot voice used")))
    for t in ("...", "?", "🍇 …"):
        a, words, eng = tts.synth(t, "edge:id-ID-GadisNeural")
        assert eng == "silence" and 0 < len(a) / tts.SR < 1 and words == []


def test_edge_voice_keeps_trying_through_short_refusals(monkeypatch):
    from app import tts
    import types, sys
    calls = []

    class Com:
        def __init__(self, *a, **k): calls.append(1)
        async def stream(self):
            if len(calls) < 4:
                raise RuntimeError("No audio was received. Please verify that your parameters are correct.")
            yield {"type": "audio", "data": b"x"}
    monkeypatch.setitem(sys.modules, "edge_tts", types.SimpleNamespace(Communicate=Com))
    monkeypatch.setattr(tts.time, "sleep", lambda s: None)
    monkeypatch.setattr(tts, "decode_bytes", lambda b, suf: b)
    audio, words = tts._edge_tts("Halo!", "id-ID-GadisNeural", "+0%", "playful")
    assert audio == b"x" and len(calls) == 4
