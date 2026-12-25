"""Orchestrate authorized video preprocessing, provider invocation, and validation."""

from __future__ import annotations

import asyncio
import hashlib
import math
from dataclasses import replace
from typing import Protocol

from .contracts import (
    AnalysisFailure,
    AnalysisFailureCode,
    MediaAccessState,
    MediaRole,
    MediaSource,
    MetadataEvidence,
    ProviderAnalysisRequest,
    VideoAnalysisRequest,
    VideoAnalysisResult,
    VideoAnalysisStatus,
    VideoUnderstandingOutcome,
    VideoUnderstandingRequest,
    VideoUnderstandingResult,
)
from .media_resolver import MediaResolutionError, ResolvedMedia
from .preprocessing import MediaProcessingError, VideoPreprocessingResult
from .providers.base import (
    InvalidProviderResponse,
    ProviderInvocationResult,
    UnsupportedProviderModality,
    VideoUnderstandingProvider,
    invoke_provider,
)
from .validation import validate_analysis

MAX_PROVIDER_TIMEOUT_SECONDS = 60.0


class PreprocessingService(Protocol):
    """Synchronous adapter boundary for the existing isolated preprocessing worker."""

    def process(self, media: ResolvedMedia) -> VideoPreprocessingResult: ...


class MediaResolver(Protocol):
    """Authorization-aware resolver boundary implemented by SecureMediaResolver."""

    async def resolve(self, source: MediaSource) -> ResolvedMedia: ...


class ProviderGateway(Protocol):
    """Future provider boundary; implementations must return trusted receipts."""

    async def invoke(
        self, request: ProviderAnalysisRequest
    ) -> ProviderInvocationResult: ...


class ProviderGatewayError(RuntimeError):
    """A provider adapter failed before a trusted invocation receipt was available."""


class EvidenceService:
    """Build evidence-bound requests from the existing preprocessing result."""

    @staticmethod
    def prepare(
        request: VideoUnderstandingRequest,
        preprocessed: VideoPreprocessingResult,
    ) -> tuple[VideoAnalysisRequest, ProviderAnalysisRequest]:
        analysis_request = replace(
            preprocessed.to_analysis_request(request.source, request.request_id),
            metadata=request.metadata,
        )
        provider_request = preprocessed.to_provider_request(
            request.source,
            request.request_id,
            metadata=request.metadata,
        )
        return analysis_request, provider_request

    @staticmethod
    def bind_provider_provenance(
        analysis_request: VideoAnalysisRequest,
        invocation: ProviderInvocationResult,
    ) -> VideoAnalysisRequest:
        return replace(
            analysis_request,
            provider_input=invocation.input_provenance,
        )


def _workflow_outcome_for_failure(
    failure: AnalysisFailure,
) -> VideoUnderstandingOutcome:
    if failure.code in (
        AnalysisFailureCode.INVALID_REQUEST,
        AnalysisFailureCode.MEDIA_ACCESS_DENIED,
    ):
        return VideoUnderstandingOutcome.REJECTED
    if failure.code is AnalysisFailureCode.MEDIA_UNAVAILABLE:
        return VideoUnderstandingOutcome.MEDIA_UNAVAILABLE
    if failure.code in (
        AnalysisFailureCode.UNSUPPORTED_MEDIA,
        AnalysisFailureCode.PROBE_FAILED,
    ):
        return VideoUnderstandingOutcome.INVALID_MEDIA
    if failure.code is AnalysisFailureCode.PROVIDER_TIMEOUT:
        return VideoUnderstandingOutcome.PROVIDER_TIMEOUT
    if failure.code is AnalysisFailureCode.INVALID_PROVIDER_RESPONSE:
        return VideoUnderstandingOutcome.INVALID_RESPONSE
    if failure.code is AnalysisFailureCode.NEEDS_REVIEW:
        return VideoUnderstandingOutcome.NEEDS_REVIEW
    if failure.code is AnalysisFailureCode.EVIDENCE_INVALID:
        if failure.stage in ("authorization", "media_resolution"):
            return VideoUnderstandingOutcome.REJECTED
        return VideoUnderstandingOutcome.NEEDS_REVIEW
    return VideoUnderstandingOutcome.FAILED


