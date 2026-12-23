"""Read a local TikTok data export and enrich saved-video links with public metadata."""

from __future__ import annotations

import json
import os
import re
import statistics
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from tiktok_search import _iter_videos

PROFILE_TTL_SECONDS = 6 * 60 * 60
MAX_EXAMPLES = 15
_ALLOWED_HOSTS = {
    "tiktok.com",
    "www.tiktok.com",
    "m.tiktok.com",
    "tiktokv.com",
    "www.tiktokv.com",
}
_GENERIC_HASHTAGS = {
    "fyp", "foryou", "foryoupage", "viral", "trending", "tiktok",
    "xyzbca", "fy", "fypシ", "fypシ゚viral",
}
_VIDEO_ID_RE = re.compile(r"(?:/video/|/share/video/)(\d+)")
_HASHTAG_RE = re.compile(r"(?<![\w])#([\w\u00c0-\u024f]+)", re.UNICODE)


def _export_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    configured = os.environ.get("TIKTOK_DATA_PATH", "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[2] / "Private" / "user_data_tiktok.json"


def _video_id(link: str) -> str:
    parsed = urlsplit(link)
    if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_HOSTS:
        return ""
    match = _VIDEO_ID_RE.search(parsed.path)
    return match.group(1) if match else ""


def _validated_redirect(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_HOSTS:
        raise ValueError("TikTok video link redirected outside TikTok")
    return url


def _metadata_from_page(client: httpx.Client, link: str, expected_id: str) -> dict | None:
    url = _validated_redirect(link)
    for _ in range(6):
        response = client.get(url, follow_redirects=False)
        if response.is_redirect:
            location = response.headers.get("location")
            if not location:
                return None
            url = _validated_redirect(urljoin(str(response.url), location))
            continue
        response.raise_for_status()
        match = re.search(
            r'<script[^>]+id=["\']__UNIVERSAL_DATA_FOR_REHYDRATION__["\'][^>]*>(.*?)</script>',
            response.text,
            re.DOTALL,
        )
        if not match:
            return None
        payload = json.loads(match.group(1))
        return next(
            (item for item in _iter_videos(payload) if item["id"] == expected_id),
            None,
        )
    raise ValueError("Too many TikTok video redirects")


def fetch_favorites(path: str | Path | None = None) -> list[dict]:
    """Load every saved-video link from the local TikTok export, without opening Favorites."""
    data = json.loads(_export_path(path).read_text(encoding="utf-8"))
    rows = (
        data.get("Likes and Favorites", {})
        .get("Favorite Videos", {})
        .get("FavoriteVideoList", [])
    )
    if not isinstance(rows, list) or not rows:
        raise ValueError("TikTok export contains no Favorite Videos list")

    favorites = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        link = str(row.get("Link") or "").strip()
        video_id = _video_id(link)
        if not video_id or video_id in seen:
            continue
        seen.add(video_id)
        favorites.append({
            "id": video_id,
            "url": link,
            "title": "",
            "author": "",
            "views": None,
            "hashtags": [],
            "metadata_error": False,
        })

    if not favorites:
        raise ValueError("TikTok export contains no supported Favorite Videos links")

    headers = {"User-Agent": "Mozilla/5.0"}
    with httpx.Client(timeout=httpx.Timeout(12, connect=5), headers=headers) as client:
        for index, item in enumerate(favorites):
            try:
                metadata = _metadata_from_page(client, item["url"], item["id"])
            except (httpx.HTTPError, json.JSONDecodeError, ValueError):
                item["metadata_error"] = True
                metadata = None
            if metadata:
                caption = metadata.get("title", "").strip()
                item.update({
                    "url": metadata["url"],
                    "title": caption,
                    "author": metadata.get("author", ""),
                    "views": metadata.get("views"),
                    "hashtags": [tag.casefold() for tag in _HASHTAG_RE.findall(caption)],
                })
            elif not item["metadata_error"]:
                item["metadata_error"] = True
            if index + 1 < len(favorites):
                time.sleep(0.1)

    return favorites


def is_organic(item: dict) -> bool:
    """Reject ads and feed cards without a creator or a positive view count."""
    if not isinstance(item, dict) or item.get("isAd") or item.get("is_ad"):
        return False
    author = item.get("authorMeta") or {}
    creator = (
        item.get("author")
        or item.get("creator")
        or author.get("name")
        or author.get("nickName")
        or ""
    )
    views = item.get("views", item.get("playCount", 0))
    try:
        view_count = int(views or 0)
    except (TypeError, ValueError, OverflowError):
        view_count = 0
    return bool(str(creator).strip()) and view_count > 0


def taste_summary(items: list[dict]) -> dict:
    tags = Counter()
    creators = Counter()
    views = []
    for item in items:
        caption = str(item.get("title") or item.get("text") or "")
        for tag in item.get("hashtags") or _HASHTAG_RE.findall(caption):
            normalized = str(tag).strip().lstrip("#").casefold()
            if normalized and normalized not in _GENERIC_HASHTAGS:
                tags[normalized] += 1
        author = item.get("author") or ""
        if not author:
            author_meta = item.get("authorMeta") or {}
            author = author_meta.get("name") or author_meta.get("nickName") or ""
        if str(author).strip():
            creators[str(author).strip()] += 1
        try:
            count = int(item.get("views"))
        except (TypeError, ValueError, OverflowError):
            continue
        if count > 0:
            views.append(count)

    median_views = statistics.median(views) if views else None
    return {
        "favorite_count": len(items),
        "top_hashtags": [tag for tag, _ in tags.most_common(10)],
        "top_creators": [creator for creator, _ in creators.most_common(10)],
        "median_views": median_views,
    }


def _cached_profile(profile_path: Path, source_mtime_ns: int, now: float) -> dict | None:
    try:
        cached = json.loads(profile_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError):
        return None
    age = now - float(cached.get("cached_at", 0))
    if (
        age < 0
        or age >= PROFILE_TTL_SECONDS
        or cached.get("source_mtime_ns") != source_mtime_ns
        or not isinstance(cached.get("profile"), dict)
    ):
        return None
    return cached["profile"]


def load_taste_profile(
    cache_path: str | Path | None = None,
    source_path: str | Path | None = None,
    now: float | None = None,
) -> dict:
    source = _export_path(source_path)
    source_mtime_ns = source.stat().st_mtime_ns
    cache = Path(cache_path) if cache_path else Path(__file__).with_name(".tiktok_taste_cache.json")
    timestamp = time.time() if now is None else now
    cached = _cached_profile(cache, source_mtime_ns, timestamp)
    if cached is not None:
        return {**cached, "cache_hit": True, "cache_write_failed": False}

    favorites = fetch_favorites(source)
    summary = taste_summary(favorites)
    examples = [
        {"caption": item["title"][:220], "views": item["views"]}
        for item in favorites
        if item.get("title")
    ][:MAX_EXAMPLES]
    profile = {
        "summary": summary,
        "examples": examples,
        "favorite_ids": [item["id"] for item in favorites],
        "metadata_failures": sum(bool(item.get("metadata_error")) for item in favorites),
        "cached_at": datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
    }
    cache_write_failed = False
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        temporary = cache.with_suffix(cache.suffix + ".tmp")
        temporary.write_text(json.dumps({
            "cached_at": timestamp,
            "source_mtime_ns": source_mtime_ns,
            "profile": profile,
        }, ensure_ascii=False), encoding="utf-8")
        temporary.replace(cache)
    except OSError:
        cache_write_failed = True
    return {**profile, "cache_hit": False, "cache_write_failed": cache_write_failed}
