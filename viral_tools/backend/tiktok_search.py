"""Search TikTok's rendered video results using a TIKTOK_COOKIES export."""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit


TIKTOK_PLAYBACK_HOSTS = frozenset({
    "v16-webapp-prime.tiktok.com",
    "webapp-sg.tiktok.com",
})
_PLAYBACK_URL_MAX_AGE_SECONDS = 30 * 60
_for_you_playback_urls: dict[str, tuple[str, float]] = {}
_for_you_playback_lock = threading.Lock()


def _load_backend_env() -> None:
    path = Path(__file__).with_name(".env")
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        if value:
            os.environ.setdefault(key.strip(), value)


_load_backend_env()


def parse_cookie_secret(raw: str) -> list[dict]:
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("TIKTOK_COOKIES is empty")

    candidates = [raw]
    if re.fullmatch(r"[A-Za-z0-9+/=_-]+", raw) and len(raw) >= 16:
        try:
            decoded = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8").strip()
            candidates.insert(0, decoded)
        except (UnicodeDecodeError, ValueError):
            pass

    for text in candidates:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
        cookies = data if isinstance(data, list) else (
            data.get("cookies")
            if isinstance(data, dict) and isinstance(data.get("cookies"), list)
            else []
        )
        normalized = []
        for cookie in cookies:
            if not isinstance(cookie, dict) or not cookie.get("name") or "value" not in cookie:
                continue
            item = {
                "name": str(cookie["name"]),
                "value": str(cookie["value"]),
                "domain": str(cookie.get("domain") or ".tiktok.com"),
                "path": str(cookie.get("path") or "/"),
            }
            if cookie.get("expires"):
                try:
                    item["expires"] = float(cookie["expires"])
                except (TypeError, ValueError):
                    pass
            for flag in ("httpOnly", "secure"):
                if flag in cookie:
                    item[flag] = bool(cookie[flag])
            if cookie.get("sameSite") in ("Strict", "Lax", "None"):
                item["sameSite"] = cookie["sameSite"]
            normalized.append(item)
        if normalized:
            return normalized

        netscape = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            fields = line.split("\t")
            if len(fields) >= 7:
                try:
                    expires = float(fields[4])
                except ValueError:
                    expires = -1
                netscape.append({
                    "domain": fields[0],
                    "path": fields[2],
                    "secure": fields[3].upper() == "TRUE",
                    "expires": expires,
                    "name": fields[5],
                    "value": fields[6],
                })
        if netscape:
            return netscape

    raise ValueError("TIKTOK_COOKIES must be Playwright JSON or Netscape cookie data")


def cookie_secret_status() -> dict:
    raw = os.environ.get("TIKTOK_COOKIES", "")
    if not raw:
        return {"configured": False, "valid": False, "cookie_count": 0, "error": "missing"}
    try:
        cookies = parse_cookie_secret(raw)
        session_names = {"sessionid", "sessionid_ss", "tt-target-idc"}
        return {
            "configured": True,
            "valid": True,
            "cookie_count": len(cookies),
            "session_cookie_present": any(c["name"].lower() in session_names for c in cookies),
            "error": "",
        }
    except ValueError as exc:
        return {
            "configured": True,
            "valid": False,
            "cookie_count": 0,
            "error": str(exc),
        }


def _iter_video_records(value):
    if isinstance(value, dict):
        video_id = str(value.get("id") or "")
        video = value.get("video") or {}
        author = value.get("author") or {}
        stats = value.get("stats") or {}
        if video_id.isdigit() and isinstance(video, dict) and (
            value.get("desc") is not None or value.get("description") is not None
        ):
            author_name = str(author.get("uniqueId") or author.get("nickname") or "")
            yield {
                "id": video_id,
                "url": f"https://www.tiktok.com/@{author_name}/video/{video_id}",
                "title": str(value.get("desc") or value.get("description") or "").strip(),
                "author": author_name,
                "thumbnail": video.get("cover") or video.get("dynamicCover") or "",
                "duration": video.get("duration") or 0,
                "views": stats.get("playCount") or 0,
                "likes": stats.get("diggCount") or 0,
                "comments": stats.get("commentCount") or 0,
                "createTime": value.get("createTime"),
                "textLanguage": value.get("textLanguage") or "",
                "isAd": bool(value.get("isAd")),
            }, str(video.get("playAddr") or video.get("downloadAddr") or "")
        for child in value.values():
            yield from _iter_video_records(child)
    elif isinstance(value, list):
        for child in value:
            yield from _iter_video_records(child)


