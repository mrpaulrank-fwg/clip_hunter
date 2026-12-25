import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import clip_engine
import tiktok_favorites
import tiktok_search


class TikTokFavoritesTests(unittest.TestCase):
    def test_for_you_scroll_depth_is_hard_capped(self):
        with self.assertRaisesRegex(ValueError, "between 0 and 8"):
            tiktok_search.fetch_for_you(limit=40, max_scrolls=9)

    def test_fetch_favorites_reads_all_exported_links_without_browser_access(self):
        with tempfile.TemporaryDirectory() as directory:
            export = Path(directory) / "export.json"
            export.write_text(json.dumps({
                "Likes and Favorites": {
                    "Favorite Videos": {
                        "FavoriteVideoList": [
                            {"Link": "https://www.tiktokv.com/share/video/123/"},
                            {"Link": "https://www.tiktokv.com/share/video/456/"},
                            {"Link": "https://www.tiktokv.com/share/video/123/"},
                            {"Link": "https://example.com/video/789"},
                        ],
                    },
                },
            }), encoding="utf-8")
            with patch.object(
                tiktok_favorites,
                "_metadata_from_page",
                side_effect=lambda client, link, video_id: {
                    "id": video_id,
                    "url": f"https://www.tiktok.com/@creator/video/{video_id}",
                    "title": f"caption #{'cats' if video_id == '123' else 'dogs'}",
                    "author": "creator",
                    "views": 1200,
                },
            ) as metadata:
                favorites = tiktok_favorites.fetch_favorites(export)

        self.assertEqual([item["id"] for item in favorites], ["123", "456"])
        self.assertEqual(metadata.call_count, 2)
        self.assertEqual(favorites[0]["title"], "caption #cats")

    def test_organic_filter_and_taste_summary_use_favorite_metadata(self):
        organic = {
            "authorMeta": {"name": "creator"},
            "playCount": 100,
        }
        self.assertTrue(tiktok_favorites.is_organic(organic))
        self.assertFalse(tiktok_favorites.is_organic({"authorMeta": {"name": "creator"}}))
        self.assertFalse(tiktok_favorites.is_organic({**organic, "isAd": True}))

        summary = tiktok_favorites.taste_summary([
            {
                "title": "Cat clip #cats #fyp",
                "author": "creator-a",
                "views": 100,
                "hashtags": ["cats", "fyp"],
            },
            {
                "title": "More cats",
                "author": "creator-a",
                "views": 300,
                "hashtags": ["cats"],
            },
            {"title": "Dog clip", "author": "creator-b", "views": None},
        ])
        self.assertEqual(summary["top_hashtags"], ["cats"])
        self.assertEqual(summary["top_creators"][0], "creator-a")
        self.assertEqual(summary["median_views"], 200)

    def test_taste_profile_cache_is_reused_and_expires_after_six_hours(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "export.json"
            source.write_text("{}", encoding="utf-8")
            cache = Path(directory) / "taste.json"
            sample = [{
                "id": "123",
                "title": "Caption #cats",
                "author": "creator",
                "views": 10,
                "hashtags": ["cats"],
                "metadata_error": False,
            }]
            with patch.object(
                tiktok_favorites, "fetch_favorites", return_value=sample
            ) as fetch:
                first = tiktok_favorites.load_taste_profile(cache, source, now=1000)
                cached = tiktok_favorites.load_taste_profile(cache, source, now=1001)
                expired = tiktok_favorites.load_taste_profile(
                    cache, source, now=1000 + tiktok_favorites.PROFILE_TTL_SECONDS
                )

        self.assertFalse(first["cache_hit"])
        self.assertTrue(cached["cache_hit"])
        self.assertFalse(expired["cache_hit"])
        self.assertEqual(fetch.call_count, 2)


class TikTokTasteRankingTests(unittest.IsolatedAsyncioTestCase):
    async def test_for_you_filters_ads_and_already_favorited_videos(self):
        now = datetime(2026, 12, 20, tzinfo=timezone.utc)
        base = {
            "webVideoUrl": "https://www.tiktok.com/@creator/video/123",
            "text": "Cat clip",
            "authorMeta": {"name": "creator", "nickName": "creator"},
            "videoMeta": {"duration": 8, "coverUrl": ""},
            "playCount": 1000,
            "diggCount": 10,
            "commentCount": 1,
            "createTimeISO": now.isoformat(),
            "hashtags": [],
        }
        items = [
            {"id": "123", **base},
            {"id": "456", **base, "isAd": True},
            {"id": "789", **base, "webVideoUrl": base["webVideoUrl"].replace("123", "789")},
        ]
        clips, counts = clip_engine.for_you_clips(items, {"789"}, now)
        self.assertEqual([clip["id"] for clip in clips], ["tt:123"])
        self.assertEqual(counts["non_organic"], 1)
        self.assertEqual(counts["already_favorited"], 1)

    async def test_judge_requires_and_clamps_taste_score_when_profile_exists(self):
        clip = {
            "id": "tt:123",
            "platform": "tiktok",
            "title": "Cat clip",
            "description": "Cat clip",
            "tags": [],
            "channel": "creator",
            "duration_seconds": 8,
        }
        profile = {
            "top_hashtags": ["cats"],
            "top_creators": ["creator"],
            "median_views": 1000,
            "examples": [{"caption": "Cats", "views": 1000}],
        }
        with patch.object(
            clip_engine,
            "llm_json",
            new=AsyncMock(return_value={
                "scores": [{
                    "id": "c1",
                    "score": 80,
                    "taste_score": 120,
                    "violates": [],
                }],
            }),
        ) as llm:
            verdicts, errors = await clip_engine.judge_clips(
                object(), {}, [clip], "English", profile
            )

        self.assertFalse(errors)
        self.assertEqual(verdicts["tt:123"]["taste_score"], 100)
        self.assertEqual(llm.await_args.args[2]["taste_profile"], profile)

    async def test_llm_failure_does_not_trigger_extra_tiktok_search(self):
        now = datetime.now(timezone.utc)
        feed_item = {
            "id": "123",
            "webVideoUrl": "https://www.tiktok.com/@creator/video/123",
            "text": "Short clip",
            "authorMeta": {"name": "creator", "nickName": "creator"},
            "videoMeta": {"duration": 8, "coverUrl": ""},
            "playCount": 1000,
            "diggCount": 10,
            "commentCount": 1,
            "createTimeISO": now.isoformat(),
            "hashtags": [],
        }
        request = {
            "query": "funny clip",
            "instruction": "",
            "category": "auto",
            "category_guidance": "",
            "seed_query": "",
            "platforms": ["tiktok_playwright"],
            "learn_from_favorites": False,
            "time_window": "any",
            "ignore_time_words": True,
            "max_seconds": 60,
            "min_seconds": 0,
            "top_n": 5,
            "min_score": 70,
            "min_views": 0,
            "exclude_words": [],
            "single_clip_only": True,
            "region": "",
            "reply_language": "en",
            "include_comments": False,
            "liked": [],
            "disliked": [],
            "blocked_ids": [],
        }
        plan = {
            "source": "fallback",
            "intent": "funny clip",
            "must_have": [],
            "must_not": [],
            "youtube_queries": [],
            "tiktok_queries": ["funny clip"],
        }
        with (
            patch.object(clip_engine, "env", side_effect=lambda name, default="": {
                "TIKTOK_COOKIES": "configured",
            }.get(name, default)),
            patch.object(clip_engine, "make_plan", new=AsyncMock(return_value=plan)),
            patch.object(
                clip_engine,
                "cached_for_you_items",
                new=AsyncMock(return_value=[feed_item]),
            ),
            patch.object(clip_engine, "llm_ready", return_value=True),
            patch.object(
                clip_engine,
                "judge_clips",
                new=AsyncMock(return_value=({}, ["LLM unavailable"])),
            ),
            patch.object(
                clip_engine, "search_tiktok_search", new=AsyncMock()
            ) as fallback,
        ):
            result = await clip_engine.run_research(
                request, client=object(), now=now
            )

        fallback.assert_not_awaited()
        self.assertEqual(len(result["unverified"]), 1)


if __name__ == "__main__":
    unittest.main()
