"""Backend validation for media provenance, provider inputs, and analysis status."""

from __future__ import annotations

import math
import re

from .contracts import (
    AnalysisFailure,
    AnalysisFailureCode,
    ClaimModality,
    ExtractionManifest,
    ExtractedFrame,
    MediaAccessState,
    MediaProbeResult,
    ProviderAnalysisRequest,
    ProviderCapabilities,
    ProviderExecutionEvidence,
    ProviderInput,
    ProviderModality,
    ProviderResponse,
    SamplingSlot,
    SceneDetectionResult,
    TimestampSource,
    VideoAnalysisRequest,
    VideoAnalysisResult,
    VideoAnalysisStatus,
    VideoEvidence,
)
from .policy import MAX_SUPPORTED_DURATION_SECONDS, evaluate_acceptance
from .providers.base import (
    UnsupportedProviderModality,
    is_trusted_execution_evidence,
    make_provider_input_provenance,
    validate_provider_request,
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class EvidenceValidationError(ValueError):
    """Provider/extraction evidence is inconsistent with backend records."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _valid_hash(value: str | None) -> bool:
    return bool(value and _SHA256_RE.fullmatch(value))


def _finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _probed_frame_duration_seconds(
    probe: MediaProbeResult | None,
) -> float | None:
    if probe is None:
        return None
    numerator = probe.frame_rate_numerator
    denominator = probe.frame_rate_denominator
    if (
        not isinstance(numerator, int)
        or isinstance(numerator, bool)
        or not isinstance(denominator, int)
        or isinstance(denominator, bool)
        or numerator <= 0
        or denominator <= 0
    ):
        return None
    try:
        duration = denominator / numerator
    except OverflowError:
        return None
    return duration if math.isfinite(duration) and duration > 0 else None


def _valid_scene_detection(
    request: VideoAnalysisRequest,
    probe: MediaProbeResult,
    failures: list[AnalysisFailure],
) -> SceneDetectionResult | None:
    detection = request.scene_detection
    if detection is None or not detection.succeeded:
        return detection
    seen: set[str] = set()
    for boundary in detection.boundaries:
        if (
            not boundary.boundary_id
            or boundary.boundary_id in seen
            or boundary.detector_name != detection.detector_name
            or boundary.detector_version != detection.detector_version
            or not _valid_hash(boundary.media_sha256)
            or boundary.media_sha256 != probe.media_sha256
            or not _finite_number(boundary.timestamp_seconds)
            or not _finite_number(probe.video_duration_seconds)
            or not 0 <= boundary.timestamp_seconds <= probe.video_duration_seconds
        ):
            _record_failure(
                failures,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "scene_validation",
                f"{boundary.boundary_id or '<missing>'}: scene boundary provenance is invalid",
            )
            return SceneDetectionResult(
                succeeded=False,
                detector_name=detection.detector_name,
                detector_version=detection.detector_version,
                boundaries=(),
                failure_reason="scene boundary provenance is invalid",
            )
        seen.add(boundary.boundary_id)
    return detection


def _record_failure(
    failures: list[AnalysisFailure],
    code: AnalysisFailureCode,
    stage: str,
    reason: str,
) -> None:
    failure = AnalysisFailure(code=code, stage=stage, reason=reason)
    if failure not in failures:
        failures.append(failure)


def _validate_frame(
    frame: ExtractedFrame,
    probe: MediaProbeResult,
    manifest: ExtractionManifest | None,
    probed_frame_duration_seconds: float | None,
) -> str | None:
    duration = probe.video_duration_seconds
    if not _valid_hash(frame.image_sha256):
        return "invalid_frame_image_sha256"
    if not _valid_hash(frame.media_sha256) or frame.media_sha256 != probe.media_sha256:
        return "frame_media_hash_mismatch"
    if manifest is None or frame.manifest_id != manifest.manifest_id:
        return "frame_extraction_manifest_missing_or_mismatched"
    integer_values = (
        frame.pts,
        frame.pts_time_base_numerator,
        frame.pts_time_base_denominator,
        manifest.time_base_numerator,
        manifest.time_base_denominator,
    )
    if not all(
        isinstance(value, int) and not isinstance(value, bool)
        for value in integer_values
    ):
        return "frame_pts_or_time_base_invalid"
    if (
        not _valid_hash(manifest.media_sha256)
        or manifest.media_sha256 != probe.media_sha256
    ):
        return "manifest_media_hash_mismatch"
    if (
        frame.pts_time_base_numerator <= 0
        or frame.pts_time_base_denominator <= 0
        or frame.pts_time_base_numerator != manifest.time_base_numerator
        or frame.pts_time_base_denominator != manifest.time_base_denominator
    ):
        return "frame_time_base_missing_or_mismatched"
    values = (frame.timestamp_seconds, frame.manifest_timestamp_seconds)
    if not all(_finite_number(value) for value in values):
        return "frame_timestamp_not_finite"
    if frame.timestamp_source is not TimestampSource.DECODER_PTS:
        return "frame_timestamp_provenance_unverifiable"
    if (
        not _finite_number(probed_frame_duration_seconds)
        or probed_frame_duration_seconds <= 0
    ):
        return "probed_frame_rate_unavailable"
    if not _finite_number(duration) or duration <= 0:
        return "video_duration_unavailable"
    if not 0 <= frame.timestamp_seconds <= duration:
        return "frame_timestamp_out_of_range"
    if frame.pts < 0:
        return "frame_pts_out_of_range"
    pts_timestamp = (
        frame.pts
        * frame.pts_time_base_numerator
        / frame.pts_time_base_denominator
    )
    tolerance = probed_frame_duration_seconds
    if abs(frame.timestamp_seconds - pts_timestamp) > tolerance:
        return "frame_timestamp_disagrees_with_pts"
    if abs(frame.manifest_timestamp_seconds - pts_timestamp) > tolerance:
        return "manifest_timestamp_disagrees_with_pts"
    return None


def _valid_frames(
    request: VideoAnalysisRequest,
    probe: MediaProbeResult,
    probed_frame_duration_seconds: float | None,
    failures: list[AnalysisFailure],
) -> dict[str, ExtractedFrame]:
    frames: dict[str, ExtractedFrame] = {}
    previous_timestamp: float | None = None
    for frame in request.frames:
        reason = None
        if not frame.frame_id or frame.frame_id in frames:
            reason = "frame_id_missing_or_duplicate"
        else:
            reason = _validate_frame(
                frame,
                probe,
                request.extraction_manifest,
                probed_frame_duration_seconds,
            )
        if reason:
            _record_failure(
                failures,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "frame_validation",
                f"{frame.frame_id or '<missing>'}: {reason}",
            )
            continue
        if previous_timestamp is not None and frame.timestamp_seconds <= previous_timestamp:
            _record_failure(
                failures,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "frame_validation",
                f"{frame.frame_id}: frame PTS order is not strictly increasing",
            )
            continue
        frames[frame.frame_id] = frame
        previous_timestamp = frame.timestamp_seconds
    return frames


def _valid_audio_segments(
    request: VideoAnalysisRequest,
    probe: MediaProbeResult,
    failures: list[AnalysisFailure],
) -> dict:
    segments = {}
    manifest = request.extraction_manifest
    for segment in request.audio_segments:
        reason = None
        if not segment.segment_id or segment.segment_id in segments:
            reason = "audio_segment_id_missing_or_duplicate"
        elif not _valid_hash(segment.audio_sha256):
            reason = "audio_segment_hash_invalid"
        elif (
            not _valid_hash(segment.media_sha256)
            or segment.media_sha256 != probe.media_sha256
        ):
            reason = "audio_segment_media_hash_mismatch"
        elif manifest is None or segment.extraction_manifest_id != manifest.manifest_id:
            reason = "audio_extraction_manifest_missing_or_mismatched"
        elif (
            not _valid_hash(manifest.media_sha256)
            or manifest.media_sha256 != probe.media_sha256
            or probe.audio_stream_present is not True
        ):
            reason = "audio_manifest_or_stream_mismatch"
        elif (
            not _finite_number(segment.start_seconds)
            or not _finite_number(segment.end_seconds)
            or segment.start_seconds < 0
            or segment.end_seconds <= segment.start_seconds
            or not _finite_number(probe.audio_duration_seconds)
            or probe.audio_duration_seconds <= 0
            or segment.end_seconds > probe.audio_duration_seconds
        ):
            reason = "audio_segment_timestamps_invalid"
        elif (
            not isinstance(segment.sample_rate_hz, int)
            or isinstance(segment.sample_rate_hz, bool)
            or not isinstance(segment.channels, int)
            or isinstance(segment.channels, bool)
            or segment.sample_rate_hz <= 0
            or segment.channels <= 0
        ):
            reason = "audio_segment_stream_metadata_invalid"
        if reason:
            _record_failure(
                failures,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "audio_validation",
                f"{segment.segment_id or '<missing>'}: {reason}",
            )
            continue
        segments[segment.segment_id] = segment
    return segments


def _validate_provider_provenance(
    *,
    request: VideoAnalysisRequest,
    probe: MediaProbeResult | None,
    capabilities: ProviderCapabilities | None,
    provider_request: ProviderAnalysisRequest | None,
    provider_response: ProviderResponse | None,
    execution_evidence: ProviderExecutionEvidence | None,
    failures: list[AnalysisFailure],
) -> tuple[ProviderInput | None, bool]:
    provenance = request.provider_input
    if provenance is None:
        if (
            provider_request is not None
            or capabilities is not None
            or provider_response is not None
            or execution_evidence is not None
        ):
            _record_failure(
                failures,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "provider_input_validation",
                "provider payload has no backend provenance record",
            )
        return None, provenance is None
    if (
        provider_request is None
        or capabilities is None
        or provider_response is None
        or execution_evidence is None
    ):
        _record_failure(
            failures,
            AnalysisFailureCode.EVIDENCE_INVALID,
            "provider_input_validation",
            "provider payload, output, capabilities, or trusted execution evidence are missing",
        )
        return None, False
    try:
        validate_provider_request(provider_request, capabilities)
    except UnsupportedProviderModality as exc:
        _record_failure(
            failures,
            AnalysisFailureCode.EVIDENCE_INVALID,
            "provider_capability_validation",
            str(exc),
        )
        return None, False

    expected = make_provider_input_provenance(
        provider=provenance.provider,
        model=provenance.model,
        request=provider_request,
    )
    invalid = (
        provider_request.source_role is not request.source.role
        or provenance.request_id != request.request_id
        or provenance.request_id != provider_request.request_id
        or provenance.request_payload_sha256 != expected.request_payload_sha256
        or provenance.modalities != expected.modalities
        or provenance.media_sha256 != expected.media_sha256
        or provenance.frame_ids != expected.frame_ids
        or dict(provenance.frame_payload_sha256) != dict(expected.frame_payload_sha256)
        or provenance.audio_segment_ids != expected.audio_segment_ids
        or dict(provenance.audio_payload_sha256) != dict(expected.audio_payload_sha256)
        or provenance.thumbnail_ids != expected.thumbnail_ids
        or dict(provenance.thumbnail_payload_sha256)
        != dict(expected.thumbnail_payload_sha256)
        or provenance.metadata_evidence_ids != expected.metadata_evidence_ids
        or len(set(expected.frame_ids)) != len(expected.frame_ids)
        or len(set(expected.audio_segment_ids)) != len(expected.audio_segment_ids)
        or len(set(expected.thumbnail_ids)) != len(expected.thumbnail_ids)
        or (
            bool(expected.frame_ids or expected.audio_segment_ids)
            and (
                probe is None
                or probe.media_sha256 != expected.media_sha256
                or expected.media_sha256 != provenance.media_sha256
            )
        )
    )
    execution_invalid = (
        not is_trusted_execution_evidence(execution_evidence)
        or not execution_evidence.request_completed
        or execution_evidence.invocation_id == ""
        or execution_evidence.provider != provenance.provider
        or execution_evidence.model != provenance.model
        or execution_evidence.request_id != request.request_id
        or execution_evidence.request_payload_sha256
        != expected.request_payload_sha256
        or execution_evidence.modalities != expected.modalities
        or execution_evidence.media_sha256 != expected.media_sha256
        or execution_evidence.submitted_frame_ids != expected.frame_ids
        or execution_evidence.submitted_audio_segment_ids
        != expected.audio_segment_ids
        or execution_evidence.submitted_thumbnail_ids != expected.thumbnail_ids
        or execution_evidence.response_id != provider_response.response_id
        or not provider_response.response_id
    )
    if invalid or execution_invalid:
        _record_failure(
            failures,
            AnalysisFailureCode.EVIDENCE_INVALID,
            "provider_input_validation",
            "provider input or trusted execution evidence does not match the invocation",
        )
        return None, False

    expected_frames = {frame.frame_id: frame for frame in request.frames}
    for frame_id, payload_hash in expected.frame_payload_sha256.items():
        frame = expected_frames.get(frame_id)
        if frame is None or payload_hash != frame.image_sha256:
            _record_failure(
                failures,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "provider_input_validation",
                f"{frame_id}: provider image bytes do not match extracted frame hash",
            )
            return None, False
    expected_audio = {
        segment.segment_id: segment for segment in request.audio_segments
    }
    for segment_id, payload_hash in expected.audio_payload_sha256.items():
        segment = expected_audio.get(segment_id)
        if segment is None or payload_hash != segment.audio_sha256:
            _record_failure(
                failures,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "provider_input_validation",
                f"{segment_id}: provider audio bytes do not match extracted segment hash",
            )
            return None, False
    expected_thumbnails = {
        thumbnail.thumbnail_id: thumbnail for thumbnail in request.thumbnails
    }
    for thumbnail_id, payload_hash in expected.thumbnail_payload_sha256.items():
        thumbnail = expected_thumbnails.get(thumbnail_id)
        if thumbnail is None or payload_hash != thumbnail.image_sha256:
            _record_failure(
                failures,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "provider_input_validation",
                f"{thumbnail_id}: provider image bytes do not match thumbnail hash",
            )
            return None, False
    return provenance, True


def _validate_claims(
    response: ProviderResponse,
    *,
    processed_frame_ids: frozenset[str],
    processed_audio_ids: frozenset[str],
    processed_thumbnail_ids: frozenset[str],
    metadata_ids: frozenset[str],
) -> tuple[tuple, tuple[str, ...]]:
    accepted = []
    rejected = []
    for claim in response.claims:
        allowed: frozenset[str]
        if claim.modality is ClaimModality.VIDEO_VISUAL:
            allowed = processed_frame_ids
        elif claim.modality is ClaimModality.AUDIO:
            allowed = processed_audio_ids
        elif claim.modality is ClaimModality.THUMBNAIL:
            allowed = processed_thumbnail_ids
        else:
            allowed = metadata_ids
        if (
            not claim.claim_id
            or not claim.text.strip()
            or not claim.evidence_ids
            or len(set(claim.evidence_ids)) != len(claim.evidence_ids)
            or not set(claim.evidence_ids).issubset(allowed)
        ):
            rejected.append(claim.claim_id or "<missing-claim-id>")
        else:
            accepted.append(claim)
    seen_claim_ids: set[str] = set()
    unique_accepted = []
    for claim in accepted:
        if claim.claim_id in seen_claim_ids:
            rejected.append(claim.claim_id)
        else:
            seen_claim_ids.add(claim.claim_id)
            unique_accepted.append(claim)
    return tuple(unique_accepted), tuple(rejected)


def _terminal_result(
    request: VideoAnalysisRequest,
    status: VideoAnalysisStatus,
    failures: list[AnalysisFailure],
    *,
    claims: tuple = (),
    rejected_claim_ids: tuple[str, ...] = (),
    media_sha256: str | None = None,
    duration: float | None = None,
    provider: ProviderInput | None = None,
) -> VideoAnalysisResult:
    evidence = VideoEvidence(
        source=request.source,
        media_sha256=media_sha256,
        actual_video_duration_seconds=duration,
        extracted_frame_count=0,
        frame_timestamps_seconds=(),
        verified_frame_ids=(),
        audio_available=(
            request.probe.audio_stream_present if request.probe else None
        ),
        audio_coverage=None,
        video_sample_slot_coverage=None,
        maximum_sampling_gap_seconds=None,
        scene_change_coverage=None,
        provider=provider.provider if provider else None,
        model=provider.model if provider else None,
        provider_request_id=provider.request_id if provider else None,
        provider_response_id=None,
        scene_boundaries=(),
        claims=claims,
        metadata=request.metadata,
        uncertainties=(),
        failures=tuple(failures),
    )
    return VideoAnalysisResult(
        status=status,
        evidence=evidence,
        rejected_claim_ids=rejected_claim_ids,
        needs_visual_check=True,
    )


def validate_analysis(
    request: VideoAnalysisRequest,
    *,
    capabilities: ProviderCapabilities | None = None,
    provider_request: ProviderAnalysisRequest | None = None,
    provider_response: ProviderResponse | None = None,
    execution_evidence: ProviderExecutionEvidence | None = None,
) -> VideoAnalysisResult:
    """Validate evidence and compute final status without accepting model status."""
    failures = list(request.failures)
    if request.failure is not None and request.failure not in failures:
        failures.append(request.failure)
    source_access = request.source.access_state
    if source_access is MediaAccessState.ACCESS_DENIED:
        _record_failure(
            failures,
            AnalysisFailureCode.MEDIA_ACCESS_DENIED,
            "media_resolution",
            "media access was denied",
        )
        return _terminal_result(
            request, VideoAnalysisStatus.MEDIA_ACCESS_DENIED, failures
        )
    if source_access is MediaAccessState.UNAVAILABLE:
        _record_failure(
            failures,
            AnalysisFailureCode.MEDIA_UNAVAILABLE,
            "media_resolution",
            "media was unavailable",
        )
        return _terminal_result(request, VideoAnalysisStatus.MEDIA_UNAVAILABLE, failures)

    probe = request.probe
    if probe is not None and probe.supported is False:
        _record_failure(
            failures,
            AnalysisFailureCode.UNSUPPORTED_MEDIA,
            "probe",
            probe.failure_reason or "media format is unsupported",
        )
        return _terminal_result(
            request,
            VideoAnalysisStatus.UNSUPPORTED_MEDIA,
            failures,
            media_sha256=probe.media_sha256,
            duration=probe.video_duration_seconds,
        )
    if _finite_number(probe.video_duration_seconds if probe else None):
        if probe.video_duration_seconds > MAX_SUPPORTED_DURATION_SECONDS:
            _record_failure(
                failures,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "probe",
                "video duration exceeds the v1 180-second limit",
            )
            return _terminal_result(
                request,
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                failures,
                media_sha256=probe.media_sha256,
                duration=probe.video_duration_seconds,
            )

    if probe is None or not probe.succeeded or probe.video_stream_present is not True:
        if probe is not None and not probe.succeeded:
            _record_failure(
                failures,
                AnalysisFailureCode.PROBE_FAILED,
                "probe",
                probe.failure_reason or "media probe failed",
            )
            status = VideoAnalysisStatus.ANALYSIS_FAILED
        elif probe is not None and probe.video_stream_present is False:
            _record_failure(
                failures,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "probe",
                "media has no video stream",
            )
            status = VideoAnalysisStatus.UNSUPPORTED_MEDIA
        else:
            status = VideoAnalysisStatus.METADATA_ONLY
        if (
            provider_response is None
            and execution_evidence is None
            and request.provider_input is None
        ):
            return _terminal_result(request, status, failures)

    if probe is not None and probe.succeeded and not _valid_hash(probe.media_sha256):
        _record_failure(
            failures,
            AnalysisFailureCode.EVIDENCE_INVALID,
            "probe_validation",
            "successful probe has no valid media SHA-256",
        )
        return _terminal_result(
            request, VideoAnalysisStatus.ANALYSIS_FAILED, failures
        )

    if probe is not None and probe.succeeded:
        if probe.supported is not True:
            _record_failure(
                failures,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "probe_validation",
                "successful probe did not confirm supported media",
            )
        if (
            not isinstance(probe.byte_size, int)
            or isinstance(probe.byte_size, bool)
            or probe.byte_size <= 0
            or not probe.container
        ):
            _record_failure(
                failures,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "probe_validation",
                "successful probe has invalid media size or container provenance",
            )
        if (
            probe.video_stream_present is True
            and (
                not _finite_number(probe.video_duration_seconds)
                or probe.video_duration_seconds <= 0
            )
        ):
            _record_failure(
                failures,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "probe_validation",
                "successful video probe has no valid duration",
            )
        if (
            probe.video_stream_present is True
            and _probed_frame_duration_seconds(probe) is None
        ):
            _record_failure(
                failures,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "probe_validation",
                "successful video probe has no valid frame rate",
            )

    valid_frames: dict[str, ExtractedFrame] = {}
    valid_audio: dict = {}
    if probe is not None and probe.succeeded:
        valid_frames = _valid_frames(
            request,
            probe,
            _probed_frame_duration_seconds(probe),
            failures,
        )
        valid_audio = _valid_audio_segments(request, probe, failures)

    provenance, provenance_valid = _validate_provider_provenance(
        request=request,
        probe=probe,
        capabilities=capabilities,
        provider_request=provider_request,
        provider_response=provider_response,
        execution_evidence=execution_evidence,
        failures=failures,
    )

    response = provider_response
    processed_frames: set[str] = set()
    processed_audio: set[str] = set()
    processed_thumbnails: set[str] = set()
    provider_response_id = None
    claims: tuple = ()
    rejected_claim_ids: tuple[str, ...] = ()
    if (
        response is not None
        and provenance is not None
        and provenance_valid
        and execution_evidence is not None
    ):
        provider_response_id = execution_evidence.response_id
        processed_frames = (
            set(execution_evidence.submitted_frame_ids) & valid_frames.keys()
        )
        processed_audio = (
            set(execution_evidence.submitted_audio_segment_ids) & valid_audio.keys()
        )
        processed_thumbnails = (
            set(execution_evidence.submitted_thumbnail_ids)
            & set(provenance.thumbnail_ids)
        )
        claims, rejected_claim_ids = _validate_claims(
            response,
            processed_frame_ids=frozenset(processed_frames),
            processed_audio_ids=frozenset(processed_audio),
            processed_thumbnail_ids=frozenset(processed_thumbnails),
            metadata_ids=frozenset(provenance.metadata_evidence_ids),
        )
        if rejected_claim_ids:
            _record_failure(
                failures,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "claim_validation",
                "one or more claims cited missing, fabricated, or mismatched evidence",
            )

    if request.failure and request.failure.code in (
        AnalysisFailureCode.MEDIA_ACCESS_DENIED,
        AnalysisFailureCode.MEDIA_UNAVAILABLE,
        AnalysisFailureCode.UNSUPPORTED_MEDIA,
    ):
        status_by_failure = {
            AnalysisFailureCode.MEDIA_ACCESS_DENIED: VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
            AnalysisFailureCode.MEDIA_UNAVAILABLE: VideoAnalysisStatus.MEDIA_UNAVAILABLE,
            AnalysisFailureCode.UNSUPPORTED_MEDIA: VideoAnalysisStatus.UNSUPPORTED_MEDIA,
        }
        return _terminal_result(
            request,
            status_by_failure[request.failure.code],
            failures,
            provider=provenance,
        )

    evaluation = None
    scene_boundaries = ()
    if (
        probe is not None
        and probe.succeeded
        and probe.video_stream_present is True
        and _finite_number(probe.video_duration_seconds)
        and probe.video_duration_seconds > 0
    ):
        scene_detection = _valid_scene_detection(request, probe, failures)
        if scene_detection is not None and scene_detection.succeeded:
            scene_boundaries = scene_detection.boundaries
        evaluation = evaluate_acceptance(
            duration_seconds=probe.video_duration_seconds,
            source_frame_duration_seconds=_probed_frame_duration_seconds(probe),
            submitted_frame_count=(
                len(provider_request.frames) if provider_request is not None else 0
            ),
            frames_by_id=valid_frames,
            slots=request.sampling_slots,
            processed_frame_ids=frozenset(processed_frames),
            audio_stream_present=probe.audio_stream_present,
            audio_duration_seconds=probe.audio_duration_seconds,
            audio_segments_by_id=valid_audio,
            processed_audio_segment_ids=frozenset(processed_audio),
            scene_detection=scene_detection,
        )
        for reason in evaluation.failures:
            _record_failure(
                failures,
                AnalysisFailureCode.EVIDENCE_INVALID
                if reason in (
                    "unsupported_video_duration",
                    "scene_detection_unavailable_or_failed",
                )
                else AnalysisFailureCode.EXTRACTION_FAILED,
                "acceptance_policy",
                reason,
            )

    actual_frame_analysis = bool(processed_frames)
    actual_audio_analysis = bool(processed_audio)
    if actual_frame_analysis or actual_audio_analysis:
        if (
            evaluation is not None
            and evaluation.complete
            and response is not None
            and execution_evidence is not None
            and execution_evidence.request_completed
            and provenance_valid
            and not rejected_claim_ids
            and not any(
                failure.code
                in (
                    AnalysisFailureCode.EVIDENCE_INVALID,
                    AnalysisFailureCode.EXTRACTION_FAILED,
                    AnalysisFailureCode.PROVIDER_FAILED,
                )
                for failure in failures
            )
        ):
            status = VideoAnalysisStatus.VIDEO_CONTENT_ANALYZED
        else:
            status = VideoAnalysisStatus.PARTIAL_VIDEO_ANALYSIS
    elif processed_thumbnails:
        status = VideoAnalysisStatus.THUMBNAIL_ONLY
    elif (
        response is not None
        and execution_evidence is not None
        and provenance is not None
        and ProviderModality.METADATA_TEXT in provenance.modalities
        and provenance.modalities.issubset(
            {ProviderModality.METADATA_TEXT, ProviderModality.THUMBNAIL_IMAGE}
        )
    ):
        status = VideoAnalysisStatus.METADATA_ONLY
    elif (
        provider_request is not None
        or request.provider_input is not None
        or request.frames
        or request.audio_segments
        or not provenance_valid
    ):
        status = VideoAnalysisStatus.ANALYSIS_FAILED
        if request.frames or request.audio_segments:
            _record_failure(
                failures,
                AnalysisFailureCode.PROVIDER_FAILED,
                "provider",
                "no actual media evidence was confirmed as analyzed",
            )
    else:
        status = VideoAnalysisStatus.METADATA_ONLY

    all_timestamps = tuple(sorted(frame.timestamp_seconds for frame in valid_frames.values()))
    uncertainty = ("Sampled frames are not continuous video viewing.",) if (
        actual_frame_analysis or actual_audio_analysis
    ) else ()
    evidence = VideoEvidence(
        source=request.source,
        media_sha256=probe.media_sha256 if probe else None,
        actual_video_duration_seconds=(
            probe.video_duration_seconds
            if probe and _finite_number(probe.video_duration_seconds)
            else None
        ),
        extracted_frame_count=len(valid_frames),
        frame_timestamps_seconds=all_timestamps,
        verified_frame_ids=tuple(valid_frames),
        audio_available=probe.audio_stream_present if probe else None,
        audio_coverage=evaluation.audio_coverage if evaluation else None,
        video_sample_slot_coverage=(
            evaluation.video_sample_slot_coverage if evaluation else None
        ),
        maximum_sampling_gap_seconds=(
            evaluation.maximum_sampling_gap_seconds if evaluation else None
        ),
        scene_change_coverage=(
            evaluation.scene_change_coverage if evaluation else None
        ),
        provider=provenance.provider if provenance else None,
        model=provenance.model if provenance else None,
        provider_request_id=provenance.request_id if provenance else None,
        provider_response_id=provider_response_id,
        scene_boundaries=scene_boundaries,
        claims=claims,
        metadata=request.metadata,
        uncertainties=uncertainty,
        failures=tuple(failures),
    )
    return VideoAnalysisResult(
        status=status,
        evidence=evidence,
        rejected_claim_ids=rejected_claim_ids,
        needs_visual_check=status is not VideoAnalysisStatus.VIDEO_CONTENT_ANALYZED,
    )


def validate_provider_response(
    request: VideoAnalysisRequest,
    response: ProviderResponse,
    *,
    capabilities: ProviderCapabilities | None = None,
    provider_request: ProviderAnalysisRequest | None = None,
    execution_evidence: ProviderExecutionEvidence | None = None,
) -> VideoAnalysisResult:
    """Validate an untrusted provider response and assign status in the backend."""
    return validate_analysis(
        request,
        capabilities=capabilities,
        provider_request=provider_request,
        provider_response=response,
        execution_evidence=execution_evidence,
    )
