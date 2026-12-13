"""The episode soundtrack and its timeline.

Voice every line in its character's voice, then lay everything on one clock:
  hook (in the action, no title card) → segments (with a soft whoosh between) → slow theme reprise.
Question lines are followed by a real silence for the child to answer (age-based) with soft ticks; answers get
a chime. Song lines snap to the bars of the backing track, so the chant sits on the beat. Background music is
ducked under speech. Returns the timeline the renderer animates from (who talks when, mouth openness per
frame, when each counted object should pop in).
"""
from __future__ import annotations

import math
import re
import wave
from pathlib import Path

import numpy as np

from .. import tts
from ..kids import cast, categories, psychology
from . import music

SR = tts.SR
PITCH = {"pip": 1.07, "mimi": 1.03, "bo": 0.95, "zuzu": 1.0, "nana": 0.98, "sunny": 1.0}   # tiny pitch = personality
GAP_SEG = 0.9
NUMBER_WORDS = {w: i for i, w in enumerate(["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
                                             "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
                                             "seventeen", "eighteen", "nineteen", "twenty"])}


def _pitch(a: np.ndarray, p: float) -> np.ndarray:
    if abs(p - 1) < 1e-3:
        return a
    idx = np.arange(0, len(a) - 1, p)
    return np.interp(idx, np.arange(len(a)), a).astype(np.float32)


