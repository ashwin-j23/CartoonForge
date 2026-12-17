"""Planner: what the next episode should be.

Balances the mix (every kind of child: counting, stories, bedtime, science, feelings, the world…), learns from
analytics (categories with higher average view % get more slots, but never all of them — variety is what keeps a
family subscribed), follows the world calendar (festivals and awareness days from every continent) and never
repeats a topic.
"""
from __future__ import annotations

import random
from datetime import date, timedelta

from ..db import get_db
from ..llm.router import LLMError, complete_json
from ..settings import app_settings
from . import categories

# month, day, theme, category — fixed-date days kids everywhere can enjoy (movable feasts use the window below)
CALENDAR = [
    (1, 1, "Happy New Year around the world", "world"),
    (1, 24, "Lunar New Year: lanterns, dragons and dumplings", "world"),
    (2, 14, "Kindness cards: telling friends we care", "feelings"),
    (3, 8, "Amazing women inventors and explorers", "science"),
    (3, 14, "Holi: the festival of colours", "colors_shapes"),
    (3, 21, "Spring is here! Flowers, baby animals and rain", "animals"),
    (4, 7, "Healthy bodies: eat, sleep, play", "habits"),
    (4, 22, "Earth Day: caring for our planet", "science"),
    (5, 20, "World Bee Day: busy, buzzy bees", "animals"),
    (6, 5, "World Environment Day: trees, rivers and us", "science"),
    (6, 8, "World Oceans Day: friends under the sea", "animals"),
    (7, 20, "Moon landing day: let's go to the Moon", "space"),
    (7, 30, "Friendship Day: being a good friend", "feelings"),
    (8, 12, "World Elephant Day", "animals"),
    (9, 21, "International Day of Peace: kindness everywhere", "feelings"),
    (10, 4, "World Animal Day", "animals"),
    (10, 20, "Festivals of light: Diwali lamps and candles", "world"),
    (10, 31, "Friendly pumpkins and autumn leaves", "colors_shapes"),
    (11, 13, "World Kindness Day", "feelings"),
    (11, 20, "Children's Day: kids around the world", "world"),
    (11, 25, "Saying thank you: gratitude around the world", "feelings"),
    (12, 6, "Christmas bedtime story: Hoppy and the sleepy snowman", "bedtime"),
    (12, 9, "Counting Christmas presents under the tree, 1 to 10", "numbers"),
    (12, 10, "Winter festivals around the world", "world"),
    (12, 13, "Christmas freeze dance: jingle, stop and go!", "music_move"),
    (12, 16, "The little fir tree: a Christmas fable about sharing", "stories"),
    (12, 19, "Christmas colors: red, green, gold and white", "colors_shapes"),
    (12, 21, "The longest night: stars, moon and sleepy animals", "bedtime"),
    (12, 23, "Christmas Eve bedtime story: waiting for the morning", "bedtime"),
]

DEFAULT_WEIGHTS = {"numbers": 1.2, "abc": 1.2, "colors_shapes": 1.0, "animals": 1.3, "stories": 1.2, "bedtime": 1.0,
                   "science": 1.0, "space": 0.8, "dinosaurs": 0.8, "vehicles": 0.8, "habits": 0.9, "feelings": 1.0,
                   "world": 1.0, "music_move": 1.0, "puzzles": 0.6, "books": 1.3}


def upcoming(days: int = 45, today: date | None = None) -> list[dict]:
    today = today or date.today()
    out = []
    for m, d, theme, cat in CALENDAR:
        for y in (today.year, today.year + 1):
            try:
                when = date(y, m, d)
            except ValueError:
                continue
            if 0 <= (when - today).days <= days:
                out.append({"date": when.isoformat(), "theme": theme, "category": cat})
    return sorted(out, key=lambda x: x["date"])


def used_topics() -> set[str]:
    return {t.get("topic", "").lower() for t in get_db().query("topics", limit=2000)}


NAME_STOP = set("a an and the of in on to for with at is are be my our your his her hoppy hoppys hop bo bos mimi mimis pip "
                "pips zuzu zuzus nana owl telling tells story stories time bedtime kids toddlers preschool aesop fable "
                "folk tale japan africa west short part learn song songs".split())


def story_key(title: str) -> frozenset:
    """The words that make a story itself ('Hoppy and the Mountain Road | Storybook Classics' -> mountain, road)."""
    import re
    t = re.split(r"[|(#]", str(title or "").lower())[0].replace("'", "").replace("’", "")
    return frozenset(w for w in re.findall(r"[a-z]+", t) if w not in NAME_STOP and len(w) > 1)