def _iter_videos(value):
    for item, _media_url in _iter_video_records(value):
        yield item


def _collect_hydration_videos(payload: dict, items: dict[str, dict]) -> None:
    for item, media_url in _iter_video_records(payload):
        if item["title"]:
            items.setdefault(item["id"], item)
            _remember_for_you_playback_url(item["id"], media_url)


def _remember_for_you_playback_url(video_id: str, media_url: str) -> None:
    try:
        parsed = urlsplit(media_url)
    except ValueError:
        return
    if (
        parsed.scheme != "https"
        or parsed.hostname not in TIKTOK_PLAYBACK_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return
    expiration = parse_qs(parsed.query).get("expire", [None])[0]
    ttl = _PLAYBACK_URL_MAX_AGE_SECONDS
    if expiration and expiration.isdigit():
        ttl = min(ttl, int(expiration) - int(time.time()) - 60)
    if ttl <= 0:
        return
    cached_at = time.time()
    with _for_you_playback_lock:
        expired_ids = [
            cached_id
            for cached_id, (_url, expires_at) in _for_you_playback_urls.items()
            if expires_at <= cached_at
        ]
        for cached_id in expired_ids:
            del _for_you_playback_urls[cached_id]
        _for_you_playback_urls[video_id] = (media_url, cached_at + ttl)


def cached_for_you_media_url(video_id: str) -> str | None:
    """Return a short-lived URL captured from the authenticated For You response."""
    with _for_you_playback_lock:
        cached = _for_you_playback_urls.get(video_id)
        if cached is None:
            return None
        media_url, expires_at = cached
        if expires_at <= time.time():
            del _for_you_playback_urls[video_id]
            return None
        return media_url


def _ingest_page_hydration(page, items: dict[str, dict], playwright_error) -> None:
    try:
        state_text = page.locator(
            "script#__UNIVERSAL_DATA_FOR_REHYDRATION__"
        ).text_content(timeout=1000)
    except playwright_error:
        return
    if not state_text:
        return
    try:
        payload = json.loads(state_text)
    except json.JSONDecodeError:
        return
    if isinstance(payload, dict):
        _collect_hydration_videos(payload, items)


def _reject_human_verification(page) -> None:
    page_text = page.locator("body").inner_text().lower()
    markers = ("drag the slider", "fit the puzzle", "captcha", "security verification")
    if any(marker in page_text for marker in markers):
        raise RuntimeError(
            "TikTok requires human verification; automated search stopped without returning unrelated clips"
        )


def search_videos(queries: list[str], limit: int = 30, timeout_ms: int = 30000) -> list[dict]:
    if not queries or not any(str(query).strip() for query in queries):
        raise ValueError("At least one TikTok search query is required")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("Playwright is not installed") from exc

    status = cookie_secret_status()
    if not status["configured"]:
        raise RuntimeError("TIKTOK_COOKIES is not configured")
    if not status["valid"]:
        raise RuntimeError("TIKTOK_COOKIES is invalid: " + status["error"])

    cookies = parse_cookie_secret(os.environ["TIKTOK_COOKIES"])
    items: dict[str, dict] = {}
    clean_queries = list(dict.fromkeys(str(query).strip() for query in queries if str(query).strip()))

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(locale="en-US", viewport={"width": 1280, "height": 900})
        context.add_cookies(cookies)
        page = context.new_page()

        def on_response(response):
            if "/search/" not in response.url:
                return
            try:
                payload = response.json()
            except Exception:
                return
            for item in _iter_videos(payload):
                if item["title"]:
                    items.setdefault(item["id"], item)

        page.on("response", on_response)
        try:
            for query in clean_queries:
                url = "https://www.tiktok.com/search/video?q=" + quote(query)
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                page.wait_for_timeout(2500)
                _reject_human_verification(page)

                for _ in range(4):
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    page.wait_for_timeout(900)
                    if len(items) >= limit:
                        break

                dom_items = page.evaluate(
                    """
                    () => Array.from(document.querySelectorAll('a[href*="/video/"]')).map((link) => {
                      const href = link.href;
                      const match = href.match(/tiktok\\.com\\/@([^/]+)\\/video\\/(\\d+)/);
                      const card = link.closest('[data-e2e*="search"]') || link.closest('article') || link.parentElement;
                      const text = card ? String(card.innerText || card.textContent).replace(/\\s+/g, " ").trim() : "";
                      return match ? { id: match[2], author: match[1], url: href, title: text.slice(0, 220) } : null;
                    }).filter(Boolean)
                    """
                )
                for item in dom_items:
                    title = str(item.get("title") or "").strip()
                    video_id = str(item.get("id") or "")
                    if video_id and title and video_id not in items:
                        items[video_id] = {
                            "id": video_id,
                            "url": item["url"],
                            "title": title,
                            "author": item.get("author") or "",
                            "thumbnail": "",
                            "duration": 0,
                            "views": 0,
                            "likes": 0,
                            "comments": 0,
                            "createTime": None,
                        }
                if len(items) >= limit:
                    break
        finally:
            browser.close()

    results = list(items.values())[:limit]
    if not results:
        raise RuntimeError(
            "TikTok search loaded but returned no video metadata; check cookies or try again later"
        )
    return results


def fetch_for_you(
    limit: int = 40, timeout_ms: int = 30000, max_scrolls: int = 8
) -> list[dict]:
    if limit < 1:
        raise ValueError("For You limit must be positive")
    if not 0 <= max_scrolls <= 8:
        raise ValueError("For You scroll depth must be between 0 and 8")
    try:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
    except ImportError as exc:
        raise RuntimeError("Playwright is not installed") from exc

    status = cookie_secret_status()
    if not status["configured"]:
        raise RuntimeError("TIKTOK_COOKIES is not configured")
    if not status["valid"]:
        raise RuntimeError("TIKTOK_COOKIES is invalid: " + status["error"])

    items: dict[str, dict] = {}
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(locale="en-US", viewport={"width": 1280, "height": 900})
            context.add_cookies(parse_cookie_secret(os.environ["TIKTOK_COOKIES"]))
            page = context.new_page()

            def on_response(response):
                if "/api/recommend/item_list" not in response.url:
                    return
                try:
                    payload = response.json()
                except Exception:
                    return
                for item, media_url in _iter_video_records(payload):
                    if item["title"]:
                        items.setdefault(item["id"], item)
                        _remember_for_you_playback_url(item["id"], media_url)

            page.on("response", on_response)
            try:
                page.goto("https://www.tiktok.com/foryou", wait_until="domcontentloaded", timeout=timeout_ms)
                page.wait_for_timeout(2500)
                _reject_human_verification(page)
                _ingest_page_hydration(page, items, PlaywrightError)
                for _ in range(max_scrolls):
                    page.mouse.wheel(0, 850)
                    page.wait_for_timeout(1200)
                    _reject_human_verification(page)
                    _ingest_page_hydration(page, items, PlaywrightError)
                    if len(items) >= limit:
                        break
            finally:
                browser.close()
    except PlaywrightError as exc:
        raise RuntimeError(f"TikTok For You failed: {exc}") from exc

    results = []
    for item in items.values():
        published_at = None
        try:
            published_at = datetime.fromtimestamp(
                int(item["createTime"]), timezone.utc
            ).isoformat()
        except (TypeError, ValueError, OverflowError):
            pass
        author = item["author"]
        results.append({
            "id": item["id"],
            "webVideoUrl": item["url"],
            "text": item["title"],
            "textLanguage": item.get("textLanguage") or "",
            "authorMeta": {"name": author, "nickName": author},
            "videoMeta": {
                "duration": item["duration"],
                "coverUrl": item["thumbnail"],
            },
            "playCount": item["views"],
            "diggCount": item["likes"],
            "commentCount": item["comments"],
            "createTimeISO": published_at,
            "hashtags": [],
            "isAd": item.get("isAd", False),
        })
        if len(results) >= limit:
            break
    if not results:
        raise RuntimeError(
            "For You feed returned no complete video metadata; no unrelated clips were used"
        )
    return results
