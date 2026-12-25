"""Fail-closed application boundary for shortlisted-candidate enrichment."""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from typing import Mapping, Protocol, Sequence

from .contracts import (
    AnalysisFailure,
    AnalysisFailureCode,
    MediaAccessState,
    MediaRole,
    MediaSource,
    MetadataEvidence,
    ProviderModality,
    VideoAnalysisStatus,
    VideoUnderstandingOutcome,
    VideoUnderstandingRequest,
    VideoUnderstandingResult,
)
from .media_resolver import (
    AuthorizedMediaLocation,
    MediaResolutionError,
    SecureMediaResolver,
)
from .service import (
    ProviderGateway,
    PreprocessingService,
    VideoUnderstandingService,
)

MAX_LOCATOR_TIMEOUT_SECONDS = 30.0


class TrustedAuthorizationContext(Protocol):
    """Opaque principal context supplied by server authentication, never request JSON."""

    @property
    def principal_id(self) -> str: ...


@dataclass(frozen=True, slots=True)
class CandidateMediaReference:
    """Discovered candidate identity; deliberately contains no authorization state."""

    candidate_id: str
    source_id: str
    platform: str
    page_url: str
    metadata: tuple[MetadataEvidence, ...] = ()


class ContextualAuthorizedMediaLocator(Protocol):
    """Server-owned locator that authorizes a candidate for the trusted principal."""

    async def locate(
        self,
        candidate: CandidateMediaReference,
        authorization: TrustedAuthorizationContext,
    ) -> AuthorizedMediaLocation: ...


class VerifiedProviderGateway(ProviderGateway, Protocol):
    """Gateway admitted by trusted deployment wiring after capability verification."""

    @property
    def verification_id(self) -> str: ...

    @property
    def verified_modalities(self) -> frozenset[ProviderModality]: ...


@dataclass(frozen=True, slots=True)
class ReadinessIssue:
    dependency: str
    reason: str


@dataclass(frozen=True, slots=True)
class CandidateEnrichment:
    candidate_id: str
    outcome: VideoUnderstandingOutcome
    result: VideoUnderstandingResult | None = None
    failure: AnalysisFailure | None = None
    readiness_issues: tuple[ReadinessIssue, ...] = ()


class _LocatorIssuedGrant:
    """Bind one locator-issued authorization result to the secure resolver."""

    def __init__(self, location: AuthorizedMediaLocation) -> None:
        self._location = location

    async def locate(self, source: MediaSource) -> AuthorizedMediaLocation:
        if (
            source.source_id != self._location.source_id
            or source.platform.casefold() != self._location.platform.casefold()
            or source.provenance_id != self._location.provenance_id
        ):
            raise MediaResolutionError(
                status=VideoAnalysisStatus.ANALYSIS_FAILED,
                code=AnalysisFailureCode.EVIDENCE_INVALID,
                stage="authorization",
                reason="The locator grant does not match the requested media source",
            )
        return self._location


