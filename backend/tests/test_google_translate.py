"""Google Translate is the dubs' backup translator: only when the AI can't, names kept, never past the free allowance."""
import pytest

from app.kids import google_translate as gt, meta
from app.llm.router import LLMBusy


class _DB:
    def __init__(self, used=0): self.v = {gt._month(): used}
    def get_setting(self, k, d=None): return self.v.get(k, d)
    def set_setting(self, k, v): self.v[k] = v


class _R:
    status_code, text = 200, ""
    def __init__(self, texts): self.t = texts
    def json(self): return {"data": {"translations": [{"translatedText": x} for x in self.t]}}


@pytest.fixture
def google(monkeypatch):
    db, sent = _DB(), []
    monkeypatch.setattr(gt, "secret", lambda k: "test-key")
    monkeypatch.setattr(gt, "get_db", lambda: db)

    def post(url, headers=None, json=None, **k):
        sent.append({"url": url, **json})
        return _R([q.replace("Hello", "Hola") for q in json["q"]])
    monkeypatch.setattr(gt.httpx, "post", post)
    return db, sent


def test_names_are_protected_and_text_comes_back_clean(google):
    db, sent = google
    assert gt.translate(["Hello Hoppy & Bo!", "Hello <you>\nHello"], "es") == ["Hola Hoppy & Bo!", "Hola <you>\nHola"]
    assert '<span translate="no">Hoppy</span>' in sent[0]["q"][0] and "key" not in sent[0]["url"]
    gt.translate(["Hello Hoppy"], "hi")
    assert "span" not in sent[1]["q"][0]                                   # Hindi writes the names its own way
    assert db.v[gt._month()] == 45


def test_long_scripts_go_in_small_requests_in_order(google):
    texts = [f"Hello {i}" for i in range(230)]
    assert gt.translate(texts, "id") == [f"Hola {i}" for i in range(230)] and len(google[1]) == 3


def test_it_stops_before_the_free_allowance_ends(google, monkeypatch):
    monkeypatch.setattr(gt, "get_db", lambda: _DB(gt.MONTH_CHARS - 3))
    with pytest.raises(LLMBusy):
        gt.translate(["Hello"], "es")
    monkeypatch.setattr(gt, "get_db", lambda: _DB(gt.MONTH_CHARS))
    assert not gt.ready()


def _script():
    return {"age_band": "preschool", "characters": [{"name": "Wolfie"}], "segments": [
        {"kind": "story", "title": "Hello", "scenes": [{"text": "Hello Wolfie", "card": {"type": "word", "text": "Hello"}}, {"text": "Hello"}]}]}


def test_the_backup_is_used_only_when_asked_and_the_ai_is_busy(google, monkeypatch):
    def busy(*a, **k): raise LLMBusy("all busy")
    monkeypatch.setattr(meta, "complete_json", busy)
    with pytest.raises(LLMBusy):
        meta.translate_script(_script(), "es")
    seg = meta.translate_script(_script(), "es", backup=True)["segments"][0]
    assert [x["text"] for x in seg["scenes"]] == ["Hola Wolfie", "Hola"] and seg["title"] == "Hola" == seg["scenes"][0]["card"]["text"]
    google[1].clear()
    monkeypatch.setattr(meta, "complete_json", lambda *a, **k: ({"title": "T", "lines": ["a", "b"]}, "ai"))
    assert [x["text"] for x in meta.translate_script(_script(), "es", backup=True)["segments"][0]["scenes"]] == ["a", "b"]
    assert google[1] == []                                                 # the AI answered: Google isn't called


def test_a_busy_dub_goes_to_google_after_the_ai_had_its_chance(monkeypatch):
    from app import dubs
    import app.pipeline as pl
    used = []
    monkeypatch.setattr(dubs, "app_settings", lambda: {})
    monkeypatch.setattr(pl, "log", lambda *a, **k: None)
    for name, fn in {"clear_stuck": lambda log: [], "tidy_schedule": lambda log: 0, "paused": lambda: False, "stranded": lambda: [],
                     "due": lambda: [("e", "id")], "upload_shorts": lambda *a: [], "short_days": lambda: [], "_ai_back": lambda left: False}.items():
        monkeypatch.setattr(dubs, name, fn)
    monkeypatch.setattr(dubs.google_translate, "ready", lambda: True)
    monkeypatch.setattr(dubs, "make", lambda *a, backup=False, **k: used.append(backup) or (
        {"status": "published"} if backup else {"status": "planned", "error": "Waiting: the AI translator (busy)"}))
    assert dubs.run(3600) == ["e:id:published"] and used == [False, True]