class ResultAssembler:
    """Delegate evidence validation, then map validated analysis to workflow outcome."""

    @staticmethod
    def validate_and_assemble(
        request: VideoUnderstandingRequest,
        analysis_request: VideoAnalysisRequest,
        provider_request: ProviderAnalysisRequest,
        invocation: ProviderInvocationResult,
        *,
        resolution_provenance_id: str,
        resolution_hosts: tuple[str, ...],
    ) -> VideoUnderstandingResult:
        submitted_request = invocation.submitted_request
        if (
            provider_request.audio_segments
            and not submitted_request.audio_segments
        ):
            audio_omission = AnalysisFailure(
                AnalysisFailureCode.PROVIDER_FAILED,
                "audio_analysis",
                "Configured provider does not accept extracted audio; visual analysis is partial",
            )
            analysis_request = replace(
                analysis_request,
                failures=analysis_request.failures + (audio_omission,),
            )
        validated_request = EvidenceService.bind_provider_provenance(
            analysis_request, invocation
        )
        analysis = validate_analysis(
            validated_request,
            capabilities=invocation.capabilities,
            provider_request=submitted_request,
            provider_response=invocation.response,
            execution_evidence=invocation.execution_evidence,
        )
        return ResultAssembler.assemble(
            request,
            analysis,
            resolution_provenance_id=resolution_provenance_id,
            resolution_hosts=resolution_hosts,
        )

    @staticmethod
    def not_configured(
        request: VideoUnderstandingRequest,
        analysis_request: VideoAnalysisRequest,
        failure: AnalysisFailure,
        *,
        resolution_provenance_id: str,
        resolution_hosts: tuple[str, ...],
    ) -> VideoUnderstandingResult:
        analysis_request = replace(
            analysis_request,
            failure=failure,
            failures=analysis_request.failures + (failure,),
        )
        analysis = validate_analysis(analysis_request)
        return VideoUnderstandingResult(
            request_id=request.request_id,
            source=analysis.evidence.source,
            outcome=VideoUnderstandingOutcome.NOT_CONFIGURED,
            analysis=analysis,
            failure=failure,
            media_resolution_provenance_id=resolution_provenance_id,
            media_resolution_hosts=resolution_hosts,
        )

    @staticmethod
    def assemble(
        request: VideoUnderstandingRequest,
        analysis: VideoAnalysisResult,
        *,
        resolution_provenance_id: str | None,
        resolution_hosts: tuple[str, ...] = (),
    ) -> VideoUnderstandingResult:
        failure = next(iter(analysis.evidence.failures), None)
        if analysis.rejected_claim_ids:
            outcome = VideoUnderstandingOutcome.NEEDS_REVIEW
            failure = next(
                (
                    item
                    for item in analysis.evidence.failures
                    if item.stage == "claim_validation"
                ),
                None,
            ) or AnalysisFailure(
                AnalysisFailureCode.NEEDS_REVIEW,
                "claim_validation",
                "One or more provider claims were rejected by backend validation",
            )
        elif analysis.status is VideoAnalysisStatus.VIDEO_CONTENT_ANALYZED:
            outcome = VideoUnderstandingOutcome.SUCCEEDED
            failure = None
        elif analysis.status is VideoAnalysisStatus.PARTIAL_VIDEO_ANALYSIS:
            failure_outcome = (
                _workflow_outcome_for_failure(failure) if failure else None
            )
            if failure_outcome in (
                VideoUnderstandingOutcome.INVALID_RESPONSE,
                VideoUnderstandingOutcome.NEEDS_REVIEW,
            ):
                outcome = failure_outcome
            else:
                outcome = VideoUnderstandingOutcome.PARTIAL
        else:
            failure = failure or AnalysisFailure(
                AnalysisFailureCode.PROVIDER_FAILED,
                "result_assembly",
                "No validated video-content analysis was produced",
            )
            outcome = _workflow_outcome_for_failure(failure)
        return VideoUnderstandingResult(
            request_id=request.request_id,
            source=analysis.evidence.source,
            outcome=outcome,
            analysis=analysis,
            failure=failure,
            media_resolution_provenance_id=resolution_provenance_id,
            media_resolution_hosts=resolution_hosts,
        )

    @staticmethod
    def unprocessed(
        request: VideoUnderstandingRequest,
        outcome: VideoUnderstandingOutcome,
        failure: AnalysisFailure,
        *,
        resolution_provenance_id: str | None = None,
        resolution_hosts: tuple[str, ...] = (),
    ) -> VideoUnderstandingResult:
        return VideoUnderstandingResult(
            request_id=request.request_id,
            source=request.source,
            outcome=outcome,
            failure=failure,
            media_resolution_provenance_id=resolution_provenance_id,
            media_resolution_hosts=resolution_hosts,
        )