class VideoUnderstandingApplication:
    """Enrich a fixed shortlist without changing its candidates or ranking inputs."""

    def __init__(
        self,
        *,
        locator: ContextualAuthorizedMediaLocator | None,
        preprocessor: PreprocessingService | None,
        provider_gateway: VerifiedProviderGateway | None,
        allowed_hosts: Mapping[str, Sequence[str]] | None,
        provider_configuration_error: str | None = None,
        locator_timeout_seconds: float = MAX_LOCATOR_TIMEOUT_SECONDS,
    ) -> None:
        if (
            isinstance(locator_timeout_seconds, bool)
            or not isinstance(locator_timeout_seconds, (int, float))
            or not math.isfinite(locator_timeout_seconds)
            or locator_timeout_seconds <= 0
        ):
            raise ValueError("locator_timeout_seconds must be positive")
        self._locator = locator
        self._preprocessor = preprocessor
        self._provider_gateway = provider_gateway
        self._allowed_hosts = allowed_hosts
        self._provider_configuration_error = provider_configuration_error
        self._locator_timeout_seconds = min(
            float(locator_timeout_seconds), MAX_LOCATOR_TIMEOUT_SECONDS
        )

    def readiness_issues(self) -> tuple[ReadinessIssue, ...]:
        issues = []
        if self._locator is None or not callable(getattr(self._locator, "locate", None)):
            issues.append(ReadinessIssue(
                "authorized_media_locator",
                "No server-owned AuthorizedMediaLocator is configured",
            ))
        if self._preprocessor is None or not callable(
            getattr(self._preprocessor, "process", None)
        ):
            issues.append(ReadinessIssue(
                "preprocessor",
                "No VideoPreprocessor is configured",
            ))
        if self._provider_gateway is None or not callable(
            getattr(self._provider_gateway, "invoke", None)
        ):
            issues.append(ReadinessIssue(
                "multimodal_provider",
                self._provider_configuration_error
                or "No verified multimodal provider is configured",
            ))
        else:
            verification_id = self._provider_gateway.verification_id
            modalities = self._provider_gateway.verified_modalities
            if (
                not isinstance(verification_id, str)
                or not verification_id.strip()
                or not isinstance(modalities, frozenset)
                or ProviderModality.VIDEO_FRAME_IMAGE not in modalities
            ):
                issues.append(ReadinessIssue(
                    "multimodal_provider",
                    "Provider verification must identify support for video frames",
                ))
        if not _valid_host_allowlist(self._allowed_hosts):
            issues.append(ReadinessIssue(
                "media_host_allowlist",
                "No trusted media host allowlist is configured",
            ))
        return tuple(issues)

    async def enrich_shortlist(
        self,
        candidates: Sequence[CandidateMediaReference],
        *,
        authorization: TrustedAuthorizationContext | None,
    ) -> Mapping[str, CandidateEnrichment]:
        if isinstance(candidates, (str, bytes)) or not isinstance(candidates, Sequence):
            raise TypeError("candidates must be a sequence of CandidateMediaReference")
        if any(not isinstance(item, CandidateMediaReference) for item in candidates):
            raise TypeError("candidates must contain only CandidateMediaReference values")
        candidate_ids = [item.candidate_id for item in candidates]
        if len(candidate_ids) != len(set(candidate_ids)):
            raise ValueError("candidate IDs must be unique")
        for candidate in candidates:
            _validate_candidate(candidate)

        if not candidates:
            return {}

        readiness_issues = self.readiness_issues()
        if readiness_issues:
            return {
                candidate.candidate_id: CandidateEnrichment(
                    candidate_id=candidate.candidate_id,
                    outcome=VideoUnderstandingOutcome.NOT_CONFIGURED,
                    readiness_issues=readiness_issues,
                )
                for candidate in candidates
            }

        if (
            authorization is None
            or not isinstance(authorization.principal_id, str)
            or not authorization.principal_id.strip()
        ):
            failure = AnalysisFailure(
                AnalysisFailureCode.INVALID_REQUEST,
                "authorization",
                "A server-trusted authorization context is required",
            )
            return {
                candidate.candidate_id: CandidateEnrichment(
                    candidate_id=candidate.candidate_id,
                    outcome=VideoUnderstandingOutcome.REJECTED,
                    failure=failure,
                )
                for candidate in candidates
            }

        results: dict[str, CandidateEnrichment] = {}
        for candidate in candidates:
            results[candidate.candidate_id] = await self._enrich_candidate(
                candidate, authorization
            )
        return results

    async def _enrich_candidate(
        self,
        candidate: CandidateMediaReference,
        authorization: TrustedAuthorizationContext,
    ) -> CandidateEnrichment:
        assert self._locator is not None
        assert self._preprocessor is not None
        assert self._provider_gateway is not None
        assert self._allowed_hosts is not None

        try:
            location = await asyncio.wait_for(
                self._locator.locate(candidate, authorization),
                timeout=self._locator_timeout_seconds,
            )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            failure = AnalysisFailure(
                AnalysisFailureCode.MEDIA_UNAVAILABLE,
                "authorization_timeout",
                "Authorized media lookup exceeded its timeout",
            )
            return CandidateEnrichment(
                candidate.candidate_id,
                VideoUnderstandingOutcome.MEDIA_UNAVAILABLE,
                failure=failure,
            )
        except MediaResolutionError as exc:
            outcome = (
                VideoUnderstandingOutcome.REJECTED
                if exc.failure.code is AnalysisFailureCode.MEDIA_ACCESS_DENIED
                else VideoUnderstandingOutcome.MEDIA_UNAVAILABLE
                if exc.failure.code is AnalysisFailureCode.MEDIA_UNAVAILABLE
                else VideoUnderstandingOutcome.FAILED
            )
            return CandidateEnrichment(
                candidate.candidate_id,
                outcome,
                failure=exc.failure,
            )

        invalid_location = _location_validation_error(candidate, location)
        if invalid_location is not None:
            return CandidateEnrichment(
                candidate_id=candidate.candidate_id,
                outcome=invalid_location[0],
                failure=invalid_location[1],
            )

        assert location.access_state is MediaAccessState.AUTHORIZED
        source = MediaSource(
            source_id=candidate.source_id,
            platform=candidate.platform,
            page_url=candidate.page_url,
            role=MediaRole.CANDIDATE,
            resolver="contextual-authorized-media-locator",
            access_state=location.access_state,
            provenance_id=location.provenance_id,
        )
        try:
            resolver = SecureMediaResolver(
                _LocatorIssuedGrant(location),
                allowed_hosts=self._allowed_hosts,
            )
        except ValueError as exc:
            issue = ReadinessIssue("media_host_allowlist", str(exc))
            return CandidateEnrichment(
                candidate_id=candidate.candidate_id,
                outcome=VideoUnderstandingOutcome.NOT_CONFIGURED,
                readiness_issues=(issue,),
            )

        service = VideoUnderstandingService(
            resolver,
            self._preprocessor,
            self._provider_gateway,
        )
        request = VideoUnderstandingRequest(
            request_id=candidate.candidate_id,
            source=source,
            metadata=candidate.metadata,
        )
        result = await service.analyze(request)
        return CandidateEnrichment(
            candidate_id=candidate.candidate_id,
            outcome=result.outcome,
            result=result,
            failure=result.failure,
        )


