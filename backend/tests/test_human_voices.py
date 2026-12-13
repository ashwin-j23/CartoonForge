"""Human (Gemini) voices: every character keeps one voice for the whole episode."""
import numpy as np

from app import tts
from app.render import audio
from app.kids import cast


def _script():
    return {"segments": [
        {"kind": "story", "scenes": [{"speaker": "hoppy", "text": "Hop to it!"},
                                     {"speaker": "sunny", "text": "Hello, sprouts!"},
                                     {"speaker": "hoppy", "text": "FAIL this line."}]},
        {"kind": "song", "scenes": [{"speaker": "sunny", "text": "La la la", "kind": "sing"}]}]}


def test_one_failed_line_sends_the_whole_character_back(monkeypatch):
    monkeypatch.setattr(tts, "gemini_ready", lambda: True)
    monkeypatch.setattr(cast, "human_voice", lambda sp, g=None: ("gemini:Puck", "note") if sp in cast.CAST else None)

    def fake(text, voice, rate, mood, persona=""):
        if "FAIL" in text:
            raise RuntimeError("Gemini TTS 500")
        return np.ones(tts.SR, np.float32) * .1, None
    monkeypatch.setattr(tts, "_gemini_tts", fake)
    out = audio.human_lines(_script(), {}, "playful", log=lambda m: None)
    assert {k[0] for k in out} == {"sunny"}                     # Hoppy failed once: all his lines stay Kokoro
    assert ("sunny", "La la la", "playful") in out              # sung lines use the same mood rule as the timeline
    assert ("sunny", "Hello, sprouts!", "story") in out


def test_no_key_or_quota_means_no_calls(monkeypatch):
    monkeypatch.setattr(tts, "gemini_ready", lambda: False)
    assert audio.human_lines(_script(), {}, "playful") == {}


def test_line_mood_matches_old_rule():
    assert audio.line_mood("story", "", "playful") == "story"
    assert audio.line_mood("calm", "", "playful") == "bedtime"
    assert audio.line_mood("movement", "", "playful") == "excited"
    assert audio.line_mood("hello", "sing", "bedtime") == "playful"
    assert audio.line_mood("learn", "", "bedtime") == "bedtime"


def test_main_cast_voices_are_all_different():
    vs = [c["human_voice"] for c in cast.CAST.values()]
    assert len(set(vs)) == len(vs)
    guests = {v for pool in cast.GUEST_HUMAN.values() for v in pool}
    assert not guests & set(vs)                                 # story characters never sound like the cast
