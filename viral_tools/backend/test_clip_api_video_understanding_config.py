import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import clip_api
import clip_engine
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

    def test_reuses_cloudflare_llm_endpoint_for_qwen_video_adapter(self):
        settings = {
            "VIDEO_UNDERSTANDING_MODEL": QWEN_MODEL_ID,
            "LLM_BASH_URL": (
                "https://api.cloudflare.com/client/v4/accounts/test-account/ai/v1"
            ),
            "LLM_API_KEY": "test-token",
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

    def test_invalid_video_endpoint_does_not_prevent_api_startup(self):
        settings = {
            "VIDEO_UNDERSTANDING_MODEL": QWEN_MODEL_ID,
            "VIDEO_UNDERSTANDING_BASE_URL": "https://example.invalid/ai/v1",
            "VIDEO_UNDERSTANDING_API_KEY": "test-token",
        }
        with patch.dict(os.environ, settings, clear=True):
            application = clip_api._create_video_understanding_application()

        issues = application.readiness_issues()
        self.assertEqual(issues[0].dependency, "multimodal_provider")
        self.assertIn("settings are invalid", issues[0].reason)


class LlmEndpointAliasTests(unittest.IsolatedAsyncioTestCase):
    async def test_uses_cloudflare_endpoint_from_llm_bash_url_alias(self):
        endpoint = (
            "https://api.cloudflare.com/client/v4/accounts/test-account/ai/v1"
        )
        client = SimpleNamespace(post=AsyncMock(return_value=SimpleNamespace(
            status_code=200,
            json=lambda: {
                "choices": [{
                    "message": {"content": "{\"ok\": true}"},
                    "finish_reason": "stop",
                }],
            },
        )))
        settings = {
            "LLM_BASH_URL": endpoint,
            "LLM_API_KEY": "test-token",
            "LLM_MODEL": "@cf/openai/gpt-oss-120b",
        }
        with patch.dict(os.environ, settings, clear=True):
            result = await clip_engine.llm_json(client, "system", {})

        self.assertEqual(result, {"ok": True})
        self.assertEqual(
            client.post.await_args.args[0],
            endpoint + "/chat/completions",
        )


if __name__ == "__main__":
    unittest.main()
