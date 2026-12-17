"""The Lily Pond look: Croakaboo's own world, colours and light; the other looks stay exactly as they were."""
import pytest

from app import pipeline
from app.render import frame, palette, pond, sets, styles


@pytest.fixture(autouse=True)
def _classic_after():
    yield
    styles.set_style("classic")


def _script(topic, text="Hello", category="stories"):
    return {"topic": topic, "category": category, "segments": [{"scenes": [{"text": text}]}]}


def test_the_light_follows_the_story():
    assert pond.light_for(_script("Sleepy Bo", category="bedtime")) == "evening"
    assert pond.light_for(_script("The Red Boots", "Rain, rain! Jump in the puddle!")) == "rain"
    a = pond.light_for(_script("The Fox And The Grapes"))
    assert a in ("morning", "day", "golden") and a == pond.light_for(_script("The Fox And The Grapes"))


def test_every_village_set_draws_and_light_changes_it():
    assert pond.SETS <= set(sets.SETS)
    styles.set_style("lilypond", "day")
    for sid in sorted(pond.SETS):
        assert sets.background(sid, 320, 180).size == (320, 180)
    day = sets.background("meadow", 320, 180).tobytes()
    styles.set_style("lilypond", "evening")
    assert sets.background("meadow", 320, 180).tobytes() != day
    styles.set_style("classic")
    assert sets.background("meadow", 320, 180).tobytes() != day


def test_friends_are_bigger_only_in_this_look():
    near, usual = type("T", (), {"near": True})(), type("T", (), {"near": False})()
    assert frame._near(near, 2, None) > 1.3 and frame._near(near, 3, {"type": "word"}) == 1.0 == frame._near(usual, 1, None)


def test_it_has_its_own_palette_and_auto_never_picks_it():
    ep = {"category": "stories", "age_band": "preschool"}
    assert pipeline.palette_for(ep, {"art_style": "lilypond"}) == "croakaboo" in palette.PALETTES
    assert pipeline.palette_for(ep, {"art_style": "classic"}) != "croakaboo"
    assert all("lilypond" not in styles.for_band(b) for b in styles.ALL)
