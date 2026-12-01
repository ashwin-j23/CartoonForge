"""Titles/tags must not promise a skill (colors, counting, ABC...) the episode doesn't contain."""
from app.kids.meta import unfounded


def _script(*lines):
    return {"segments": [{"title": "Frogs", "scenes": [{"text": t} for t in lines]}]}


def test_flags_promises_the_episode_does_not_keep():
    frogs = _script("Hop like a frog!", "Frogs live by the river.")
    assert unfounded("Why Do Frogs Jump? Learn Colors | Counting Song", frogs) == ["colors", "counting"]
    assert unfounded("Jungle Animals for Toddlers", frogs) == []


def test_allows_promises_the_episode_keeps():
    s = _script("What color is the frog? Green!", "Let's count: one, two, three frogs.")
    assert unfounded("Learn Colors and Counting with Frogs", s) == []


def test_old_fable_words_never_reach_a_kids_title():
    from app.kids.meta import plain_words
    assert plain_words("The Clever Cock Fox Story") == "The Clever Rooster Fox Story"
    assert plain_words("two cocks crow") == "two roosters crow"
    assert plain_words("Peacock and the cockatoo") == "Peacock and the cockatoo"