def _fade(a: np.ndarray, ms: float = 8) -> np.ndarray:
    f = min(len(a) // 2, int(ms / 1000 * SR))
    if f:
        a[:f] *= np.linspace(0, 1, f)
        a[-f:] *= np.linspace(1, 0, f)
    return a


class Track:
    def __init__(self, seconds: float = 60):
        self.buf = np.zeros(int(seconds * SR), np.float32)

    def add(self, x: np.ndarray, at: float, gain: float = 1.0):
        i = int(max(0, at) * SR)
        if i + len(x) > len(self.buf):
            self.buf = np.concatenate([self.buf, np.zeros(i + len(x) - len(self.buf) + SR * 30, np.float32)])
        self.buf[i:i + len(x)] += x * gain


def _reveal_times(card: dict | None, words: list[dict], start: float, dur: float) -> list[float]:
    """When each counted object pops in: on the spoken number words if present, else spread over the line."""
    if not card or card.get("type") != "count":
        return []
    n = int(card.get("n", 0) or 0)
    if n <= 0:
        return []
    hits = []
    for w in words:
        tok = re.sub(r"[^a-z0-9]", "", w["w"].lower())
        val = NUMBER_WORDS.get(tok, int(tok) if tok.isdigit() else None)
        if val is not None and 1 <= val <= n and val == len(hits) + 1:
            hits.append(w["s"])
    if len(hits) == n:
        return hits
    if n == 1 or len(hits) == 0:
        # a single "Seven!" line: show all n quickly at the start (the child counts them during the line)
        step = min(0.18, max(dur - 0.2, 0.2) / max(n, 1))
        return [start + 0.05 + i * step for i in range(n)]
    return [start + i * dur / n for i in range(n)]


DUB_MAX_TEMPO = 1.4    # a dubbed line longer than the original's time is sped up at most this much


def _tempo(a: np.ndarray, k: float) -> np.ndarray:
    """Faster speech at the same pitch (ffmpeg atempo); the audio is returned unchanged if ffmpeg fails."""
    import subprocess
    from .. import config
    r = subprocess.run([config.FFMPEG, "-v", "error", "-f", "f32le", "-ar", str(SR), "-ac", "1", "-i", "-", "-af",
                        f"atempo={k:.3f}", "-f", "f32le", "-ar", str(SR), "-ac", "1", "-"],
                       input=a.astype(np.float32).tobytes(), capture_output=True, timeout=60)
    return np.frombuffer(r.stdout, np.float32).copy() if r.returncode == 0 and r.stdout else a


OPEN_PAUSE = 2.0       # seconds the cold open waits for the child's answer (the band's pause is used everywhere else)
VOICE_CHAIN = ("highpass=f=75,lowpass=f=14000,"
               "equalizer=f=250:t=q:w=1.2:g=-2.5,"           # less boxy
               "equalizer=f=3200:t=q:w=1.4:g=2.5,"           # presence: clear consonants for little ears
               "equalizer=f=9000:t=q:w=1.5:g=1.2,"           # air
               "deesser=i=0.35,"
               "acompressor=threshold=-21dB:ratio=3:attack=6:release=90:makeup=2.5,"
               "aecho=0.9:0.9:28:0.07")                       # a tiny room so it isn't bone dry


def voice_chain(v: np.ndarray) -> np.ndarray:
    """Studio polish for the narration (EQ, de-ess, compression, a touch of room) via ffmpeg. Falls back to
    the raw track if ffmpeg lacks a filter."""
    import subprocess
    from .. import config
    try:
        raw = (np.clip(v, -1, 1) * 32767).astype(np.int16).tobytes()
        r = subprocess.run([config.FFMPEG, "-v", "error", "-f", "s16le", "-ar", str(SR), "-ac", "1", "-i", "-",
                            "-af", VOICE_CHAIN, "-f", "f32le", "-ar", str(SR), "-ac", "1", "-"],
                           input=raw, capture_output=True, timeout=600)
        if r.returncode != 0 or not r.stdout:
            raise RuntimeError(r.stderr.decode()[:200])
        out = np.frombuffer(r.stdout, np.float32)
        if len(out) < len(v):
            out = np.concatenate([out, np.zeros(len(v) - len(out), np.float32)])
        return out[:len(v)].copy()
    except Exception as e:  # noqa: BLE001
        print("[audio] voice chain skipped:", e)
        return v


def line_mood(seg_kind: str, line_kind: str, mood: str) -> str:
    """How a line is acted: the same rule for the human-voice prefetch and the timeline below."""
    if line_kind == "sing" and seg_kind in ("song", "hello"):
        return "playful"
    if mood == "bedtime" or seg_kind == "calm":
        return "bedtime"
    return "story" if seg_kind == "story" else "excited" if seg_kind == "movement" else "playful"


def human_lines(script: dict, guests: dict, mood: str, log=print, workers: int = 4) -> dict:
    """Voice every English line with a human (Gemini) voice before the timeline is built, 4 at a time.

    Returns {(speaker, text, line mood): audio}. A character keeps one voice for the whole episode: if any of
    its lines fails (quota, network), all its lines go back to its usual Kokoro voice."""
    from concurrent.futures import ThreadPoolExecutor
    if not tts.gemini_ready():
        return {}
    who: dict[str, tuple[str, str] | None] = {}
    jobs: dict[tuple, tuple[str, str]] = {}
    for seg in script["segments"]:
        for sc in seg["scenes"]:
            sp = sc.get("speaker", "")
            if sp not in who:
                who[sp] = cast.human_voice(sp, guests)
            if who[sp] and re.search(r"\w", sc.get("text", "")):
                jobs[(sp, sc["text"], line_mood(seg["kind"], sc.get("kind", ""), mood))] = who[sp]

    def one(item):
        (sp, text, vm), (vid, note) = item
        try:
            a, _ = tts._gemini_tts(text, vid.split(":", 1)[1], "+0%", vm, persona=note)
            return item[0], a, ""
        except Exception as e:  # noqa: BLE001
            return item[0], None, str(e)[:160]

    out, failed, why = {}, set(), ""
    with ThreadPoolExecutor(workers) as ex:
        for key, a, err in ex.map(one, jobs.items()):
            if a is None or len(a) < SR * 0.2:
                failed.add(key[0])
                why = why or err
            else:
                out[key] = a
    out = {k: v for k, v in out.items() if k[0] not in failed}
    log(f"Human voices: {len(out)}/{len(jobs)} lines" + (f"; kept the usual voice for {sorted(failed)} ({why})"
                                                         if failed else ""))
    return out


def build(script: dict, settings: dict, out_wav: Path, fps: int, log=print) -> dict:
    lang = script.get("language", "en")
    b = psychology.band(script["age_band"])
    cat = categories.get(script["category"])
    mood = cat["mood"]
    rate = settings.get("voice_rate", "-4%")
    overrides = settings.get("voices") or {}
    channel = settings.get("channel_name", "Croakaboo")
    seed = script.get("title_idea", "") + script.get("topic", "")
    pc = psychology.pace(settings.get("_pace") or settings.get("pace"))
    tempo = pc["tempo"] if mood not in ("bedtime",) else 1.0
    voice = Track(900)
    sfx = Track(900)
    regions: list[dict] = []          # music regions
    scenes_tl: list[dict] = []
    segs_tl: list[dict] = []
    engines: set[str] = set()

    # The episode opens IN the action (hook line at 0.3 s): no logo/title card at the top. Viewers from Suggested
    # decide in 2-5 s and the analytics showed them leaving during the card. The full jingle still closes every
    # episode (the ritual), and 'opening_jingle' brings the short card back.
    if settings.get("opening_jingle", False):
        jingle = music.theme(channel, short=True)
        jingle_len = len(jingle) / SR
        t = jingle_len - 0.5
        regions.append({"start": 0, "end": jingle_len, "kind": "theme"})
    else:
        jingle, jingle_len, t = None, 0.0, 0.3
        if settings.get("hook_sound", True):           # sound from the very first frame: a bouncy boing + a pop
            sfx.add(music.sfx("boing"), 0.0, 0.9)
            sfx.add(music.sfx("pop", 7), 0.18, 0.6)

    guests = {g["id"]: g for g in script.get("characters") or [] if g.get("id")}

    # Dubbing (dubs.py): the picture already exists, so every line starts where the original started and is fitted
    # into the original's time: {"segs": [start...], "lines": [[[start, voice_end, hold_end], ...] per segment]}
    dub = settings.get("_dub")
    # Human voices (Settings: human_voices): English episodes only. Dubs keep their own language voices.
    human = human_lines(script, guests, mood, log) if (settings.get("human_voices") and lang == "en" and not dub) else {}

    def speak(sc: dict, at: float, voice_mood: str, room: float | None = None) -> tuple[float, list[dict]]:
        pre = human.get((sc["speaker"], sc["text"], voice_mood))
        if pre is not None:
            a, words, eng = pre, tts.align_words(sc["text"], pre), "gemini"
        else:
            vid = cast.voice_for(sc["speaker"], overrides, lang, guests)
            a, words, eng = tts.synth(sc["text"], vid, rate, voice_mood)
        engines.add(eng)
        a, off = tts.trim_silence(a)
        if pre is not None:
            p = 1.0                                # a real-sounding voice is never pitch-shifted (it sounds sped up)
        elif sc["speaker"] in guests and sc["speaker"] not in cast.CAST:
            p = cast.guest_profile(guests[sc["speaker"]])[1]
        else:
            p = PITCH.get(sc["speaker"], 1.0) if lang == "en" or dub else 1.0
        a = _pitch(a, p)
        if room and len(a) / SR > room:
            need = len(a) / SR / room
            k = min(DUB_MAX_TEMPO, need)
            a, p = _tempo(a, k), p * k
            if len(a) / SR > room + .25:
                tight.append(sc["text"][:60])
                over[sc["text"][:60]] = round(need, 2)      # how many times too long it was, before speeding up
        a = _fade(a)
        dur = len(a) / SR
        voice.add(a, at)
        ws = [{"w": w["w"], "s": round(at + max(0, (w["s"] - off) / p), 3), "e": round(at + min(dur, (w["e"] - off) / p), 3)}
              for w in words]
        return dur, ws

    tight: list[str] = []
    over: dict[str, float] = {}
    for si, seg in enumerate(script["segments"]):
        if si > 0:
            sfx.add(music.sfx("whoosh", si), t, 0.8)
            t = dub["segs"][si] if dub else t + GAP_SEG
        line_times: list[list[float]] = []
        seg_start = t
        seg_mood = {"song": mood, "calm": "calm", "movement": "excited", "goodbye": "calm" if mood != "bedtime" else "bedtime"}.get(
            seg["kind"], mood)
        voice_mood = line_mood(seg["kind"], "", mood)
        song_start = tease_start = tease_end = None
        bar = music.bar_seconds("bedtime" if mood == "bedtime" else ("excited" if mood == "excited" else "playful"), tempo)
        for ci, sc in enumerate(seg["scenes"]):
            sing = sc.get("kind") == "sing" and seg["kind"] == "song"
            if sing and song_start is None:
                song_start = t + 0.2
                t = song_start + bar                       # one bar count-in
            if sing:
                k = math.ceil((t - song_start) / bar - 1e-6)
                t = song_start + k * bar + 0.05
            tease = sc.get("kind") == "sing" and seg["kind"] == "hello"      # the chorus, 3-4 s, inside the cold open
            if tease:
                tease_start = t if tease_start is None else tease_start
                t = tease_start + math.ceil((t - tease_start) / (bar / 2) - 1e-6) * bar / 2
            if sc.get("kind") == "answer":
                sfx.add(music.sfx("chime"), t - 0.15, 0.7)
            vm = line_mood(seg["kind"], sc.get("kind", ""), mood)
            if dub:
                row = dub["lines"][si][ci]
                t, vend, hold0 = row[:3]
                nxt = dub["lines"][si][ci + 1][0] if ci + 1 < len(dub["lines"][si]) else hold0
                room = max(hold0, nxt) - t - .05 if sc.get("kind") != "question" else (vend - t) + .4 * (hold0 - vend)
                _, ws = speak(sc, t, vm, room)
                dur = vend - t
            else:
                dur, ws = speak(sc, t, vm)
            hold = t + dur
            if sc.get("kind") == "question":
                pause = min(OPEN_PAUSE, b["pause"]) if seg["kind"] == "hello" else b["pause"]
                for k in range(int(pause)):
                    sfx.add(music.sfx("tick"), hold + 0.5 + k, 0.8)
                hold += pause
            elif tease:
                hold += 0.1
            elif not sing:
                hold += 0.32 + (0.15 if sc["text"].rstrip().endswith(("!", "?", ".")) else 0.0)
                if voice_mood in ("bedtime", "story"):
                    hold += 0.2
            if dub:
                hold = hold0
            reveal = row[3] if dub and len(row) > 3 else _reveal_times(sc.get("card"), ws, t, dur)
            line_times.append([round(t, 3), round(t + dur, 3), round(hold, 3), [round(r, 3) for r in reveal]])
            for r in reveal:
                sfx.add(music.sfx("pop", int(r * 100)), r, 0.6)
            scenes_tl.append({"seg": si, "idx": ci, "speaker": sc["speaker"], "start": round(t, 3),
                              "voice_end": round(t + dur, 3), "end": round(hold, 3), "kind": sc.get("kind", "line"),
                              "words": ws, "reveal": [round(r, 3) for r in reveal], "sing": sing or tease})
            t = hold
            if tease:
                tease_end = t
        if song_start is not None:
            end_bar = math.ceil((t - song_start) / bar) + 1
            regions.append({"start": seg_start, "end": song_start, "kind": "bed", "mood": seg_mood})
            regions.append({"start": song_start, "end": song_start + end_bar * bar, "kind": "song", "bars": end_bar,
                            "mood": mood})
            t = max(t, song_start + end_bar * bar)
            sfx.add(music.sfx("yay"), t - 0.6, 0.5)
        elif tease_start is not None:
            regions += [{"start": seg_start, "end": tease_start, "kind": "bed", "mood": seg_mood, "seg": seg["kind"]},
                        {"start": tease_start, "end": tease_end, "kind": "tease", "mood": mood,
                         "bars": math.ceil((tease_end - tease_start) / bar) + 1},
                        {"start": tease_end, "end": t, "kind": "bed", "mood": seg_mood, "seg": seg["kind"]}]
        else:
            regions.append({"start": seg_start, "end": t, "kind": "bed", "mood": seg_mood, "seg": seg["kind"]})
        segs_tl.append({"title": seg["title"], "kind": seg["kind"], "set": seg.get("set"), "start": round(seg_start, 3),
                        "end": round(t, 3), "lines": line_times})        # lines: what a dub is fitted into
        log(f"Voiced segment {si + 1}/{len(script['segments'])} '{seg['title']}' → {t / 60:.1f} min")

    outro = music.theme(channel, slow=True)
    regions.append({"start": t + 0.3, "end": t + 0.3 + len(outro) / SR, "kind": "outro"})
    total = t + 0.3 + len(outro) / SR + 0.5
    n = int(total * SR)

    # ---- music
    mus = np.zeros((n, 2), np.float32)               # music is stereo
    level = float(settings.get("music_level", 0.16)) if settings.get("music", True) else 0.0

    def put(x: np.ndarray, at: float, gain: float, fade: float = 0.35):
        i = int(at * SR)
        x = x[: max(0, n - i)].copy()
        if x.ndim == 1:
            x = np.stack([x, x], axis=1)
        f = min(len(x) // 2, int(fade * SR))
        if f:
            x[:f] *= np.linspace(0, 1, f)[:, None]
            x[-f:] *= np.linspace(1, 0, f)[:, None]
        mus[i:i + len(x)] += x * gain

    if jingle is not None:
        put(jingle, 0, 0.9, 0.01)
    elif regions and regions[0]["start"] <= 0.35 and settings.get("hook_sound", True):
        regions[0] = {**regions[0], "start": 0.0, "hook": True}      # the music is already playing at frame 1
    put(outro, regions[-1]["start"], 0.8, 0.05)
    for r in regions:
        dur = r["end"] - r["start"]
        if dur <= 0.3 or r["kind"] in ("theme", "outro") or not level:
            continue
        if r["kind"] in ("song", "tease"):
            x = music.song_bed(r["mood"], seed, r["bars"], tempo)
            if r["kind"] == "tease":                       # the same tune as the episode's song, cut to the chorus
                x = x[: int(dur * SR)]
            put(x, r["start"], min(0.6, level * 3.2), 0.05 if r["kind"] == "song" else 0.15)
        else:
            g = level * (1.5 if r.get("seg") == "movement" else 0.6 if r["mood"] in ("calm", "bedtime") else 1.0)
            put(music.bed(r["mood"], seed + str(int(r["start"])), dur + 0.4, tempo if r["mood"] not in ("calm", "bedtime") else 1.0),
                r["start"], g, 0.02 if r.get("hook") else 0.35)

    v = voice.buf[:n]
    if len(v) < n:
        v = np.concatenate([v, np.zeros(n - len(v), np.float32)])
    v = voice_chain(v)
    peak = float(np.max(np.abs(v)) or 1)
    v = v / peak * 0.85
    # duck music under speech (50 ms envelope)
    env = np.abs(v)
    k = int(0.05 * SR)
    env = np.convolve(env, np.ones(k) / k, mode="same")
    duck = 1 - 0.55 * np.clip(env / 0.04, 0, 1)
    for r in regions:                               # songs and jingles are not ducked
        if r["kind"] in ("song", "tease", "theme", "outro"):
            i0, i1 = int(r["start"] * SR), int(r["end"] * SR)
            duck[i0:i1] = np.maximum(duck[i0:i1], 0.8)
    s = sfx.buf[:n]
    if len(s) < n:
        s = np.concatenate([s, np.zeros(n - len(s), np.float32)])
    mix = (v + s)[:, None] + mus * duck[:, None]          # voice + effects in the centre, music in stereo
    mix = mix / (float(np.percentile(np.abs(mix), 99.95)) or 1) * 0.9
    mix = np.tanh(mix * 1.15) / np.tanh(1.15) * 0.97      # soft limiter: no harsh peaks, fuller loudness
    pcm = (mix * 32767).astype(np.int16)                  # interleaved L R
    with wave.open(str(out_wav), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())

    # mouth openness per video frame from the voice track
    hop = SR / fps
    frames = int(total * fps) + 1
    mouth = np.zeros(frames, np.float32)
    for f in range(frames):
        i = int(f * hop)
        seg_ = v[i:i + int(hop)]
        if len(seg_):
            mouth[f] = float(np.sqrt(np.mean(seg_ ** 2)))
    ref = float(np.percentile(mouth[mouth > 0.003], 90)) if np.any(mouth > 0.003) else 1.0
    mouth = np.clip(mouth / (ref or 1), 0, 1)
    return {"tight": tight, "over": over, "wav": str(out_wav), "duration": total, "scenes": scenes_tl, "segments": segs_tl, "mouth": mouth,
            "jingle": jingle_len, "outro_start": regions[-1]["start"], "engines": sorted(engines),
            "song_regions": [{**r, "beat": music.bar_seconds("excited" if mood == "excited" else "playful", tempo) / 4}
                             for r in regions if r["kind"] == "song"]}
