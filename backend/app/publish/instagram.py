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
from urllib.parse import urlencode

import httpx

from ..settings import save_secrets, secret

API = "https://graph.instagram.com/v21.0"
KEY = "IG_ACCESS_TOKEN"


SCOPES = "instagram_business_basic,instagram_business_content_publish"


def token() -> str:
    return secret(KEY)


def auth_url(redirect_uri: str, state: str) -> str:
    """Instagram's own sign-in (no Facebook Page needed). The Meta app can be shared with other projects: each
    Instagram account gets its own token, stored here only."""
    return "https://www.instagram.com/oauth/authorize?" + urlencode({
        "client_id": secret("IG_APP_ID"), "redirect_uri": redirect_uri, "response_type": "code",
        "scope": SCOPES, "state": state, "enable_fb_login": "0", "force_reauth": "true"})


def exchange_code(code: str, redirect_uri: str) -> dict:
    """Code -> short-lived token -> 60-day token. Returns {'token', 'user_id', 'username', 'account_type'}."""
    r = httpx.post("https://api.instagram.com/oauth/access_token", timeout=30, data={
        "client_id": secret("IG_APP_ID"), "client_secret": secret("IG_APP_SECRET"), "grant_type": "authorization_code",
        "redirect_uri": redirect_uri, "code": code})
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram sign-in {r.status_code}: {r.text[:200]}")
    short = r.json()["access_token"]
    r = httpx.get("https://graph.instagram.com/access_token", timeout=30, params={
        "grant_type": "ig_exchange_token", "client_secret": secret("IG_APP_SECRET"), "access_token": short})
    if r.status_code >= 400:
        raise RuntimeError(f"Instagram long-lived token {r.status_code}: {r.text[:200]}")
    tok = r.json()["access_token"]
    me_ = httpx.get(f"{API}/me", timeout=30, params={"fields": "user_id,username,account_type", "access_token": tok}).json()
    return {"token": tok, **{k: me_.get(k) for k in ("user_id", "username", "account_type")}}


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
