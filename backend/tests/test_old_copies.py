"""An old copy of an episode must never sit public (or scheduled) next to the current one."""
from app.publish import youtube


class R:
    def __init__(self, j): self.j = j
    def json(self): return self.j
    def raise_for_status(self): pass


def _v(vid, title, privacy, publish_at=None, dur="PT10M"):
    st = {"privacyStatus": privacy, **({"publishAt": publish_at} if publish_at else {})}
    return {"id": vid, "snippet": {"title": title}, "status": st, "contentDetails": {"duration": dur}}


def test_old_public_or_scheduled_copies_are_hidden_and_the_current_one_kept(monkeypatch):
    vids = [_v("NEW", "Feathery Friend 🪶", "private", "2026-12-03T13:00:00Z"),
            _v("OLD", "Feathery Friend 🪶", "public"),
            _v("OLD2", "Feathery Friend", "private", "2026-12-01T13:00:00Z"),
            _v("KEPT", "Feathery Friend", "private"),                   # private, unscheduled: left alone
            _v("SHORT", "Feathery Friend", "public", dur="PT40S"),      # a Short of it: left alone
            _v("OTHER", "Belling the Cat", "public")]

    def get(url, **k):
        if "channels" in url:
            return R({"items": [{"contentDetails": {"relatedPlaylists": {"uploads": "UU"}}}]})
        if "playlistItems" in url:
            return R({"items": [{"contentDetails": {"videoId": v["id"]}} for v in vids]})
        return R({"items": vids})
    monkeypatch.setattr(youtube, "_access_token", lambda t="": "tok")
    monkeypatch.setattr(youtube.httpx, "get", get)
    hidden = []
    monkeypatch.setattr(youtube, "update_video", lambda vid, tok="", **k: hidden.append((vid, k)))
    out = youtube.hide_old_copies({"NEW": "Feathery Friend 🪶", "GONE": "Belling the Cat"})
    assert [h[0] for h in hidden] == ["OLD", "OLD2"] and all(h[1] == {"privacy": "private"} for h in hidden)
    assert [o["id"] for o in out] == ["OLD", "OLD2"]          # Belling's tracked copy isn't on YouTube: never touched


def test_titles_without_latin_letters_never_count_as_the_same_episode(monkeypatch):
    vids = [_v("A", "हॉपी और दोस्त", "private", "2026-12-03T13:00:00Z"), _v("B", "माउस हाउस", "public")]

    def get(url, **k):
        if "channels" in url:
            return R({"items": [{"contentDetails": {"relatedPlaylists": {"uploads": "UU"}}}]})
        if "playlistItems" in url:
            return R({"items": [{"contentDetails": {"videoId": v["id"]}} for v in vids]})
        return R({"items": vids})
    monkeypatch.setattr(youtube, "_access_token", lambda t="": "tok")
    monkeypatch.setattr(youtube.httpx, "get", get)
    monkeypatch.setattr(youtube, "update_video", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not hide")))
    assert youtube.hide_old_copies({"A": "हॉपी और दोस्त"}) == []


def test_series_playlist_link_goes_under_the_first_paragraph_once():
    d = "A gentle fable.\n\n0:00 Start\n1:00 Song"
    out = youtube.playlist_link(d, "PL1", "More: Storybook")
    assert out.split("\n\n")[1] == "▶ More: Storybook: https://www.youtube.com/playlist?list=PL1"
    assert youtube.playlist_link(out, "PL2", "x") == out
    assert youtube.playlist_link("Only one paragraph", "PL1", "M").endswith("list=PL1")
