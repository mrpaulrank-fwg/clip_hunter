import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import clip_api
from video_understanding.providers.cloudflare_qwen import QWEN_MODEL_ID


class _TestPreprocessor:
    def process(self, media):
        raise AssertionError("configuration tests do not process media")


class ClipApiVideoUnderstandingConfigTests(unittest.TestCase):
    def test_requires_dedicated_video_provider_credentials(self):
        with patch.dict(os.environ, {}, clear=True):
            application = clip_api._create_video_understanding_application()

        self.assertIn(
            "multimodal_provider",
            {issue.dependency for issue in application.readiness_issues()},
        )

    def test_configures_qwen_from_dedicated_provider_settings(self):
        settings = {
            "VIDEO_UNDERSTANDING_MODEL": QWEN_MODEL_ID,
            "VIDEO_UNDERSTANDING_BASE_URL": (
                "https://api.cloudflare.com/client/v4/accounts/test-account/ai/v1"
            ),
            "VIDEO_UNDERSTANDING_API_KEY": "test-token",
            "LLM_BASE_URL": "https://metadata-provider.example/api",
            "LLM_API_KEY": "metadata-provider-key",
        }
        with (
            patch.dict(os.environ, settings, clear=True),
            patch.object(
                clip_api,
                "VideoPreprocessor",
                return_value=_TestPreprocessor(),
            ),
            patch.object(clip_api.shutil, "which", return_value="/usr/bin/tool"),
        ):
            application = clip_api._create_video_understanding_application()

        self.assertEqual(application.readiness_issues(), ())


if __name__ == "__main__":
    unittest.main()
