from app.pipeline import full_episode_link


def test_short_links_to_its_live_episode():
    parent = {"youtube": {"id": "abc123XYZ00"}, "meta": {"title": "The Clever Fox & the Rooster"}}
    out = full_episode_link("Watch with Hoppy!", parent)
    assert out.startswith("▶ Full episode: The Clever Fox & the Rooster https://youtu.be/abc123XYZ00")
    assert out.endswith("Watch with Hoppy!")
    assert full_episode_link(out, parent) == out          # never added twice


def test_no_link_before_the_episode_is_on_youtube():
    assert full_episode_link("Watch!", {"meta": {"title": "x"}}) == "Watch!"
    assert full_episode_link("Watch!", None) == "Watch!"
