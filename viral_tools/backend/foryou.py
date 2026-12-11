"""Fetch TikTok For You metadata using a secure TIKTOK_COOKIES export."""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
from pathlib import Path


def load_backend_env() -> None:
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


load_backend_env()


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
            data.get("cookies") if isinstance(data, dict) and isinstance(data.get("cookies"), list) else []
        )
        if cookies:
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
                if "httpOnly" in cookie:
                    item["httpOnly"] = bool(cookie["httpOnly"])
                if "secure" in cookie:
                    item["secure"] = bool(cookie["secure"])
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
                netscape.append({
                    "domain": fields[0],
                    "path": fields[2],
                    "secure": fields[3].upper() == "TRUE",
                    "expires": float(fields[4]) if fields[4].replace("-", "").isdigit() else -1,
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
            "valid": bool(cookies),
            "cookie_count": len(cookies),
            "session_cookie_present": any(c["name"].lower() in session_names for c in cookies),
            "error": "",
        }
    except Exception as exc:
        return {
            "configured": True,
            "valid": False,
            "cookie_count": 0,
            "error": str(exc),
        }


def fetch_foryou(limit: int = 20, timeout_ms: int = 30000) -> list[dict]:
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

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(locale="en-US", viewport={"width": 1280, "height": 720})
        context.add_cookies(cookies)
        page = context.new_page()

        def on_response(response):
            if "api/recommend/item_list" not in response.url:
                return
            try:
                payload = response.json()
            except Exception:
                return
            if not isinstance(payload, dict):
                return

            def walk(value):
                if isinstance(value, dict):
                    video_id = str(value.get("id") or "")
                    video = value.get("video") or {}
                    author = value.get("author") or {}
                    stats = value.get("stats") or {}
                    if video_id and isinstance(video, dict):
                        author_name = author.get("uniqueId") or author.get("nickname") or ""
                        items[video_id] = {
                            "id": video_id,
                            "url": f"https://www.tiktok.com/@{author_name}/video/{video_id}",
                            "title": str(value.get("desc") or "").strip(),
                            "author": author_name,
                            "thumbnail": video.get("cover") or video.get("dynamicCover") or "",
                            "duration": int(video.get("duration") or 0),
                            "views": int(stats.get("playCount") or 0),
                            "likes": int(stats.get("diggCount") or 0),
                            "comments": int(stats.get("commentCount") or 0),
                            "createTime": value.get("createTime"),
                        }
                    for child in value.values():
                        walk(child)
                elif isinstance(value, list):
                    for child in value:
                        walk(child)

            walk(payload)

        page.on("response", on_response)
        page.goto("https://www.tiktok.com/foryou", wait_until="domcontentloaded", timeout=timeout_ms)
        page.wait_for_timeout(5000)
        previous = 0
        for _ in range(8):
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(1400)
            hrefs = page.locator('a[href*="/video/"]').evaluate_all(
                "(links) => links.map(link => link.href)"
            )
            unique_count = len(set(hrefs))
            if unique_count >= limit or unique_count == previous:
                break
            previous = unique_count

        if not items:
            dom_items = page.evaluate(
                """
                () => Array.from(document.querySelectorAll('a[href*="/video/"]')).map((link) => {
                  const href = link.href;
                  const id = (href.match(/\\/video\\/(\\d+)/)||[])[1] || "";
                  const scope = link.closest('article') || link.parentElement;
                  const title = scope ? String(scope.innerText || scope.textContent).replace(/\\s+/g, " ").trim().slice(0, 220) : "";
                  return { id, href, title };
                })
                """
            )
            for item in dom_items:
                video_id = str(item.get("id") or "")
                if video_id:
                    url = item["href"]
                    title = item["title"] or "(no caption)"
                    author = ""
                    thumbnail = ""
                    duration = 0
                    views = 0
                    likes = 0
                    comments = 0
                    create_time = None
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=15000)
                        page.wait_for_timeout(1200)
                        metadata = page.evaluate(
                            """
                            () => ({
                              title: document.querySelector('meta[property="og:title"]')?.content || "",
                              description: document.querySelector('meta[property="og:description"]')?.content || "",
                              image: document.querySelector('meta[property="og:image"]')?.content || "",
                              author: document.querySelector('meta[property="og:site_name"]')?.content || "",
                              text: document.body.innerText || "",
                              html: document.documentElement.innerHTML || ""
                            })
                            """
                        )
                        title = metadata["title"] or metadata["description"] or title
                        thumbnail = metadata["image"] or ""
                        html = metadata["html"]
                        author_match = re.search(r"tiktok\.com/@([^/]+)/video/", url)
                        author = author_match.group(1) if author_match else ""
                        for key, target in (
                            ("duration", "duration"),
                            ("playCount", "views"),
                            ("diggCount", "likes"),
                            ("commentCount", "comments"),
                            ("createTime", "create_time"),
                        ):
                            found = re.search(rf'"{key}"\s*:\s*(\d+)', html)
                            if not found:
                                continue
                            number = int(found.group(1))
                            if target == "duration":
                                duration = number
                            elif target == "views":
                                views = number
                            elif target == "likes":
                                likes = number
                            elif target == "comments":
                                comments = number
                            elif target == "create_time":
                                create_time = number
                    except Exception:
                        pass
                    items[video_id] = {
                        "id": video_id,
                        "url": url,
                        "title": str(title).strip()[:220],
                        "author": author,
                        "thumbnail": thumbnail,
                        "duration": duration,
                        "views": views,
                        "likes": likes,
                        "comments": comments,
                        "createTime": create_time,
                    }
        browser.close()

    result = list(items.values())[:limit]
    if not result:
        raise RuntimeError("TikTok For You loaded but no videos were found")
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("count", nargs="?", type=int, default=20)
    parser.add_argument("--timeout-ms", type=int, default=30000)
    parser.add_argument("--status-only", action="store_true")
    args = parser.parse_args()

    if args.status_only:
        print(json.dumps(cookie_secret_status(), ensure_ascii=False))
        return 0
    try:
        result = fetch_foryou(args.count, args.timeout_ms)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"items": result, "count": len(result)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
