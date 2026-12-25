import asyncio
import hashlib
import sys
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from video_understanding.contracts import (
    AnalysisFailure,
    AnalysisFailureCode,
    AudioSegment,
    ClaimModality,
    EvidenceClaim,
    ExtractedFrame,
    ExtractionManifest,
    MediaAccessState,
    MediaProbeResult,
    MediaRole,
    MediaSource,
    MetadataEvidence,
    ProviderAnalysisRequest,
    ProviderAudioPayload,
    ProviderCapabilities,
    ProviderFramePayload,
    ProviderModality,
    ProviderResponse,
    SamplingSlot,
    SceneBoundary,
    SceneDetectionResult,
    ThumbnailEvidence,
    TimestampSource,
    VideoAnalysisRequest,
    VideoAnalysisStatus,
)
from video_understanding.providers.base import UnsupportedProviderModality
from video_understanding.providers.base import validate_provider_request
from video_understanding.validation import (
    validate_analysis,
)
from video_understanding.providers.base import (
    invoke_provider,
    make_provider_input_provenance,
)


def sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


class VideoUnderstandingValidationTests(unittest.TestCase):
    def setUp(self):
        self.media_hash = sha256(b"video bytes")
        self.source = MediaSource(
            source_id="video-1",
            platform="test",
            page_url="https://example.test/video-1",
            role=MediaRole.CANDIDATE,
            resolver="authorized-test-resolver",
            access_state=MediaAccessState.AUTHORIZED,
            provenance_id="source-record-1",
        )
        self.probe = MediaProbeResult(
            succeeded=True,
            supported=True,
            media_sha256=self.media_hash,
            byte_size=11,
            container="mp4",
            video_stream_present=True,
            video_duration_seconds=14.0,
            frame_rate_numerator=25,
            frame_rate_denominator=1,
            audio_stream_present=False,
        )
        self.manifest = ExtractionManifest(
            manifest_id="manifest-1",
            media_sha256=self.media_hash,
            decoder_name="test-decoder",
            decoder_version="1",
            time_base_numerator=1,
            time_base_denominator=1000,
            policy_version="v1",
        )
        self.frames = tuple(
            ExtractedFrame(
                frame_id=f"frame-{index}",
                image_sha256=sha256(f"image-{index}".encode()),
                media_sha256=self.media_hash,
                manifest_id=self.manifest.manifest_id,
                pts=index * 2000,
                pts_time_base_numerator=1,
                pts_time_base_denominator=1000,
                timestamp_seconds=float(index * 2),
                manifest_timestamp_seconds=float(index * 2),
                timestamp_source=TimestampSource.DECODER_PTS,
            )
            for index in range(8)
        )
        self.slots = tuple(
            SamplingSlot(f"slot-{index}", float(index * 2), f"frame-{index}")
            for index in range(8)
        )
        self.provider_request = ProviderAnalysisRequest(
            request_id="request-1",
            source_role=MediaRole.CANDIDATE,
            media_sha256=self.media_hash,
            frames=tuple(
                ProviderFramePayload(
                    frame=frame, image_bytes=f"image-{index}".encode()
                )
                for index, frame in enumerate(self.frames)
            ),
        )
        self.capabilities = ProviderCapabilities(
            modalities=frozenset({ProviderModality.VIDEO_FRAME_IMAGE}),
            accepted_image_formats=frozenset({"image/jpeg"}),
            max_images_per_request=48,
        )
        self.response = ProviderResponse(
            response_id="response-1",
            claims=(
                EvidenceClaim(
                    claim_id="claim-1",
                    text="The video shows a person cooking.",
                    modality=ClaimModality.VIDEO_VISUAL,
                    evidence_ids=("frame-0",),
                ),
            ),
        )

    def video_request(self, **changes):
        provider_input = make_provider_input_provenance(
            provider="test-provider", model="test-model", request=self.provider_request
        )
        request = VideoAnalysisRequest(
            request_id="request-1",
            source=self.source,
            probe=self.probe,
            extraction_manifest=self.manifest,
            frames=self.frames,
            sampling_slots=self.slots,
            scene_detection=SceneDetectionResult(
                succeeded=True,
                detector_name="test-scene-detector",
                detector_version="1",
            ),
            provider_input=provider_input,
        )
        return replace(request, **changes)

    def validate(self, request=None, response=None, capabilities=None, provider_request=None):
        request = request or self.video_request()
        provider_request = provider_request or self.provider_request
        capabilities = capabilities or self.capabilities
        response = response or self.response
        invocation = self.invoke_test_provider(
            provider_request,
            capabilities,
            response,
        )
        request = replace(request, provider_input=invocation.input_provenance)
        return validate_analysis(
            request,
            capabilities=invocation.capabilities,
            provider_request=provider_request,
            provider_response=invocation.response,
            execution_evidence=invocation.execution_evidence,
        )

    def invoke_test_provider(self, request, capabilities, response):
        class TestProvider:
            def __init__(self):
                self.capabilities = capabilities

            async def analyze(self, submitted_request):
                if submitted_request is not request:
                    raise AssertionError("wrapper changed the submitted provider request")
                return response

        return asyncio.run(
            invoke_provider(
                TestProvider(),
                request,
                provider_name="test-provider",
                model="test-model",
            )
        )

    def test_valid_evidence_passes_backend_validation(self):
        result = self.validate()
        self.assertEqual(result.status, VideoAnalysisStatus.VIDEO_CONTENT_ANALYZED)
        self.assertFalse(result.needs_visual_check)
        self.assertEqual(result.evidence.verified_frame_ids, tuple(
            frame.frame_id for frame in self.frames
        ))

    def test_untrusted_response_without_execution_evidence_is_rejected(self):
        request = self.video_request()
        result = validate_analysis(
            request,
            capabilities=self.capabilities,
            provider_request=self.provider_request,
            provider_response=self.response,
        )
        self.assertNotEqual(result.status, VideoAnalysisStatus.VIDEO_CONTENT_ANALYZED)
        self.assertTrue(any(
            "trusted execution evidence are missing" in failure.reason
            for failure in result.evidence.failures
        ))

    def test_tampered_execution_evidence_is_rejected(self):
        invocation = self.invoke_test_provider(
            self.provider_request, self.capabilities, self.response
        )
        forged_evidence = replace(
            invocation.execution_evidence,
            submitted_frame_ids=("invented-frame",),
        )
        request = self.video_request(provider_input=invocation.input_provenance)
        result = validate_analysis(
            request,
            capabilities=self.capabilities,
            provider_request=self.provider_request,
            provider_response=invocation.response,
            execution_evidence=forged_evidence,
        )
        self.assertNotEqual(result.status, VideoAnalysisStatus.VIDEO_CONTENT_ANALYZED)
        self.assertTrue(any(
            "trusted execution evidence" in failure.reason
            for failure in result.evidence.failures
        ))

    def test_fabricated_claim_reference_is_rejected(self):
        response = replace(
            self.response,
            claims=(
                replace(self.response.claims[0], evidence_ids=("invented-frame",)),
            ),
        )
        result = self.validate(response=response)
        self.assertEqual(result.rejected_claim_ids, ("claim-1",))
        self.assertNotEqual(result.status, VideoAnalysisStatus.VIDEO_CONTENT_ANALYZED)

    def test_provider_payload_with_wrong_image_hash_is_rejected(self):
        wrong_payload = replace(
            self.provider_request.frames[0], image_bytes=b"different image"
        )
        provider_request = replace(
            self.provider_request,
            frames=(wrong_payload,) + self.provider_request.frames[1:],
        )
        request = self.video_request(
            provider_input=make_provider_input_provenance(
                provider="test-provider", model="test-model", request=provider_request
            )
        )
        result = self.validate(request=request, provider_request=provider_request)
        self.assertNotEqual(result.status, VideoAnalysisStatus.VIDEO_CONTENT_ANALYZED)
        self.assertTrue(any(
            "do not match extracted frame hash" in failure.reason
            for failure in result.evidence.failures
        ))

    def test_frame_with_mismatched_source_media_hash_is_rejected(self):
        invalid_frame = replace(self.frames[0], media_sha256=sha256(b"other video"))
        request = self.video_request(frames=(invalid_frame,) + self.frames[1:])
        result = self.validate(request=request)
        self.assertNotEqual(result.status, VideoAnalysisStatus.VIDEO_CONTENT_ANALYZED)
        self.assertTrue(any(
            "frame_media_hash_mismatch" in failure.reason
            for failure in result.evidence.failures
        ))

    def test_missing_timestamp_is_rejected(self):
        invalid_frame = replace(self.frames[0], timestamp_seconds=None)
        request = self.video_request(frames=(invalid_frame,) + self.frames[1:])
        result = self.validate(request=request)
        self.assertNotEqual(result.status, VideoAnalysisStatus.VIDEO_CONTENT_ANALYZED)
        self.assertTrue(any(
            "frame_timestamp_not_finite" in failure.reason
            for failure in result.evidence.failures
        ))

    def test_timestamp_tolerance_uses_probed_frame_rate(self):
        altered_frame = replace(
            self.frames[0],
            timestamp_seconds=1.0,
            manifest_timestamp_seconds=1.0,
        )
        slots = (
            replace(self.slots[0], target_timestamp_seconds=1.0),
            *self.slots[1:],
        )
        request = self.video_request(
            frames=(altered_frame,) + self.frames[1:],
            sampling_slots=slots,
        )
        result = self.validate(request=request)
        self.assertNotEqual(result.status, VideoAnalysisStatus.VIDEO_CONTENT_ANALYZED)
        self.assertTrue(any(
            "frame_timestamp_disagrees_with_pts" in failure.reason
            for failure in result.evidence.failures
        ))

    def test_missing_probed_frame_rate_cannot_pass_timestamp_validation(self):
        request = self.video_request(
            probe=replace(
                self.probe,
                frame_rate_numerator=None,
                frame_rate_denominator=None,
            )
        )
        result = self.validate(request=request)
        self.assertNotEqual(result.status, VideoAnalysisStatus.VIDEO_CONTENT_ANALYZED)
        self.assertTrue(any(
            "valid frame rate" in failure.reason
            or "probed_frame_rate_unavailable" in failure.reason
            for failure in result.evidence.failures
        ))

    def test_invalid_probe_duration_does_not_upgrade_analysis(self):
        request = self.video_request(
            probe=replace(self.probe, video_duration_seconds="unknown")
        )
        result = self.validate(request=request)
        self.assertEqual(result.status, VideoAnalysisStatus.ANALYSIS_FAILED)
        self.assertIsNone(result.evidence.actual_video_duration_seconds)

    def test_text_only_provider_cannot_claim_visual_analysis(self):
        text_only = ProviderCapabilities(
            modalities=frozenset({ProviderModality.METADATA_TEXT})
        )
        with self.assertRaises(UnsupportedProviderModality):
            validate_provider_request(self.provider_request, text_only)
        result = validate_analysis(
            self.video_request(),
            capabilities=text_only,
            provider_request=self.provider_request,
            provider_response=self.response,
        )
        self.assertNotEqual(result.status, VideoAnalysisStatus.VIDEO_CONTENT_ANALYZED)

    def test_global_frame_cap_rejects_more_than_48_submitted_frames(self):
        provider_request = replace(
            self.provider_request,
            frames=(self.provider_request.frames * 6)
            + self.provider_request.frames[:1],
        )
        with self.assertRaisesRegex(UnsupportedProviderModality, "48-frame limit"):
            self.invoke_test_provider(
                provider_request,
                replace(self.capabilities, max_images_per_request=64),
                self.response,
            )

        request = self.video_request(
            provider_input=make_provider_input_provenance(
                provider="test-provider",
                model="test-model",
                request=provider_request,
            )
        )
        result = validate_analysis(
            request,
            capabilities=replace(self.capabilities, max_images_per_request=64),
            provider_request=provider_request,
            provider_response=self.response,
        )
        self.assertNotEqual(result.status, VideoAnalysisStatus.VIDEO_CONTENT_ANALYZED)
        self.assertTrue(any(
            "48-frame limit" in failure.reason
            or "sampling_budget_exceeded" in failure.reason
            for failure in result.evidence.failures
        ))

    def test_thumbnail_only_input_stays_thumbnail_only(self):
        thumbnail_bytes = b"thumbnail"
        thumbnail = ThumbnailEvidence(
            thumbnail_id="thumb-1",
            image_sha256=sha256(thumbnail_bytes),
            source_url="https://example.test/thumb.jpg",
            provenance_id="thumbnail-record-1",
        )
        provider_request = ProviderAnalysisRequest(
            request_id="request-1",
            source_role=MediaRole.CANDIDATE,
            media_sha256="",
            thumbnails=((thumbnail, thumbnail_bytes),),
        )
        capabilities = ProviderCapabilities(
            modalities=frozenset({ProviderModality.THUMBNAIL_IMAGE}),
            max_images_per_request=1,
        )
        provider_input = make_provider_input_provenance(
            provider="test-provider", model="test-model", request=provider_request
        )
        request = VideoAnalysisRequest(
            request_id="request-1",
            source=self.source,
            thumbnails=(thumbnail,),
            provider_input=provider_input,
        )
        response = ProviderResponse(
            response_id="response-1",
            claims=(
                EvidenceClaim(
                    "thumb-claim",
                    "The thumbnail shows food.",
                    ClaimModality.THUMBNAIL,
                    ("thumb-1",),
                ),
            ),
        )
        result = self.validate(
            request=request,
            response=response,
            capabilities=capabilities,
            provider_request=provider_request,
        )
        self.assertEqual(result.status, VideoAnalysisStatus.THUMBNAIL_ONLY)
        self.assertTrue(result.needs_visual_check)

    def test_metadata_only_input_stays_metadata_only(self):
        metadata = MetadataEvidence(
            evidence_id="caption-1",
            field_name="caption",
            value="A clip caption",
            provenance_id="metadata-record-1",
        )
        provider_request = ProviderAnalysisRequest(
            request_id="request-1",
            source_role=MediaRole.CANDIDATE,
            media_sha256="",
            metadata=(metadata,),
        )
        capabilities = ProviderCapabilities(
            modalities=frozenset({ProviderModality.METADATA_TEXT})
        )
        provider_input = make_provider_input_provenance(
            provider="test-provider", model="test-model", request=provider_request
        )
        request = VideoAnalysisRequest(
            request_id="request-1",
            source=self.source,
            metadata=(metadata,),
            provider_input=provider_input,
        )
        result = self.validate(
            request=request,
            response=ProviderResponse("response-1"),
            capabilities=capabilities,
            provider_request=provider_request,
        )
        self.assertEqual(result.status, VideoAnalysisStatus.METADATA_ONLY)
        self.assertTrue(result.needs_visual_check)

    def test_too_few_frames_cannot_be_complete(self):
        frames = self.frames[:7]
        slots = self.slots[:7]
        provider_request = replace(
            self.provider_request, frames=self.provider_request.frames[:7]
        )
        request = self.video_request(
            frames=frames,
            sampling_slots=slots,
            provider_input=make_provider_input_provenance(
                provider="test-provider", model="test-model", request=provider_request
            ),
        )
        result = self.validate(request, provider_request=provider_request)
        self.assertEqual(result.status, VideoAnalysisStatus.PARTIAL_VIDEO_ANALYSIS)
        self.assertTrue(any(
            "fewer_than_8_provider_analyzed_frames" in failure.reason
            for failure in result.evidence.failures
        ))

    def test_insufficient_sample_slot_coverage_cannot_be_complete(self):
        provider_request = replace(
            self.provider_request,
            frames=self.provider_request.frames[:-1],
        )
        result = self.validate(provider_request=provider_request)
        self.assertEqual(result.status, VideoAnalysisStatus.PARTIAL_VIDEO_ANALYSIS)
        self.assertLess(result.evidence.video_sample_slot_coverage, 0.90)

    def test_insufficient_scene_coverage_cannot_be_complete(self):
        frames = tuple(
            replace(
                frame,
                frame_id=f"long-frame-{index}",
                pts=index * 5000,
                timestamp_seconds=float(index * 5),
                manifest_timestamp_seconds=float(index * 5),
                image_sha256=sha256(f"long-image-{index}".encode()),
            )
            for index, frame in enumerate(
                self.frames + self.frames[1:6]
            )
        )
        provider_request = ProviderAnalysisRequest(
            request_id="request-1",
            source_role=MediaRole.CANDIDATE,
            media_sha256=self.media_hash,
            frames=tuple(
                ProviderFramePayload(
                    frame=frame,
                    image_bytes=f"long-image-{index}".encode(),
                )
                for index, frame in enumerate(frames)
            ),
        )
        slots = tuple(
            SamplingSlot(f"long-slot-{index}", float(index * 5), frame.frame_id)
            for index, frame in enumerate(frames)
        )
        probe = replace(self.probe, video_duration_seconds=60.0)
        scene = SceneDetectionResult(
            succeeded=True,
            detector_name="test-scene-detector",
            detector_version="1",
            boundaries=(
                SceneBoundary(
                    boundary_id="scene-1",
                    timestamp_seconds=2.5,
                    media_sha256=self.media_hash,
                    detector_name="test-scene-detector",
                    detector_version="1",
                ),
            ),
        )
        provider_input = make_provider_input_provenance(
            provider="test-provider", model="test-model", request=provider_request
        )
        request = self.video_request(
            probe=probe,
            frames=frames,
            sampling_slots=slots,
            scene_detection=scene,
            provider_input=provider_input,
        )
        result = self.validate(
            request=request, provider_request=provider_request
        )
        self.assertEqual(result.status, VideoAnalysisStatus.PARTIAL_VIDEO_ANALYSIS)
        self.assertEqual(result.evidence.scene_change_coverage, 0.0)
        self.assertEqual(result.evidence.scene_boundaries, scene.boundaries)

    def test_insufficient_audio_coverage_remains_partial(self):
        audio_bytes = b"audio"
        segment = AudioSegment(
            segment_id="audio-1",
            audio_sha256=sha256(audio_bytes),
            media_sha256=self.media_hash,
            start_seconds=0,
            end_seconds=6,
            sample_rate_hz=16000,
            channels=1,
            extraction_manifest_id=self.manifest.manifest_id,
        )
        probe = replace(
            self.probe, audio_stream_present=True, audio_duration_seconds=14
        )
        provider_request = replace(
            self.provider_request,
            audio_segments=(ProviderAudioPayload(segment, audio_bytes),),
        )
        capabilities = replace(
            self.capabilities,
            modalities=frozenset({
                ProviderModality.VIDEO_FRAME_IMAGE,
                ProviderModality.AUDIO_SEGMENT,
            }),
            accepts_audio_segments=True,
        )
        request = self.video_request(
            probe=probe,
            audio_segments=(segment,),
            provider_input=make_provider_input_provenance(
                provider="test-provider", model="test-model", request=provider_request
            ),
        )
        result = self.validate(
            request=request,
            capabilities=capabilities,
            provider_request=provider_request,
        )
        self.assertEqual(result.status, VideoAnalysisStatus.PARTIAL_VIDEO_ANALYSIS)
        self.assertLess(result.evidence.audio_coverage, 0.90)

    def test_provider_failure_is_explicit_without_execution_receipt(self):
        request = self.video_request(
            failure=AnalysisFailure(
                code=AnalysisFailureCode.PROVIDER_FAILED,
                stage="provider",
                reason="provider timed out before returning a response",
            )
        )
        result = validate_analysis(
            request,
            capabilities=self.capabilities,
            provider_request=self.provider_request,
        )
        self.assertEqual(result.status, VideoAnalysisStatus.ANALYSIS_FAILED)
        self.assertEqual(len(result.evidence.verified_frame_ids), 8)
        self.assertTrue(any(
            failure.code.value == "PROVIDER_FAILED"
            for failure in result.evidence.failures
        ))


if __name__ == "__main__":
    unittest.main()