def told_recently(topic: str, skip: str = "", days: int | None = None) -> str | None:
    """The episode that already told this story in the last `repeat_days` (or has it waiting to go out), else None."""
    key = story_key(topic)
    days = int(app_settings().get("repeat_days", 30) if days is None else days)
    if not key or days <= 0:
        return None
    since = (date.today() - timedelta(days=days)).isoformat()
    rows = get_db().query("episodes", in_={"status": ["planned", "writing", "scripted", "rendering", "review", "approved",
                                                      "publishing", "published"]}, limit=500, light=True)
    for e in rows:
        if e["id"] == skip or e.get("kind", "episode") not in (None, "episode") or e.get("language", "en") != "en":
            continue
        if e.get("status") == "published" and str(e.get("published_at") or "") < since:
            continue
        if story_key(e.get("topic")) == key:
            return e["id"]
    return None


def remember(topic: str, category: str, episode_id: str) -> None:
    get_db().insert("topics", {"topic": topic, "category": category, "episode_id": episode_id})


def weights() -> dict[str, float]:
    """Base mix x settings override x performance, damped. Performance is watch minutes per episode (reach x how long
    children stay): % watched alone made 17-view topics look best while the 2-3K-view stories looked weak."""
    s = app_settings()
    w = {**DEFAULT_WEIGHTS, **{k: float(v) for k, v in (s.get("category_mix") or {}).items()}}
    perf = get_db().get_setting("category_perf", {}) or {}
    key = "mins_per_ep" if perf and all("mins_per_ep" in p for p in perf.values()) else "avg_pct"
    if perf:
        avg = sum(p[key] for p in perf.values()) / len(perf) or 1
        for cid, p in perf.items():
            if cid in w and p.get("n", 0) >= 2:
                lo, hi, k = (0.5, 2.0, 0.5) if key == "mins_per_ep" else (0.6, 1.6, 0.7)
                w[cid] *= max(lo, min(hi, (max(p[key], 0.01) / avg) ** k))   # damped: variety always wins a slot
    recent = [e.get("category") for e in get_db().query("episodes", limit=6)]
    for i, cid in enumerate(recent):                     # don't run the same category back to back
        if cid in w:
            w[cid] *= 0.25 if i < 2 else 0.7
    return w


def _band(band_id: str, cat: dict) -> str:
    """The channel's age band, or the category's nearest one when it has no episodes for that age."""
    return band_id if band_id in cat["bands"] else cat["bands"][min(1, len(cat["bands"]) - 1)]


def next_episode(band_id: str | None = None, category_id: str | None = None, topic: str | None = None,
                 publish_on: date | None = None) -> dict:
    s = app_settings()
    band_id = band_id or s.get("age_band", "preschool")
    used = used_topics()
    when = publish_on or date.today() + timedelta(days=3)
    if not category_id and not topic:
        for ev in upcoming(14, when - timedelta(days=7)):
            if ev["theme"].lower() not in used and not told_recently(ev["theme"]) and band_id in categories.get(ev["category"])["bands"]:
                return {"category": ev["category"], "topic": ev["theme"], "age_band": band_id, "why": f"Calendar: {ev['date']}"}
        if random.random() < float(s.get("trend_share", 0.6)):
            from . import trends
            tr = trends.next_trend(band_id)
            if tr:
                trends.mark_used(tr["id"], "")
                why = f"Trending ({tr['score']}): {tr.get('why', '')}"[:200]
                return {"category": tr["category"], "topic": tr["topic"], "age_band": _band(band_id, categories.get(tr["category"])),   # one audience, not the trend's
                        "why": why, "angle": tr.get("angle", "")}
    if not category_id:
        pool = [c for c in categories.for_band(band_id)] or categories.CATEGORIES
        w = weights()
        category_id = random.choices([c["id"] for c in pool], [w.get(c["id"], 1.0) for c in pool])[0]
    cat = categories.get(category_id)
    band_id = _band(band_id, cat)
    if not topic:
        fresh = [t for t in cat["topics"] if t.lower() not in used and not told_recently(t)]
        topic = random.choice(fresh) if fresh else _new_topic(cat, band_id, used)
    return {"category": category_id, "topic": topic, "age_band": band_id, "why": "Balanced mix"}


def _new_topic(cat: dict, band_id: str, used: set[str]) -> str:
    try:
        data, _ = complete_json(
            "You plan episodes for a gentle educational kids channel watched worldwide. JSON only.",
            f"Category: {cat['name']}. Ages: {band_id}. Already made: {sorted(used)[-60:]}.\n"
            "Suggest 8 NEW episode topics (evergreen, globally relatable, concrete, child-safe). "
            "Return {\"topics\": [str]}", temperature=0.9, max_tokens=800)
        for t in data.get("topics") or []:
            if str(t).lower() not in used:
                return str(t)[:90]
    except (LLMError, ValueError):
        pass
    return random.choice(cat["topics"]) + f" (part {len([u for u in used if cat['topics'][0].lower()[:12] in u]) + 2})"
