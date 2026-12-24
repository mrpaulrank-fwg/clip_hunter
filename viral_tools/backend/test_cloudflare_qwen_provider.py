import base64
import hashlib
import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))

from video_understanding.contracts import (
    AudioSegment,
    MediaRole,
    MetadataEvidence,
    ProviderAnalysisRequest,
    ProviderAudioPayload,
    ProviderFramePayload,
    ProviderModality,
    ThumbnailEvidence,
    TimestampSource,
)
from video_understanding.providers.base import (
    InvalidProviderResponse,
    UnsupportedProviderModality,
)
from video_understanding.providers.cloudflare_qwen import (
    CloudflareQwenVisionGateway,
    CloudflareQwenVisionProvider,
    QWEN_MODEL_ID,
)
from video_understanding.service import ProviderGatewayError
from video_understanding.contracts import ExtractedFrame


_MEDIA_SHA256 = "a" * 64
_BASE_URL = (
    "https://api.cloudflare.com/client/v4/accounts/test-account/ai/v1"
)


def _frame_payload(frame_id, timestamp, image_bytes):
    return ProviderFramePayload(
        frame=ExtractedFrame(
            frame_id=frame_id,
            image_sha256=hashlib.sha256(image_bytes).hexdigest(),
            media_sha256=_MEDIA_SHA256,
            manifest_id="manifest-1",
            pts=int(timestamp * 25),
            pts_time_base_numerator=1,
            pts_time_base_denominator=25,
            timestamp_seconds=timestamp,
            manifest_timestamp_seconds=timestamp,
            timestamp_source=TimestampSource.DECODER_PTS,
        ),
        image_bytes=image_bytes,
    )


def _request(*, frames=None, audio_segments=(), thumbnails=(), metadata=()):
    return ProviderAnalysisRequest(
        request_id="candidate-1",
        source_role=MediaRole.CANDIDATE,
        media_sha256=_MEDIA_SHA256,
        frames=tuple(frames or ()),
        audio_segments=tuple(audio_segments),
        thumbnails=tuple(thumbnails),
        metadata=tuple(metadata),
    )


