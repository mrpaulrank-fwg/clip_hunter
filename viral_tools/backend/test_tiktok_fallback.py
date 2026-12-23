import sys
import unittest
import json
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import clip_engine
import tiktok_search


class TikTokFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_apify_results_do_not_trigger_playwright(self):
        opts = {"time_window": "7d", "region": "", "min_likes": 0}
        with (
            patch.object(clip_engine, "env", side_effect=lambda name, default="": {
                "APIFY_TOKEN": "configured",
            }.get(name, default)),
            patch.object(
                clip_engine,
                "search_tiktok_apify",
                new=AsyncMock(return_value=([], {"raw_count": 0})),
            ),
            patch.object(clip_engine, "search_tiktok_search", new=AsyncMock()) as playwright,
        ):
            result = await clip_engine.search_tiktok_apify_only(
                None, ["specific query"], opts
            )

        self.assertEqual(result, [])
        playwright.assert_not_awaited()

    async def test_playwright_selection_never_calls_apify(self):
        playwright_clips = [{"id": "tt:123", "title": "Playwright result"}]
        opts = {"time_window": "7d", "region": "", "min_likes": 0}
        with (
            patch.object(clip_engine, "env", side_effect=lambda name, default="": {
                "APIFY_TOKEN": "configured",
                "TIKTOK_COOKIES": "configured",
            }.get(name, default)),
            patch.object(clip_engine, "search_tiktok_apify", new=AsyncMock()) as apify,
            patch.object(
                clip_engine,
                "search_tiktok_search",
                new=AsyncMock(return_value=(playwright_clips, {"valid_count": 1})),
            ) as playwright,
        ):
            result = await clip_engine.search_tiktok_playwright_only(["specific query"])

        self.assertEqual(result, playwright_clips)
        playwright.assert_awaited_once_with(["specific query"])
        apify.assert_not_awaited()

    async def test_apify_failure_does_not_switch_to_playwright(self):
        opts = {"time_window": "7d", "region": "", "min_likes": 0}
        with (
            patch.object(clip_engine, "env", side_effect=lambda name, default="": {
                "APIFY_TOKEN": "configured",
                "TIKTOK_COOKIES": "configured",
            }.get(name, default)),
            patch.object(
                clip_engine,
                "search_tiktok_apify",
                new=AsyncMock(side_effect=clip_engine.EngineError("Apify unavailable")),
            ),
            patch.object(clip_engine, "search_tiktok_search", new=AsyncMock()) as playwright,
        ):
            with self.assertRaises(clip_engine.EngineError) as raised:
                await clip_engine.search_tiktok_apify_only(
                    None, ["specific query"], opts
                )

        self.assertIn("Apify unavailable", str(raised.exception))
        playwright.assert_not_awaited()

    def test_browser_verification_stops_without_results(self):
        page = type("Page", (), {
            "locator": lambda self, selector: type(
                "Body", (), {"inner_text": lambda self: "Drag the slider to fit the puzzle"}
            )()
        })()
        with self.assertRaisesRegex(RuntimeError, "human verification"):
            tiktok_search._reject_human_verification(page)

    def test_actor_input_uses_documented_video_search_fields(self):
        opts = {
            "time_window": "7d",
            "region": "US",
            "min_likes": 1000,
        }
        expected = {
            "searchQueries": ["gymfunnyfails"],
            "searchSection": "/video",
            "resultsPerPage": 10,
            "maxProfilesPerQuery": 1,
            "videoSearchSorting": "MOST_RELEVANT",
            "videoSearchDateFilter": "PAST_WEEK",
            "proxyCountryCode": "US",
        }
        cleaned = clip_engine.clean_tiktok_queries(['  "gymfunnyfails"  '])
        self.assertEqual(cleaned, ["gymfunnyfails"])
        body = clip_engine.build_tiktok_actor_input(cleaned, opts)
        for key, value in expected.items():
            self.assertEqual(body[key], value)
        self.assertFalse(any('"' in query for query in body["searchQueries"]))

    async def test_apify_request_uses_sanitized_input_and_hard_cost_cap(self):
        fixture_path = Path(__file__).parent / "tests" / "fixtures" / "items.json"
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        opts = {"time_window": "7d", "region": "", "min_likes": 0}
        with (
            patch.object(clip_engine, "env", side_effect=lambda name, default="": {
                "APIFY_TOKEN": "test-token",
                "TIKTOK_MAX_USD": "0.50",
            }.get(name, default)),
            patch.object(
                clip_engine, "request_json", new=AsyncMock(return_value=fixture)
            ) as request,
        ):
            clips, diagnostics = await clip_engine.search_tiktok_apify(
                object(), ['"gymfunnyfails"'], opts
            )

        self.assertEqual(len(clips), 6)
        self.assertEqual(diagnostics["raw_count"], 7)
        self.assertEqual(diagnostics["valid_count"], 6)
        self.assertEqual(diagnostics["input"]["searchQueries"], ["gymfunnyfails"])
        self.assertEqual(diagnostics["input"]["resultsPerPage"], 10)
        self.assertEqual(diagnostics["maxTotalChargeUsd"], 0.50)
        self.assertEqual(request.await_args.kwargs["params"]["maxTotalChargeUsd"], "0.50")

    async def test_apify_rejects_cost_limit_above_hard_cap(self):
        opts = {"time_window": "7d", "region": "", "min_likes": 0}
        with (
            patch.object(clip_engine, "env", side_effect=lambda name, default="": {
                "APIFY_TOKEN": "configured",
                "TIKTOK_MAX_USD": "0.51",
            }.get(name, default)),
            patch.object(clip_engine, "request_json", new=AsyncMock()) as request,
        ):
            with self.assertRaises(clip_engine.EngineError) as raised:
                await clip_engine.search_tiktok_apify(object(), ["query"], opts)

        self.assertEqual(raised.exception.code, "bad_config")
        request.assert_not_awaited()

    def test_apify_fixture_hard_filters_and_required_metadata(self):
        fixture_path = Path(__file__).parent / "tests" / "fixtures" / "items.json"
        items = json.loads(fixture_path.read_text(encoding="utf-8"))
        clips = []
        rejected = {}
        for index, item in enumerate(items):
            reason = clip_engine.tiktok_clip_reject_reason(item)
            if reason:
                rejected[reason] = rejected.get(reason, 0) + 1
            else:
                clips.append(clip_engine.tiktok_clip(item, index))

        opts = {
            "time_window": "7d",
            "min_seconds": 5,
            "max_seconds": 15,
            "min_views": 50000,
            "min_likes": 100,
            "content_language": "en",
            "exclude_words": [],
            "blocked_ids": [],
            "single_clip_only": True,
        }
        kept, dropped = clip_engine.hard_filter(
            clips,
            opts,
            datetime(2026, 12, 11, tzinfo=timezone.utc),
        )
        self.assertEqual(len(kept), 2)
        self.assertEqual(rejected, {"invalid_url": 1})
        self.assertEqual(
            {item["code"] for item in dropped},
            {"too_short", "low_likes", "language_mismatch", "duplicate"},
        )

    async def test_run_research_returns_only_ai_scores_over_threshold(self):
        fixture_path = Path(__file__).parent / "tests" / "fixtures" / "items.json"
        items = json.loads(fixture_path.read_text(encoding="utf-8"))[:2]
        clips = [clip_engine.tiktok_clip(item, index) for index, item in enumerate(items)]
        feed_items = [{
            "id": clip["id"].partition(":")[2],
            "webVideoUrl": clip["url"],
            "text": clip["title"],
            "authorMeta": {"name": clip["channel"], "nickName": clip["channel"]},
            "videoMeta": {
                "duration": clip["duration_seconds"],
                "coverUrl": clip["thumbnail"],
            },
            "playCount": clip["views"],
            "diggCount": clip["likes"],
            "commentCount": clip["comments"],
            "createTimeISO": clip["published_at"],
            "hashtags": clip["tags"],
        } for clip in clips]
        request = {
            "query": "funny fail plot twist",
            "instruction": "",
            "category": "funny_fails",
            "category_guidance": "",
            "seed_query": "",
            "platforms": ["tiktok"],
            "time_window": "7d",
            "ignore_time_words": True,
            "max_seconds": 15,
            "min_seconds": 5,
            "top_n": 5,
            "min_score": 70,
            "min_views": 0,
            "min_likes": 0,
            "content_language": "",
            "exclude_words": [],
            "single_clip_only": True,
            "region": "",
            "reply_language": "en",
            "include_comments": False,
            "learn_from_favorites": False,
            "liked": [],
            "disliked": [],
            "blocked_ids": [],
        }
        plan = {
            "source": "ai",
            "intent": "A funny fail with a twist",
            "must_have": [],
            "must_not": [],
            "youtube_queries": [],
            "tiktok_queries": ["funny fail plot twist"],
        }
        verdicts = {
            clips[0]["id"]: {"match_score": 88, "viral_score": 70},
            clips[1]["id"]: {"match_score": 62, "viral_score": 80},
        }
        with (
            patch.object(
                clip_engine,
                "env",
                side_effect=lambda name, default="": {
                    "TIKTOK_COOKIES": "configured",
                }.get(name, default),
            ),
            patch.object(clip_engine, "make_plan", new=AsyncMock(return_value=plan)),
            patch.object(
                clip_engine,
                "cached_for_you_items",
                new=AsyncMock(return_value=feed_items),
            ),
            patch.object(
                clip_engine,
                "search_tiktok_search",
                new=AsyncMock(return_value=([], {})),
            ),
            patch.object(clip_engine, "llm_ready", return_value=True),
            patch.object(
                clip_engine,
                "judge_clips",
                new=AsyncMock(return_value=(verdicts, [])),
            ),
            patch.object(clip_engine, "attach_youtube_comments", new=AsyncMock(return_value=0)),
        ):
            result = await clip_engine.run_research(
                request,
                client=object(),
                now=datetime(2026, 12, 11, tzinfo=timezone.utc),
            )
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["match_score"], 88)
        self.assertEqual(len(result["rejected"]), 1)
        self.assertEqual(result["rejected"][0]["match_score"], 62)
        self.assertEqual(result["effective"]["platforms"], ["tiktok_playwright"])


if __name__ == "__main__":
    unittest.main()
