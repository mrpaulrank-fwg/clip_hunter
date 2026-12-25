"""Typed contracts for auditable, evidence-grounded video analysis."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping


class VideoAnalysisStatus(str, Enum):
    VIDEO_CONTENT_ANALYZED = "VIDEO_CONTENT_ANALYZED"
    PARTIAL_VIDEO_ANALYSIS = "PARTIAL_VIDEO_ANALYSIS"
    THUMBNAIL_ONLY = "THUMBNAIL_ONLY"
    METADATA_ONLY = "METADATA_ONLY"
    MEDIA_UNAVAILABLE = "MEDIA_UNAVAILABLE"
    MEDIA_ACCESS_DENIED = "MEDIA_ACCESS_DENIED"
    UNSUPPORTED_MEDIA = "UNSUPPORTED_MEDIA"
    ANALYSIS_FAILED = "ANALYSIS_FAILED"


class MediaRole(str, Enum):
    REFERENCE = "REFERENCE"
    CANDIDATE = "CANDIDATE"


class MediaAccessState(str, Enum):
    AUTHORIZED = "AUTHORIZED"
    UNAVAILABLE = "UNAVAILABLE"
    ACCESS_DENIED = "ACCESS_DENIED"


class TimestampSource(str, Enum):
    DECODER_PTS = "DECODER_PTS"
    UNKNOWN = "UNKNOWN"


class ProviderModality(str, Enum):
    METADATA_TEXT = "METADATA_TEXT"
    VIDEO_FRAME_IMAGE = "VIDEO_FRAME_IMAGE"
    THUMBNAIL_IMAGE = "THUMBNAIL_IMAGE"
    AUDIO_SEGMENT = "AUDIO_SEGMENT"


class ClaimModality(str, Enum):
    VIDEO_VISUAL = "VIDEO_VISUAL"
    AUDIO = "AUDIO"
    THUMBNAIL = "THUMBNAIL"
    METADATA = "METADATA"


class AnalysisFailureCode(str, Enum):
    INVALID_REQUEST = "INVALID_REQUEST"
    PROVIDER_NOT_CONFIGURED = "PROVIDER_NOT_CONFIGURED"
    MEDIA_UNAVAILABLE = "MEDIA_UNAVAILABLE"
    MEDIA_ACCESS_DENIED = "MEDIA_ACCESS_DENIED"
    UNSUPPORTED_MEDIA = "UNSUPPORTED_MEDIA"
    PROBE_FAILED = "PROBE_FAILED"
    EXTRACTION_FAILED = "EXTRACTION_FAILED"
    PROVIDER_FAILED = "PROVIDER_FAILED"
    PROVIDER_TIMEOUT = "PROVIDER_TIMEOUT"
    INVALID_PROVIDER_RESPONSE = "INVALID_PROVIDER_RESPONSE"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    EVIDENCE_INVALID = "EVIDENCE_INVALID"
    APPLICATION_FAILED = "APPLICATION_FAILED"


@dataclass(frozen=True, slots=True)
class MediaSource:
    source_id: str
    platform: str
    page_url: str
    role: MediaRole
    resolver: str
    access_state: MediaAccessState
    provenance_id: str


@dataclass(frozen=True, slots=True)
class MediaProbeResult:
    succeeded: bool
    supported: bool | None
    media_sha256: str | None
    byte_size: int | None
    container: str | None
    video_stream_present: bool | None
    video_duration_seconds: float | None
    frame_rate_numerator: int | None = None
    frame_rate_denominator: int | None = None
    audio_stream_present: bool | None = None
    audio_duration_seconds: float | None = None
    failure_reason: str | None = None
    video_codec_name: str | None = None
    video_width: int | None = None
    video_height: int | None = None
    video_time_base_numerator: int | None = None
    video_time_base_denominator: int | None = None
    audio_codec_name: str | None = None
    audio_stream_count: int | None = None


@dataclass(frozen=True, slots=True)
class ExtractionManifest:
    manifest_id: str
    media_sha256: str
    decoder_name: str
    decoder_version: str
    time_base_numerator: int
    time_base_denominator: int
    policy_version: str


@dataclass(frozen=True, slots=True)
class ExtractedFrame:
    frame_id: str
    image_sha256: str
    media_sha256: str
    manifest_id: str
    pts: int
    pts_time_base_numerator: int
    pts_time_base_denominator: int
    timestamp_seconds: float
    manifest_timestamp_seconds: float
    timestamp_source: TimestampSource


@dataclass(frozen=True, slots=True)
class AudioSegment:
    segment_id: str
    audio_sha256: str
    media_sha256: str
    start_seconds: float
    end_seconds: float
    sample_rate_hz: int
    channels: int
    extraction_manifest_id: str


@dataclass(frozen=True, slots=True)
class ThumbnailEvidence:
    thumbnail_id: str
    image_sha256: str
    source_url: str
    provenance_id: str


@dataclass(frozen=True, slots=True)
class SamplingSlot:
    slot_id: str
    target_timestamp_seconds: float
    extracted_frame_id: str | None


@dataclass(frozen=True, slots=True)
class SceneBoundary:
    boundary_id: str
    timestamp_seconds: float
    media_sha256: str
    detector_name: str
    detector_version: str


@dataclass(frozen=True, slots=True)
class SceneDetectionResult:
    succeeded: bool
    detector_name: str
    detector_version: str
    boundaries: tuple[SceneBoundary, ...] = ()
    failure_reason: str | None = None


@dataclass(frozen=True, slots=True)
class MetadataEvidence:
    evidence_id: str
    field_name: str
    value: str
    provenance_id: str


@dataclass(frozen=True, slots=True)
class EvidenceClaim:
    claim_id: str
    text: str
    modality: ClaimModality
    evidence_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ProviderInput:
    """Exact evidence references and modalities submitted by a trusted adapter."""

    provider: str
    model: str
    request_id: str
    request_payload_sha256: str
    modalities: frozenset[ProviderModality]
    media_sha256: str | None
    frame_ids: tuple[str, ...] = ()
    frame_payload_sha256: Mapping[str, str] = field(default_factory=dict)
    audio_segment_ids: tuple[str, ...] = ()
    audio_payload_sha256: Mapping[str, str] = field(default_factory=dict)
    thumbnail_ids: tuple[str, ...] = ()
    thumbnail_payload_sha256: Mapping[str, str] = field(default_factory=dict)
    metadata_evidence_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ProviderResponse:
    """Model claims returned by the adapter; contains no processing acknowledgements."""

    response_id: str
    claims: tuple[EvidenceClaim, ...] = ()


@dataclass(frozen=True, slots=True)
class ProviderExecutionEvidence:
    """Signed, process-local record minted by the trusted provider invocation wrapper."""

    invocation_id: str
    provider: str
    model: str
    request_id: str
    request_payload_sha256: str
    modalities: frozenset[ProviderModality]
    media_sha256: str
    submitted_frame_ids: tuple[str, ...]
    submitted_audio_segment_ids: tuple[str, ...]
    submitted_thumbnail_ids: tuple[str, ...]
    response_id: str
    request_completed: bool
    signature: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class AnalysisFailure:
    code: AnalysisFailureCode
    stage: str
    reason: str


@dataclass(frozen=True, slots=True)
class VideoAnalysisRequest:
    request_id: str
    source: MediaSource
    probe: MediaProbeResult | None = None
    extraction_manifest: ExtractionManifest | None = None
    frames: tuple[ExtractedFrame, ...] = ()
    sampling_slots: tuple[SamplingSlot, ...] = ()
    audio_segments: tuple[AudioSegment, ...] = ()
    thumbnails: tuple[ThumbnailEvidence, ...] = ()
    metadata: tuple[MetadataEvidence, ...] = ()
    scene_detection: SceneDetectionResult | None = None
    provider_input: ProviderInput | None = None
    failure: AnalysisFailure | None = None
    failures: tuple[AnalysisFailure, ...] = ()
    requested_modalities: frozenset[ProviderModality] = field(default_factory=frozenset)


@dataclass(frozen=True, slots=True)
class VideoEvidence:
    source: MediaSource
    media_sha256: str | None
    actual_video_duration_seconds: float | None
    extracted_frame_count: int
    frame_timestamps_seconds: tuple[float, ...]
    verified_frame_ids: tuple[str, ...]
    audio_available: bool | None
    audio_coverage: float | None
    video_sample_slot_coverage: float | None
    maximum_sampling_gap_seconds: float | None
    scene_change_coverage: float | None
    provider: str | None
    model: str | None
    provider_request_id: str | None
    provider_response_id: str | None
    scene_boundaries: tuple[SceneBoundary, ...]
    claims: tuple[EvidenceClaim, ...]
    metadata: tuple[MetadataEvidence, ...]
    uncertainties: tuple[str, ...]
    failures: tuple[AnalysisFailure, ...]
    sampling_is_continuous: bool = False


@dataclass(frozen=True, slots=True)
class VideoAnalysisResult:
    status: VideoAnalysisStatus
    evidence: VideoEvidence
    rejected_claim_ids: tuple[str, ...] = ()
    needs_visual_check: bool = True


class VideoUnderstandingOutcome(str, Enum):
    SUCCEEDED = "SUCCEEDED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    NOT_CONFIGURED = "NOT_CONFIGURED"
    REJECTED = "REJECTED"
    INVALID_MEDIA = "INVALID_MEDIA"
    MEDIA_UNAVAILABLE = "MEDIA_UNAVAILABLE"
    PROVIDER_TIMEOUT = "PROVIDER_TIMEOUT"
    INVALID_RESPONSE = "INVALID_RESPONSE"
    NEEDS_REVIEW = "NEEDS_REVIEW"


@dataclass(frozen=True, slots=True)
class VideoUnderstandingRequest:
    request_id: str
    source: MediaSource
    metadata: tuple[MetadataEvidence, ...] = ()


@dataclass(frozen=True, slots=True)
class VideoUnderstandingResult:
    request_id: str
    source: MediaSource
    outcome: VideoUnderstandingOutcome
    analysis: VideoAnalysisResult | None = None
    failure: AnalysisFailure | None = None
    media_resolution_provenance_id: str | None = None
    media_resolution_hosts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    """Capabilities the adapter actually implements, not model marketing claims."""

    modalities: frozenset[ProviderModality]
    accepted_image_formats: frozenset[str] = frozenset()
    max_images_per_request: int = 0
    accepts_audio_segments: bool = False


@dataclass(frozen=True, slots=True)
class ProviderFramePayload:
    frame: ExtractedFrame
    image_bytes: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class ProviderAudioPayload:
    segment: AudioSegment
    audio_bytes: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class ProviderAnalysisRequest:
    request_id: str
    source_role: MediaRole
    media_sha256: str
    frames: tuple[ProviderFramePayload, ...] = ()
    audio_segments: tuple[ProviderAudioPayload, ...] = ()
    thumbnails: tuple[tuple[ThumbnailEvidence, bytes], ...] = field(
        default=(), repr=False
    )
    metadata: tuple[MetadataEvidence, ...] = ()