class FailureHandler:
    """Convert typed pipeline failures into validator-owned analysis results."""

    @staticmethod
    def handle(
        request: VideoUnderstandingRequest,
        failure: AnalysisFailure,
        *,
        source: MediaSource | None = None,
        analysis_request: VideoAnalysisRequest | None = None,
        resolution_provenance_id: str | None = None,
        resolution_hosts: tuple[str, ...] = (),
    ) -> VideoUnderstandingResult:
        source = source or request.source
        if analysis_request is None:
            if failure.code not in (
                AnalysisFailureCode.MEDIA_ACCESS_DENIED,
                AnalysisFailureCode.MEDIA_UNAVAILABLE,
            ):
                return ResultAssembler.unprocessed(
                    request,
                    _workflow_outcome_for_failure(failure),
                    failure,
                    resolution_provenance_id=resolution_provenance_id,
                    resolution_hosts=resolution_hosts,
                )
            analysis_request = VideoAnalysisRequest(
                request_id=request.request_id,
                source=source,
                metadata=request.metadata,
                failure=failure,
                failures=(failure,),
            )
        else:
            analysis_request = replace(
                analysis_request,
                source=source,
                failure=failure,
                failures=analysis_request.failures + (failure,),
            )
        analysis = validate_analysis(analysis_request)
        return ResultAssembler.assemble(
            request,
            analysis,
            resolution_provenance_id=resolution_provenance_id,
            resolution_hosts=resolution_hosts,
        )


class TrustedProviderGateway:
    """Adapt the trusted invocation boundary to orchestration."""

    def __init__(
        self,
        provider: VideoUnderstandingProvider,
        *,
        provider_name: str,
        model: str,
    ) -> None:
        if not provider_name.strip() or not model.strip():
            raise ValueError("Provider name and model must be non-empty")
        self._provider = provider
        self._provider_name = provider_name
        self._model = model

    async def invoke(
        self, request: ProviderAnalysisRequest
    ) -> ProviderInvocationResult:
        try:
            return await invoke_provider(
                self._provider,
                request,
                provider_name=self._provider_name,
                model=self._model,
            )
        except (asyncio.CancelledError, TimeoutError):
            raise
        except (
            InvalidProviderResponse,
            UnsupportedProviderModality,
        ):
            raise
        except Exception as exc:
            raise ProviderGatewayError(
                f"Provider invocation failed ({type(exc).__name__})"
            ) from exc


def _provider_input_failure(
    analysis_request: VideoAnalysisRequest,
    provider_request: ProviderAnalysisRequest,
    *,
    resolved_media_sha256: str,
) -> AnalysisFailure | None:
    probe = analysis_request.probe
    expected_frame_ids = tuple(frame.frame_id for frame in analysis_request.frames)
    submitted_frame_ids = tuple(
        payload.frame.frame_id for payload in provider_request.frames
    )
    if (
        probe is None
        or not probe.succeeded
        or probe.supported is not True
        or probe.video_stream_present is not True
        or probe.media_sha256 != resolved_media_sha256
        or provider_request.media_sha256 != resolved_media_sha256
        or not expected_frame_ids
        or submitted_frame_ids != expected_frame_ids
    ):
        return AnalysisFailure(
            AnalysisFailureCode.EVIDENCE_INVALID,
            "provider_input_validation",
            "Verified media probe and extracted frame records are required before provider submission",
        )

    preflight = validate_analysis(analysis_request)
    if preflight.evidence.verified_frame_ids != expected_frame_ids:
        return AnalysisFailure(
            AnalysisFailureCode.EVIDENCE_INVALID,
            "provider_input_validation",
            "One or more extracted frames failed media hash, manifest, timestamp, or ordering validation",
        )

    for payload in provider_request.frames:
        if (
            payload.frame.media_sha256 != resolved_media_sha256
            or hashlib.sha256(payload.image_bytes).hexdigest()
            != payload.frame.image_sha256
        ):
            return AnalysisFailure(
                AnalysisFailureCode.EVIDENCE_INVALID,
                "provider_input_validation",
                "Extracted frame bytes do not match their verified media provenance",
            )
    return None


