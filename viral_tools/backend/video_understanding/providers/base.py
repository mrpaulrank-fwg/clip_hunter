"""Provider capability and invocation boundary for video understanding."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass, field
from typing import Protocol
from uuid import uuid4

from ..contracts import (
    ClaimModality,
    EvidenceClaim,
    ProviderExecutionEvidence,
    ProviderAnalysisRequest,
    ProviderCapabilities,
    ProviderInput,
    ProviderModality,
    ProviderResponse,
)
from ..policy import MAX_SUBMITTED_FRAMES


class UnsupportedProviderModality(ValueError):
    """Raised when an adapter is asked to process a modality it does not support."""


class InvalidProviderResponse(ValueError):
    """Raised when a provider call returns no usable response identity."""


class VideoUnderstandingProvider(Protocol):
    """A provider explicitly advertises and accepts its supported input modalities."""

    @property
    def capabilities(self) -> ProviderCapabilities: ...

    async def analyze(
        self, request: ProviderAnalysisRequest
    ) -> ProviderResponse: ...


@dataclass(frozen=True, slots=True)
class ProviderInvocationResult:
    input_provenance: ProviderInput
    execution_evidence: ProviderExecutionEvidence
    response: ProviderResponse
    capabilities: ProviderCapabilities
    submitted_request: ProviderAnalysisRequest = field(repr=False)


_EXECUTION_EVIDENCE_KEY = secrets.token_bytes(32)


def _payload_manifest(
    provider: str,
    model: str,
    request: ProviderAnalysisRequest,
) -> tuple[dict[str, str], dict[str, str], dict[str, str], str]:
    frame_hashes = {
        payload.frame.frame_id: hashlib.sha256(payload.image_bytes).hexdigest()
        for payload in request.frames
    }
    audio_hashes = {
        payload.segment.segment_id: hashlib.sha256(payload.audio_bytes).hexdigest()
        for payload in request.audio_segments
    }
    thumbnail_hashes = {
        thumbnail.thumbnail_id: hashlib.sha256(image_bytes).hexdigest()
        for thumbnail, image_bytes in request.thumbnails
    }
    envelope = {
        "provider": provider,
        "model": model,
        "request_id": request.request_id,
        "source_role": request.source_role.value,
        "media_sha256": request.media_sha256,
        "frames": sorted(frame_hashes.items()),
        "audio_segments": sorted(audio_hashes.items()),
        "thumbnails": sorted(thumbnail_hashes.items()),
        "metadata": sorted(
            (item.evidence_id, item.field_name, item.value, item.provenance_id)
            for item in request.metadata
        ),
    }
    digest = hashlib.sha256(
        json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return frame_hashes, audio_hashes, thumbnail_hashes, digest


def make_provider_input_provenance(
    *,
    provider: str,
    model: str,
    request: ProviderAnalysisRequest,
) -> ProviderInput:
    """Describe the exact in-memory payload presented to the provider adapter."""
    frame_hashes, audio_hashes, thumbnail_hashes, digest = _payload_manifest(
        provider, model, request
    )
    modalities: set[ProviderModality] = set()
    if request.metadata:
        modalities.add(ProviderModality.METADATA_TEXT)
    if request.frames:
        modalities.add(ProviderModality.VIDEO_FRAME_IMAGE)
    if request.audio_segments:
        modalities.add(ProviderModality.AUDIO_SEGMENT)
    if request.thumbnails:
        modalities.add(ProviderModality.THUMBNAIL_IMAGE)
    return ProviderInput(
        provider=provider,
        model=model,
        request_id=request.request_id,
        request_payload_sha256=digest,
        modalities=frozenset(modalities),
        media_sha256=request.media_sha256,
        frame_ids=tuple(payload.frame.frame_id for payload in request.frames),
        frame_payload_sha256=frame_hashes,
        audio_segment_ids=tuple(
            payload.segment.segment_id for payload in request.audio_segments
        ),
        audio_payload_sha256=audio_hashes,
        thumbnail_ids=tuple(
            thumbnail.thumbnail_id for thumbnail, _ in request.thumbnails
        ),
        thumbnail_payload_sha256=thumbnail_hashes,
        metadata_evidence_ids=tuple(item.evidence_id for item in request.metadata),
    )


def _execution_signature(evidence: ProviderExecutionEvidence) -> str:
    payload = {
        "invocation_id": evidence.invocation_id,
        "provider": evidence.provider,
        "model": evidence.model,
        "request_id": evidence.request_id,
        "request_payload_sha256": evidence.request_payload_sha256,
        "modalities": sorted(modality.value for modality in evidence.modalities),
        "media_sha256": evidence.media_sha256,
        "submitted_frame_ids": evidence.submitted_frame_ids,
        "submitted_audio_segment_ids": evidence.submitted_audio_segment_ids,
        "submitted_thumbnail_ids": evidence.submitted_thumbnail_ids,
        "response_id": evidence.response_id,
        "request_completed": evidence.request_completed,
    }
    return hmac.new(
        _EXECUTION_EVIDENCE_KEY,
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def is_trusted_execution_evidence(evidence: ProviderExecutionEvidence) -> bool:
    """Reject caller-created or modified invocation receipts."""
    if (
        not isinstance(evidence, ProviderExecutionEvidence)
        or not isinstance(evidence.signature, str)
    ):
        return False
    return hmac.compare_digest(evidence.signature, _execution_signature(evidence))


def _validate_provider_response(response: ProviderResponse) -> None:
    if (
        not isinstance(response, ProviderResponse)
        or not isinstance(response.response_id, str)
        or not response.response_id.strip()
        or not isinstance(response.claims, tuple)
    ):
        raise InvalidProviderResponse("Provider returned a malformed response")

    claim_ids = []
    for claim in response.claims:
        if (
            not isinstance(claim, EvidenceClaim)
            or not isinstance(claim.claim_id, str)
            or not claim.claim_id.strip()
            or not isinstance(claim.text, str)
            or not claim.text.strip()
            or not isinstance(claim.modality, ClaimModality)
            or not isinstance(claim.evidence_ids, tuple)
            or not claim.evidence_ids
            or any(
                not isinstance(evidence_id, str) or not evidence_id.strip()
                for evidence_id in claim.evidence_ids
            )
        ):
            raise InvalidProviderResponse("Provider returned a malformed claim")
        claim_ids.append(claim.claim_id)

    if len(claim_ids) != len(set(claim_ids)):
        raise InvalidProviderResponse("Provider returned duplicate claim IDs")


async def invoke_provider(
    provider_adapter: VideoUnderstandingProvider,
    request: ProviderAnalysisRequest,
    *,
    provider_name: str,
    model: str,
) -> ProviderInvocationResult:
    """Invoke a trusted adapter and mint evidence only after it returns successfully."""
    if not provider_name.strip() or not model.strip():
        raise ValueError("Provider name and model must be non-empty")
    capabilities = provider_adapter.capabilities
    validate_provider_request(request, capabilities)
    input_provenance = make_provider_input_provenance(
        provider=provider_name,
        model=model,
        request=request,
    )
    response = await provider_adapter.analyze(request)
    _validate_provider_response(response)

    evidence = ProviderExecutionEvidence(
        invocation_id=uuid4().hex,
        provider=provider_name,
        model=model,
        request_id=request.request_id,
        request_payload_sha256=input_provenance.request_payload_sha256,
        modalities=input_provenance.modalities,
        media_sha256=request.media_sha256,
        submitted_frame_ids=input_provenance.frame_ids,
        submitted_audio_segment_ids=input_provenance.audio_segment_ids,
        submitted_thumbnail_ids=input_provenance.thumbnail_ids,
        response_id=response.response_id,
        request_completed=True,
        signature="",
    )
    evidence = ProviderExecutionEvidence(
        invocation_id=evidence.invocation_id,
        provider=evidence.provider,
        model=evidence.model,
        request_id=evidence.request_id,
        request_payload_sha256=evidence.request_payload_sha256,
        modalities=evidence.modalities,
        media_sha256=evidence.media_sha256,
        submitted_frame_ids=evidence.submitted_frame_ids,
        submitted_audio_segment_ids=evidence.submitted_audio_segment_ids,
        submitted_thumbnail_ids=evidence.submitted_thumbnail_ids,
        response_id=evidence.response_id,
        request_completed=evidence.request_completed,
        signature=_execution_signature(evidence),
    )
    return ProviderInvocationResult(
        input_provenance=input_provenance,
        execution_evidence=evidence,
        response=response,
        capabilities=capabilities,
        submitted_request=request,
    )


def validate_provider_request(
    request: ProviderAnalysisRequest,
    capabilities: ProviderCapabilities,
) -> None:
    """Fail closed if payload content exceeds the adapter's declared capabilities."""
    requested: set[ProviderModality] = set()
    if request.frames:
        requested.add(ProviderModality.VIDEO_FRAME_IMAGE)
    if request.audio_segments:
        requested.add(ProviderModality.AUDIO_SEGMENT)
    if request.thumbnails:
        requested.add(ProviderModality.THUMBNAIL_IMAGE)
    if request.metadata:
        requested.add(ProviderModality.METADATA_TEXT)

    missing = requested - capabilities.modalities
    if missing:
        raise UnsupportedProviderModality(
            "Provider does not support requested modality: "
            + ", ".join(sorted(modality.value for modality in missing))
        )
    if len(request.frames) > MAX_SUBMITTED_FRAMES:
        raise UnsupportedProviderModality(
            f"Provider frame count exceeds the global {MAX_SUBMITTED_FRAMES}-frame limit"
        )
    if len(request.frames) + len(request.thumbnails) > capabilities.max_images_per_request:
        raise UnsupportedProviderModality(
            "Provider image count exceeds its declared limit"
        )
    if request.audio_segments and not capabilities.accepts_audio_segments:
        raise UnsupportedProviderModality(
            "Provider does not accept audio segments"
        )