def _validate_candidate(candidate: CandidateMediaReference) -> None:
    if not all(
        isinstance(value, str) and value.strip()
        for value in (
            candidate.candidate_id,
            candidate.source_id,
            candidate.platform,
            candidate.page_url,
        )
    ):
        raise ValueError("candidate identity and page URL must be non-empty strings")
    if not isinstance(candidate.metadata, tuple) or any(
        not isinstance(item, MetadataEvidence) for item in candidate.metadata
    ):
        raise TypeError("candidate metadata must be a tuple of MetadataEvidence values")


def _valid_host_allowlist(hosts: Mapping[str, Sequence[str]] | None) -> bool:
    if not isinstance(hosts, Mapping) or not hosts:
        return False
    return all(
        isinstance(platform, str)
        and bool(platform.strip())
        and isinstance(platform_hosts, Sequence)
        and not isinstance(platform_hosts, (str, bytes))
        and bool(platform_hosts)
        and all(isinstance(host, str) and bool(host.strip()) for host in platform_hosts)
        for platform, platform_hosts in hosts.items()
    )


def _location_validation_error(
    candidate: CandidateMediaReference,
    location: AuthorizedMediaLocation,
) -> tuple[VideoUnderstandingOutcome, AnalysisFailure] | None:
    if (
        not isinstance(location, AuthorizedMediaLocation)
        or not isinstance(location.source_id, str)
        or not isinstance(location.platform, str)
        or location.source_id != candidate.source_id
        or location.platform.casefold() != candidate.platform.casefold()
        or not isinstance(location.access_state, MediaAccessState)
    ):
        return (
            VideoUnderstandingOutcome.REJECTED,
            AnalysisFailure(
                AnalysisFailureCode.EVIDENCE_INVALID,
                "authorization",
                "Media locator returned invalid identity or provenance",
            ),
        )
    if location.access_state is MediaAccessState.ACCESS_DENIED:
        return (
            VideoUnderstandingOutcome.REJECTED,
            AnalysisFailure(
                AnalysisFailureCode.MEDIA_ACCESS_DENIED,
                "authorization",
                "Media locator denied access",
            ),
        )
    if location.access_state is not MediaAccessState.AUTHORIZED:
        return (
            VideoUnderstandingOutcome.MEDIA_UNAVAILABLE,
            AnalysisFailure(
                AnalysisFailureCode.MEDIA_UNAVAILABLE,
                "authorization",
                "Media locator did not authorize retrievable media",
            ),
        )
    if (
        not isinstance(location.provenance_id, str)
        or not location.provenance_id.strip()
        or not isinstance(location.media_url, str)
        or not location.media_url.strip()
    ):
        return (
            VideoUnderstandingOutcome.REJECTED,
            AnalysisFailure(
                AnalysisFailureCode.EVIDENCE_INVALID,
                "authorization",
                "Authorized media location omitted its URL or provenance",
            ),
        )
    return None
