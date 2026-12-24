import asyncio
import sys
import unittest
import json
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import clip_engine
import tiktok_search
from video_understanding.application import VideoUnderstandingApplication
from video_understanding.contracts import (
    AnalysisFailureCode,
    VideoUnderstandingOutcome,
)


class _BrokenVideoUnderstandingApplication:
    def __init__(self):
        self.batches = []

    async def enrich_shortlist(self, candidates, *, authorization):
        self.batches.append([candidate.candidate_id for candidate in candidates])
        raise RuntimeError("fixture-only failure")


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
            ) as judge,
            patch.object(clip_engine, "attach_youtube_comments", new=AsyncMock(return_value=0)),
        ):
            result = await clip_engine.run_research(
                request,
                client=object(),
                now=datetime(2026, 12, 11, tzinfo=timezone.utc),
                video_understanding=VideoUnderstandingApplication(
                    locator=None,
                    preprocessor=None,
                    provider_gateway=None,
                    allowed_hosts=None,
                ),
                authorization=None,
            )
            failed_enrichment_result = await clip_engine.run_research(
                request,
                client=object(),
                now=datetime(2026, 12, 11, tzinfo=timezone.utc),
                video_understanding=_BrokenVideoUnderstandingApplication(),
                authorization=None,
            )
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["match_score"], 88)
        self.assertEqual(len(result["rejected"]), 1)
        self.assertEqual(result["rejected"][0]["match_score"], 62)
        self.assertEqual(result["effective"]["platforms"], ["tiktok_playwright"])
        self.assertEqual(
            list(result["video_understanding"]),
            [clip["id"] for clip in judge.await_args.args[2]],
        )
        self.assertTrue(all(
            item.outcome is VideoUnderstandingOutcome.NOT_CONFIGURED
            for item in result["video_understanding"].values()
        ))
        self.assertEqual(
            [clip["id"] for clip in failed_enrichment_result["results"]],
            [clip["id"] for clip in result["results"]],
        )
        self.assertEqual(
            [
                clip["match_score"]
                for clip in failed_enrichment_result["results"]
            ],
            [clip["match_score"] for clip in result["results"]],
        )
        self.assertTrue(all(
            item.outcome is VideoUnderstandingOutcome.FAILED
            and item.failure.code is AnalysisFailureCode.APPLICATION_FAILED
            for item in failed_enrichment_result["video_understanding"].values()
        ))
        self.assertIn(
            {"code": "video_understanding_failed", "detail": "RuntimeError"},
            failed_enrichment_result["warnings"],
        )

    async def test_video_understanding_failures_preserve_both_shortlists_and_ranking(self):
        fixture_path = Path(__file__).parent / "tests" / "fixtures" / "items.json"
        feed_item, fallback_item = json.loads(
            fixture_path.read_text(encoding="utf-8")
        )[:2]
        fallback_clip = clip_engine.tiktok_clip(fallback_item, 1)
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
            "top_n": 2,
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
            "source": "fixture",
            "intent": "A funny fail with a twist",
            "must_have": [],
            "must_not": [],
            "youtube_queries": [],
            "tiktok_queries": ["funny fail plot twist"],
        }

        class BrokenApplication:
            def __init__(self):
                self.batches = []

            async def enrich_shortlist(self, candidates, *, authorization):
                self.batches.append(
                    [candidate.candidate_id for candidate in candidates]
                )
                raise RuntimeError("fixture-only failure")

        async def run_with(video_understanding, judge_batches):
            async def judge(_client, _brief, clips, _language, _taste=None):
                ids = [clip["id"] for clip in clips]
                judge_batches.append(ids)
                return ({
                    clip_id: {
                        "match_score": 88 if clip_id.endswith("0001") else 82,
                        "viral_score": 70,
                    }
                    for clip_id in ids
                }, [])

            with (
                patch.object(
                    clip_engine,
                    "env",
                    side_effect=lambda name, default="": {
                        "TIKTOK_COOKIES": "configured",
                    }.get(name, default),
                ),
                patch.object(
                    clip_engine, "make_plan", new=AsyncMock(return_value=plan)
                ),
                patch.object(
                    clip_engine,
                    "cached_for_you_items",
                    new=AsyncMock(return_value=[feed_item]),
                ),
                patch.object(
                    clip_engine,
                    "search_tiktok_search",
                    new=AsyncMock(return_value=([fallback_clip], {})),
                ) as fallback_search,
                patch.object(clip_engine, "llm_ready", return_value=True),
                patch.object(
                    clip_engine, "judge_clips", new=AsyncMock(side_effect=judge)
                ),
                patch.object(
                    clip_engine,
                    "attach_youtube_comments",
                    new=AsyncMock(return_value=0),
                ),
            ):
                response = await clip_engine.run_research(
                    request,
                    client=object(),
                    now=datetime(2026, 12, 11, tzinfo=timezone.utc),
                    video_understanding=video_understanding,
                    authorization=None,
                )
            return response, fallback_search

        baseline_judge_batches = []
        baseline, baseline_fallback_search = await run_with(
            None, baseline_judge_batches
        )
        broken_application = BrokenApplication()
        failing_judge_batches = []
        failed, failed_fallback_search = await run_with(
            broken_application, failing_judge_batches
        )

        self.assertEqual(baseline_fallback_search.await_count, 1)
        self.assertEqual(failed_fallback_search.await_count, 1)
        self.assertEqual(len(baseline_judge_batches), 2)
        self.assertEqual(len(failing_judge_batches), 2)
        self.assertEqual(
            broken_application.batches,
            failing_judge_batches,
        )
        self.assertEqual(failing_judge_batches, baseline_judge_batches)
        self.assertEqual(
            list(failed["video_understanding"]),
            [candidate_id for batch in failing_judge_batches for candidate_id in batch],
        )
        self.assertTrue(all(
            enrichment.outcome is VideoUnderstandingOutcome.FAILED
            and enrichment.failure.code is AnalysisFailureCode.APPLICATION_FAILED
            for enrichment in failed["video_understanding"].values()
        ))

        failure_warnings = [
            item for item in failed["warnings"]
            if item["code"] == "video_understanding_failed"
        ]
        self.assertEqual(
            failure_warnings,
            [
                {"code": "video_understanding_failed", "detail": "RuntimeError"},
                {"code": "video_understanding_failed", "detail": "RuntimeError"},
            ],
        )
        self.assertNotIn(
            "fixture-only failure",
            json.dumps(failed["warnings"]),
        )
        self.assertEqual(
            [item["id"] for item in failed["results"]],
            [item["id"] for item in baseline["results"]],
        )
        self.assertEqual(
            [item["match_score"] for item in failed["results"]],
            [item["match_score"] for item in baseline["results"]],
        )
        self.assertEqual(
            [item["final_score"] for item in failed["results"]],
            [item["final_score"] for item in baseline["results"]],
        )

    async def test_video_understanding_cancellation_propagates(self):
        class CancellingApplication:
            async def enrich_shortlist(self, candidates, *, authorization):
                raise asyncio.CancelledError

        clip = {
            "id": "tt:7700000000000000001",
            "platform": "tiktok",
            "url": "https://www.tiktok.com/@fixture/video/7700000000000000001",
        }
        warnings = []

        with self.assertRaises(asyncio.CancelledError):
            await clip_engine._video_enrichment_sidecar(
                CancellingApplication(),
                [clip],
                authorization=None,
                warnings=warnings,
            )

        self.assertEqual(warnings, [])


if __name__ == "__main__":
    unittest.main()
