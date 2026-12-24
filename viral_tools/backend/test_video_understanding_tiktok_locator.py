import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from video_understanding.application import CandidateMediaReference
from video_understanding.contracts import AnalysisFailureCode
from video_understanding.local_access import LocalOwnerAuthorization
from video_understanding.media_resolver import MediaResolutionError
from video_understanding.tiktok_locator import TikTokForYouMediaLocator


class TikTokForYouMediaLocatorTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolves_only_owner_authorized_matching_feed_candidate(self):
        locator = TikTokForYouMediaLocator()
        candidate = CandidateMediaReference(
            candidate_id="tt:123",
            source_id="123",
            platform="tiktok",
            page_url="https://www.tiktok.com/@creator/video/123",
        )
        playback_url = "https://v16-webapp-prime.tiktok.com/video/stream"
        with patch(
            "tiktok_search.cached_for_you_media_url",
            return_value=playback_url,
        ) as cached_url:
            location = await locator.locate(candidate, LocalOwnerAuthorization())

        cached_url.assert_called_once_with("123")
        self.assertEqual(location.media_url, playback_url)
        self.assertEqual(location.source_id, candidate.source_id)
        self.assertEqual(location.provenance_id, "tiktok-for-you:123")
        self.assertNotIn(playback_url, repr(location))

    async def test_rejects_untrusted_authorization_before_lookup(self):
        locator = TikTokForYouMediaLocator()
        candidate = CandidateMediaReference(
            candidate_id="tt:123",
            source_id="123",
            platform="tiktok",
            page_url="https://www.tiktok.com/@creator/video/123",
        )
        with patch("tiktok_search.cached_for_you_media_url") as cached_url:
            with self.assertRaises(MediaResolutionError) as raised:
                await locator.locate(candidate, object())

        self.assertEqual(
            raised.exception.failure.code,
            AnalysisFailureCode.MEDIA_ACCESS_DENIED,
        )
        cached_url.assert_not_called()

    async def test_rejects_candidate_page_identity_mismatch(self):
        locator = TikTokForYouMediaLocator()
        candidate = CandidateMediaReference(
            candidate_id="tt:123",
            source_id="123",
            platform="tiktok",
            page_url="https://www.tiktok.com/@creator/video/456",
        )
        with self.assertRaises(MediaResolutionError) as raised:
            await locator.locate(candidate, LocalOwnerAuthorization())

        self.assertEqual(
            raised.exception.failure.code,
            AnalysisFailureCode.EVIDENCE_INVALID,
        )
