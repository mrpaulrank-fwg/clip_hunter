import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import tiktok_search


class TikTokHydrationParsingTests(unittest.TestCase):
    def test_collects_and_deduplicates_for_you_hydration_videos(self):
        video = {
            "id": "1234567890123456789",
            "desc": "A caption #cats",
            "createTime": 1700000000,
            "author": {"uniqueId": "creator"},
            "stats": {"playCount": 1200, "diggCount": 40, "commentCount": 3},
            "video": {
                "cover": "https://example.test/cover.jpg",
                "duration": 12,
            },
        }
        state = {"__DEFAULT_SCOPE__": {"feed": [video, video]}}
        items = {}

        tiktok_search._collect_hydration_videos(state, items)

        self.assertEqual(list(items), ["1234567890123456789"])
        self.assertEqual(items["1234567890123456789"]["title"], "A caption #cats")
        self.assertEqual(items["1234567890123456789"]["author"], "creator")
        self.assertEqual(items["1234567890123456789"]["views"], 1200)

    def test_playback_url_is_cached_internally_but_not_in_public_item(self):
        video = {
            "id": "9876543210987654321",
            "desc": "Private caption",
            "author": {"uniqueId": "creator"},
            "video": {
                "playAddr": (
                    "https://v16-webapp-prime.tiktok.com/stream?expire="
                    + str(int(time.time()) + 3600)
                    + "&signature=not-printed"
                ),
            },
        }
        items = {}
        tiktok_search._collect_hydration_videos({"feed": [video]}, items)

        self.assertNotIn("media_url", items["9876543210987654321"])
        self.assertNotIn("_media_url", items["9876543210987654321"])
        self.assertEqual(
            tiktok_search.cached_for_you_media_url("9876543210987654321"),
            video["video"]["playAddr"],
        )

    def test_rejects_playback_urls_outside_observed_exact_hosts(self):
        video_id = "9876543210987654322"
        with patch(
            "tiktok_search.time.time",
            return_value=1_800_000_000,
        ):
            tiktok_search._remember_for_you_playback_url(
                video_id,
                "https://attacker.example/video?expire=1900000000",
            )

        self.assertIsNone(tiktok_search.cached_for_you_media_url(video_id))


if __name__ == "__main__":
    unittest.main()
