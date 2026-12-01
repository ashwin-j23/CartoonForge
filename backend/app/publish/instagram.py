"""Instagram Reels via the Instagram API with Instagram Login (graph.instagram.com).

Setup (once, by the account owner): a Meta app with the Instagram product ("API setup with Instagram login"), the
Instagram professional account added as an Instagram tester and the invite accepted in the app, then "Generate token"
in the app dashboard. The token goes in Settings -> Keys -> IG_ACCESS_TOKEN. It lasts 60 days; refresh() renews it
(the worker does so weekly), so it never runs out while the worker runs.

Posting is two calls: a REELS container from a public video URL (Instagram downloads it), then media_publish once the
container is FINISHED. Instagram allows 100 API posts a day per account.
"""
from __future__ import annotations

import time

import httpx

from ..settings import save_secrets, secret

API = "https://graph.instagram.com/v21.0"
KEY = "IG_ACCESS_TOKEN"


def token() -> str:
    return secret(KEY)


def _get(path: str, **params) -> dict:
    r = httpx.get(f"{API}/{path}", params={**params, "access_token": token()}, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram {r.status_code}: {r.text[:300]}")
    return r.json()


def me() -> dict:
    """{'id', 'username', 'account_type'} of the connected account."""
    return _get("me", fields="user_id,username,account_type")


def refresh() -> bool:
    """Swap the long-lived token for a fresh 60-day one (allowed once it is 24 h old)."""
    if not token():
        return False
    r = httpx.get("https://graph.instagram.com/refresh_access_token",
                  params={"grant_type": "ig_refresh_token", "access_token": token()}, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram token refresh {r.status_code}: {r.text[:200]}")
    new = r.json().get("access_token")
    if new:
        save_secrets({KEY: new})
    return bool(new)


def post_reel(video_url: str, caption: str, wait_s: int = 600) -> dict:
    """Publish a Reel from a public MP4 URL. Returns {'id', 'permalink'}."""
    m = me()
    uid = m.get("user_id") or m.get("id")
    r = httpx.post(f"{API}/{uid}/media", timeout=60, data={
        "media_type": "REELS", "video_url": video_url, "caption": caption[:2200], "share_to_feed": "true",
        "access_token": token()})
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram container {r.status_code}: {r.text[:300]}")
    cid = r.json()["id"]
    t0 = time.time()
    while True:                                      # Instagram downloads and transcodes the video first
        st = _get(cid, fields="status_code,status")
        code = st.get("status_code")
        if code == "FINISHED":
            break
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram could not process the video: {st.get('status', code)}")
        if time.time() - t0 > wait_s:
            raise RuntimeError("Instagram is still processing the video (try again later)")
        time.sleep(10)
    r = httpx.post(f"{API}/{uid}/media_publish", timeout=60, data={"creation_id": cid, "access_token": token()})
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram publish {r.status_code}: {r.text[:300]}")
    mid = r.json()["id"]
    try:
        link = _get(mid, fields="permalink").get("permalink")
    except Exception:  # noqa: BLE001
        link = None
    return {"id": mid, "permalink": link}