class VideoUnderstandingService:
    """Entry point coordinating media resolution through backend evidence validation."""

    def __init__(
        self,
        resolver: MediaResolver,
        preprocessor: PreprocessingService,
        provider_gateway: ProviderGateway | None = None,
        *,
        provider_timeout_seconds: float = MAX_PROVIDER_TIMEOUT_SECONDS,
    ) -> None:
        if (
            isinstance(provider_timeout_seconds, bool)
            or not isinstance(provider_timeout_seconds, (int, float))
            or not math.isfinite(provider_timeout_seconds)
            or provider_timeout_seconds <= 0
        ):
            raise ValueError("provider_timeout_seconds must be positive")
        self._resolver = resolver
        self._preprocessor = preprocessor
        self._provider_gateway = provider_gateway
        self._evidence_service = EvidenceService()
        self._result_assembler = ResultAssembler()
        self._failure_handler = FailureHandler()
        self._provider_timeout_seconds = min(
            provider_timeout_seconds, MAX_PROVIDER_TIMEOUT_SECONDS
        )

    async def analyze(
        self, request: VideoUnderstandingRequest
    ) -> VideoUnderstandingResult:
        invalid_reason = _request_validation_error(request)
        if invalid_reason:
            return self._result_assembler.unprocessed(
                request,
                VideoUnderstandingOutcome.REJECTED,
                AnalysisFailure(
                    AnalysisFailureCode.INVALID_REQUEST,
                    "request_validation",
                    invalid_reason,
                ),
            )

        if request.source.access_state is not MediaAccessState.AUTHORIZED:
            code = (
                AnalysisFailureCode.MEDIA_ACCESS_DENIED
                if request.source.access_state is MediaAccessState.ACCESS_DENIED
                else AnalysisFailureCode.MEDIA_UNAVAILABLE
            )
            failure = AnalysisFailure(
                code,
                "authorization",
                "Media source is not authorized for retrieval",
            )
            return self._failure_handler.handle(request, failure)

        try:
            media = await self._resolver.resolve(request.source)
        except MediaResolutionError as exc:
            source = request.source
            if exc.status is VideoAnalysisStatus.MEDIA_ACCESS_DENIED:
                source = replace(source, access_state=MediaAccessState.ACCESS_DENIED)
            elif exc.status is VideoAnalysisStatus.MEDIA_UNAVAILABLE:
                source = replace(source, access_state=MediaAccessState.UNAVAILABLE)
            return self._failure_handler.handle(request, exc.failure, source=source)

        with media:
            if (
                media.source_id != request.source.source_id
                or media.platform.casefold() != request.source.platform.casefold()
                or not media.provenance_id
                or not isinstance(media.media_host_chain, tuple)
                or not media.media_host_chain
                or any(
                    not isinstance(host, str) or not host.strip()
                    for host in media.media_host_chain
                )
            ):
                failure = AnalysisFailure(
                    AnalysisFailureCode.EVIDENCE_INVALID,
                    "media_resolution",
                    "Resolved media identity or provenance does not match the request",
                )
                return self._failure_handler.handle(
                    request,
                    failure,
                    resolution_provenance_id=media.provenance_id or None,
                    resolution_hosts=media.media_host_chain,
                )
            try:
                preprocessed = await self._run_preprocessor(media)
            except MediaProcessingError as exc:
                return self._failure_handler.handle(
                    request,
                    exc.failure,
                    resolution_provenance_id=media.provenance_id,
                    resolution_hosts=media.media_host_chain,
                )
            except OSError as exc:
                failure = AnalysisFailure(
                    AnalysisFailureCode.EXTRACTION_FAILED,
                    "preprocessing",
                    f"Media preprocessing failed ({type(exc).__name__})",
                )
                return self._failure_handler.handle(
                    request,
                    failure,
                    resolution_provenance_id=media.provenance_id,
                    resolution_hosts=media.media_host_chain,
                )

            analysis_request, provider_request = self._evidence_service.prepare(
                request,
                preprocessed,
            )
            if self._provider_gateway is None:
                failure = AnalysisFailure(
                    AnalysisFailureCode.PROVIDER_NOT_CONFIGURED,
                    "provider_configuration",
                    "No multimodal provider is configured",
                )
                return self._result_assembler.not_configured(
                    request,
                    analysis_request,
                    failure,
                    resolution_provenance_id=media.provenance_id,
                    resolution_hosts=media.media_host_chain,
                )
            input_failure = _provider_input_failure(
                analysis_request,
                provider_request,
                resolved_media_sha256=media.media_sha256,
            )
            if input_failure is not None:
                return self._failure_handler.handle(
                    request,
                    input_failure,
                    analysis_request=analysis_request,
                    resolution_provenance_id=media.provenance_id,
                    resolution_hosts=media.media_host_chain,
                )
            try:
                invocation = await asyncio.wait_for(
                    self._provider_gateway.invoke(provider_request),
                    timeout=self._provider_timeout_seconds,
                )
            except TimeoutError:
                failure = AnalysisFailure(
                    AnalysisFailureCode.PROVIDER_TIMEOUT,
                    "provider_timeout",
                    "Multimodal provider exceeded its configured timeout",
                )
                return self._failure_handler.handle(
                    request,
                    failure,
                    analysis_request=analysis_request,
                    resolution_provenance_id=media.provenance_id,
                    resolution_hosts=media.media_host_chain,
                )
            except InvalidProviderResponse as exc:
                failure = AnalysisFailure(
                    AnalysisFailureCode.INVALID_PROVIDER_RESPONSE,
                    "provider_response",
                    f"Multimodal provider returned an invalid response ({type(exc).__name__})",
                )
                return self._failure_handler.handle(
                    request,
                    failure,
                    analysis_request=analysis_request,
                    resolution_provenance_id=media.provenance_id,
                    resolution_hosts=media.media_host_chain,
                )
            except UnsupportedProviderModality as exc:
                failure = AnalysisFailure(
                    AnalysisFailureCode.NEEDS_REVIEW,
                    "provider_capability",
                    f"Configured provider cannot accept the requested evidence ({type(exc).__name__})",
                )
                return self._failure_handler.handle(
                    request,
                    failure,
                    analysis_request=analysis_request,
                    resolution_provenance_id=media.provenance_id,
                    resolution_hosts=media.media_host_chain,
                )
            except ProviderGatewayError as exc:
                failure = AnalysisFailure(
                    AnalysisFailureCode.PROVIDER_FAILED,
                    "provider",
                    f"Multimodal provider failed ({type(exc).__name__})",
                )
                return self._failure_handler.handle(
                    request,
                    failure,
                    analysis_request=analysis_request,
                    resolution_provenance_id=media.provenance_id,
                    resolution_hosts=media.media_host_chain,
                )

            return self._result_assembler.validate_and_assemble(
                request,
                analysis_request,
                provider_request,
                invocation,
                resolution_provenance_id=media.provenance_id,
                resolution_hosts=media.media_host_chain,
            )

    async def _run_preprocessor(
        self, media: ResolvedMedia
    ) -> VideoPreprocessingResult:
        worker = asyncio.create_task(
            asyncio.to_thread(self._preprocessor.process, media)
        )
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError as cancellation:
            try:
                await asyncio.shield(worker)
            except BaseException as worker_error:
                raise cancellation from worker_error
            raise