def _response(content="Only visible sampled-frame evidence is described."):
    return {
        "id": "test-provider-response",
        "model": QWEN_MODEL_ID,
        "choices": [
            {
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
    }


class CloudflareQwenVisionProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.images = (
            b"\xff\xd8\xff\xe0first-frame\xff\xd9",
            b"\xff\xd8\xff\xe0second-frame\xff\xd9",
            b"\xff\xd8\xff\xe0third-frame\xff\xd9",
        )
        self.frames = tuple(
            _frame_payload(f"frame-{index}", float(index), image)
            for index, image in enumerate(self.images, start=1)
        )

    def provider(self, handler):
        return CloudflareQwenVisionProvider(
            base_url=_BASE_URL,
            api_token="test-token-not-a-secret",
            transport=httpx.MockTransport(handler),
        )

    async def test_posts_ordered_frame_bytes_and_timestamps_to_chat_completions(self):
        observed = {}

        def handle(request):
            observed["url"] = str(request.url)
            observed["authorization"] = request.headers["authorization"]
            observed["body"] = json.loads(request.content)
            return httpx.Response(200, json=_response())

        provider = self.provider(handle)
        result = await provider.analyze(_request(frames=self.frames))

        body = observed["body"]
        self.assertEqual(
            observed["url"],
            f"{_BASE_URL}/chat/completions",
        )
        self.assertEqual(
            observed["authorization"],
            "Bearer test-token-not-a-secret",
        )
        self.assertEqual(body["model"], QWEN_MODEL_ID)
        self.assertEqual(body["reasoning_effort"], "low")
        self.assertEqual(body["stream"], False)
        parts = body["messages"][0]["content"]
        self.assertEqual([item["type"] for item in parts[1:]], ["image_url"] * 3)
        self.assertIn("1.000s, 2.000s, 3.000s", parts[0]["text"])
        self.assertNotRegex(
            parts[0]["text"].lower(),
            r"\b(?:blue|yellow|red)\b",
        )
        transmitted_images = [
            base64.b64decode(item["image_url"]["url"].split(",", 1)[1])
            for item in parts[1:]
        ]
        self.assertEqual(transmitted_images, list(self.images))
        self.assertEqual(result.response_id, "test-provider-response")
        self.assertEqual(
            result.claims[0].evidence_ids,
            ("frame-1", "frame-2", "frame-3"),
        )

    async def test_gateway_omits_unsupported_audio_and_metadata(self):
        observed = {}

        def handle(request):
            observed["body"] = json.loads(request.content)
            return httpx.Response(200, json=_response())

        provider = self.provider(handle)
        gateway = CloudflareQwenVisionGateway(provider)
        audio_bytes = b"audio fixture bytes"
        audio = ProviderAudioPayload(
            segment=AudioSegment(
                segment_id="audio-1",
                audio_sha256=hashlib.sha256(audio_bytes).hexdigest(),
                media_sha256=_MEDIA_SHA256,
                start_seconds=0,
                end_seconds=1,
                sample_rate_hz=16000,
                channels=1,
                extraction_manifest_id="manifest-1",
            ),
            audio_bytes=audio_bytes,
        )
        metadata = MetadataEvidence(
            "caption-1", "caption", "private context not submitted", "source-1"
        )

        invocation = await gateway.invoke(
            _request(
                frames=self.frames,
                audio_segments=(audio,),
                metadata=(metadata,),
            )
        )

        self.assertEqual(invocation.submitted_request.audio_segments, ())
        self.assertEqual(invocation.submitted_request.metadata, ())
        self.assertEqual(
            invocation.input_provenance.modalities,
            frozenset({ProviderModality.VIDEO_FRAME_IMAGE}),
        )
        self.assertEqual(
            invocation.execution_evidence.submitted_frame_ids,
            ("frame-1", "frame-2", "frame-3"),
        )
        self.assertNotIn(
            "private context not submitted",
            json.dumps(observed["body"]),
        )
        self.assertEqual(
            CloudflareQwenVisionGateway.verified_modalities,
            frozenset({ProviderModality.VIDEO_FRAME_IMAGE}),
        )

    async def test_rejects_thumbnail_only_and_out_of_order_frames_before_http(self):
        calls = []

        def handle(request):
            calls.append(request)
            return httpx.Response(200, json=_response())

        gateway = CloudflareQwenVisionGateway(self.provider(handle))
        thumbnail = ThumbnailEvidence(
            thumbnail_id="thumbnail-1",
            image_sha256=hashlib.sha256(self.images[0]).hexdigest(),
            source_url="https://example.test/thumbnail.jpg",
            provenance_id="thumbnail-source",
        )
        with self.assertRaises(UnsupportedProviderModality):
            await gateway.invoke(_request(thumbnails=((thumbnail, self.images[0]),)))
        with self.assertRaises(ValueError):
            await self.provider(handle).analyze(
                _request(frames=(self.frames[1], self.frames[0]))
            )
        self.assertEqual(calls, [])

    async def test_rejects_frame_payload_hash_mismatch_before_http(self):
        calls = []

        def handle(request):
            calls.append(request)
            return httpx.Response(200, json=_response())

        changed_payload = replace(
            self.frames[0],
            image_bytes=b"\xff\xd8\xff\xe0different-bytes\xff\xd9",
        )
        with self.assertRaises(ValueError):
            await self.provider(handle).analyze(
                _request(frames=(changed_payload,))
            )
        self.assertEqual(calls, [])

    async def test_maps_transport_timeout_without_leaking_request_details(self):
        def handle(_request):
            raise httpx.ReadTimeout("test-token-not-a-secret")

        with self.assertRaises(TimeoutError) as error:
            await self.provider(handle).analyze(_request(frames=self.frames))
        self.assertNotIn("test-token-not-a-secret", str(error.exception))

    async def test_rejects_truncated_provider_response(self):
        provider = self.provider(
            lambda _request: httpx.Response(
                200,
                json={
                    **_response("partial"),
                    "choices": [
                        {
                            "message": {"content": "partial"},
                            "finish_reason": "length",
                        }
                    ],
                },
            )
        )
        with self.assertRaises(InvalidProviderResponse):
            await provider.analyze(_request(frames=self.frames))

    async def test_http_failure_is_redacted_by_trusted_gateway(self):
        provider = self.provider(
            lambda _request: httpx.Response(
                403,
                json={"error": {"message": "echoed-secret test-token-not-a-secret"}},
            )
        )
        gateway = CloudflareQwenVisionGateway(provider)
        with self.assertRaises(ProviderGatewayError) as error:
            await gateway.invoke(_request(frames=self.frames))
        self.assertNotIn("test-token-not-a-secret", str(error.exception))
        self.assertIn("CloudflareQwenTransportError", str(error.exception))

    def test_requires_exact_cloudflare_endpoint_and_token(self):
        with self.assertRaises(ValueError):
            CloudflareQwenVisionProvider(
                base_url="https://attacker.example/client/v4/accounts/a/ai/v1",
                api_token="token",
            )
        with self.assertRaises(ValueError):
            CloudflareQwenVisionProvider(
                base_url=_BASE_URL,
                api_token="",
            )


if __name__ == "__main__":
    unittest.main()