def _request_validation_error(request: VideoUnderstandingRequest) -> str | None:
    if not isinstance(request, VideoUnderstandingRequest):
        return "request must be a VideoUnderstandingRequest"
    if not isinstance(request.request_id, str) or not request.request_id.strip():
        return "request_id must not be empty"
    source = request.source
    if not isinstance(source, MediaSource):
        return "source must be a MediaSource"
    if not all(
        isinstance(value, str) and value.strip()
        for value in (
            source.source_id,
            source.platform,
            source.page_url,
            source.resolver,
            source.provenance_id,
        )
    ):
        return "source identity and provenance fields must not be empty"
    if not isinstance(source.role, MediaRole):
        return "source role is invalid"
    if not isinstance(source.access_state, MediaAccessState):
        return "source access state is invalid"
    if not isinstance(request.metadata, tuple) or any(
        not isinstance(item, MetadataEvidence) for item in request.metadata
    ):
        return "metadata items must be MetadataEvidence values"
    evidence_ids = [item.evidence_id for item in request.metadata]
    if (
        any(
            not isinstance(item.evidence_id, str)
            or not item.evidence_id.strip()
            or not isinstance(item.field_name, str)
            or not item.field_name.strip()
            or not isinstance(item.provenance_id, str)
            or not item.provenance_id.strip()
            for item in request.metadata
        )
        or len(evidence_ids) != len(set(evidence_ids))
    ):
        return "metadata evidence must have unique IDs and complete provenance"
    return None
