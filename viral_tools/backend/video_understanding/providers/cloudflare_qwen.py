"""Cloudflare Workers AI Qwen vision adapter for extracted video frames."""

from __future__ import annotations

import base64
import hashlib
import math
import re
from dataclasses import replace
from urllib.parse import urlsplit

import httpx

from ..contracts import (
    ClaimModality,
    EvidenceClaim,
    ProviderAnalysisRequest,
    ProviderCapabilities,
    ProviderModality,
    ProviderResponse,
    TimestampSource,
)
from ..policy import MAX_SUBMITTED_FRAMES
from ..preprocessing import MAX_FRAME_IMAGE_BYTES
from .base import (
    InvalidProviderResponse,
    ProviderInvocationResult,
    UnsupportedProviderModality,
    invoke_provider,
)
from ..service import ProviderGateway, TrustedProviderGateway

QWEN_MODEL_ID = "@cf/qwen/qwen3.8-27b"
PROVIDER_NAME = "cloudflare-workers-ai"
MAX_REQUEST_IMAGE_BYTES = 16 * 1024 * 1024
MAX_PROVIDER_TIMEOUT_SECONDS = 60.0
_MEDIA_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ACCOUNT_PATH_RE = re.compile(
    r"^/client/v4/accounts/[A-Za-z0-9-]+/ai/v1$"
)


class CloudflareQwenVisionProvider:
    """Submit verified JPEG frames through Cloudflare's OpenAI-compatible API."""

    def __init__(
        self,
        *,
        base_url: str,
        api_token: str,
        timeout_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not isinstance(api_token, str) or not api_token.strip():
            raise ValueError("A Cloudflare API token is required")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be positive")
        self._base_url = _validate_base_url(base_url)
        self._api_token = api_token.strip()
        self._timeout_seconds = min(
            float(timeout_seconds), MAX_PROVIDER_TIMEOUT_SECONDS
        )
        self._transport = transport

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            modalities=frozenset({ProviderModality.VIDEO_FRAME_IMAGE}),
            accepted_image_formats=frozenset({"image/jpeg"}),
            max_images_per_request=MAX_SUBMITTED_FRAMES,
            accepts_audio_segments=False,
        )

    async def analyze(self, request: ProviderAnalysisRequest) -> ProviderResponse:
        _validate_frame_request(request)
        image_bytes_total = sum(len(payload.image_bytes) for payload in request.frames)
        if image_bytes_total > MAX_REQUEST_IMAGE_BYTES:
            raise UnsupportedProviderModality(
                "Qwen frame payload exceeds the configured request-size limit"
            )

        frame_times = ", ".join(
            f"{payload.frame.timestamp_seconds:.3f}s" for payload in request.frames
        )
        content = [
            {
                "type": "text",
                "text": (
                    "Describe only visible visual evidence in these ordered, "
                    f"sampled video frames (timestamps: {frame_times}). "
                    "Do not infer audio or events between sampled frames."
                ),
            }
        ]
        for payload in request.frames:
            image_data = base64.b64encode(payload.image_bytes).decode("ascii")
            content.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/jpeg;base64,{image_data}",
                    },
                }
            )

        body = {
            "model": QWEN_MODEL_ID,
            "messages": [{"role": "user", "content": content}],
            "reasoning_effort": "low",
            "max_tokens": 1024,
            "stream": False,
        }
        headers = {
            "Authorization": f"Bearer {self._api_token}",
            "Content-Type": "application/json",
        }
        endpoint = f"{self._base_url}/chat/completions"
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                transport=self._transport,
            ) as client:
                response = await client.post(
                    endpoint,
                    headers=headers,
                    json=body,
                )
        except httpx.TimeoutException as exc:
            raise TimeoutError("Cloudflare Workers AI request timed out") from exc
        except httpx.HTTPError as exc:
            raise CloudflareQwenTransportError(
                f"Cloudflare Workers AI transport failed ({type(exc).__name__})"
            ) from exc

        if response.status_code >= 400:
            raise CloudflareQwenTransportError(
                f"Cloudflare Workers AI returned HTTP {response.status_code}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise InvalidProviderResponse(
                "Cloudflare Workers AI returned a non-JSON response"
            ) from exc

        response_id, content_text = _validate_response(payload)
        return ProviderResponse(
            response_id=response_id,
            claims=(
                EvidenceClaim(
                    claim_id=f"{request.request_id}:qwen-visual-summary",
                    text=content_text,
                    modality=ClaimModality.VIDEO_VISUAL,
                    evidence_ids=tuple(
                        item.frame.frame_id for item in request.frames
                    ),
                ),
            ),
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}(model={QWEN_MODEL_ID!r})"


class CloudflareQwenTransportError(RuntimeError):
    """A redacted transport or HTTP failure from Cloudflare Workers AI."""


class CloudflareQwenVisionGateway(ProviderGateway):
    """Trusted gateway that submits frames only and records omitted audio as partial."""

    verification_id = (
        "cloudflare-workers-ai-qwen3.8-27b-chat-completions-vision-verified"
    )
    verified_modalities = frozenset({ProviderModality.VIDEO_FRAME_IMAGE})

    def __init__(self, provider: CloudflareQwenVisionProvider) -> None:
        self._delegate = TrustedProviderGateway(
            provider,
            provider_name=PROVIDER_NAME,
            model=QWEN_MODEL_ID,
        )

    async def invoke(
        self, request: ProviderAnalysisRequest
    ) -> ProviderInvocationResult:
        if not request.frames:
            raise UnsupportedProviderModality(
                "Qwen video analysis requires extracted video frames"
            )
        submitted_request = replace(
            request,
            audio_segments=(),
            metadata=(),
        )
        return await self._delegate.invoke(submitted_request)


def _validate_base_url(base_url: str) -> str:
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("Cloudflare Workers AI base URL is required")
    normalized = base_url.strip().rstrip("/")
    parsed = urlsplit(normalized)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "api.cloudflare.com"
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not _ACCOUNT_PATH_RE.fullmatch(parsed.path)
    ):
        raise ValueError("Cloudflare Workers AI base URL is not an allowed endpoint")
    return normalized


def _validate_frame_request(request: ProviderAnalysisRequest) -> None:
    if not isinstance(request, ProviderAnalysisRequest):
        raise TypeError("request must be a ProviderAnalysisRequest")
    if request.audio_segments or request.thumbnails or request.metadata:
        raise UnsupportedProviderModality(
            "Qwen adapter accepts extracted video frames only"
        )
    if not request.frames or len(request.frames) > MAX_SUBMITTED_FRAMES:
        raise UnsupportedProviderModality(
            "Qwen adapter requires 1 to 48 extracted video frames"
        )
    if not _MEDIA_SHA256_RE.fullmatch(request.media_sha256):
        raise ValueError("Provider request has an invalid source-media hash")

    frame_ids: set[str] = set()
    previous_timestamp = -1.0
    for payload in request.frames:
        frame = payload.frame
        image = payload.image_bytes
        if (
            not isinstance(frame.frame_id, str)
            or not frame.frame_id
            or frame.frame_id in frame_ids
            or frame.media_sha256 != request.media_sha256
            or frame.timestamp_source is not TimestampSource.DECODER_PTS
            or not math.isfinite(frame.timestamp_seconds)
            or frame.timestamp_seconds < 0
            or frame.timestamp_seconds <= previous_timestamp
            or not math.isfinite(frame.manifest_timestamp_seconds)
            or abs(frame.timestamp_seconds - frame.manifest_timestamp_seconds) > 0.1
            or not isinstance(image, bytes)
            or len(image) < 4
            or len(image) > MAX_FRAME_IMAGE_BYTES
            or not image.startswith(b"\xff\xd8")
            or not image.endswith(b"\xff\xd9")
            or hashlib.sha256(image).hexdigest() != frame.image_sha256
        ):
            raise ValueError("Provider request contains invalid extracted-frame evidence")
        frame_ids.add(frame.frame_id)
        previous_timestamp = frame.timestamp_seconds


def _validate_response(payload: object) -> tuple[str, str]:
    if not isinstance(payload, dict):
        raise InvalidProviderResponse("Cloudflare Workers AI response is malformed")
    response_id = payload.get("id")
    model = payload.get("model")
    choices = payload.get("choices")
    if (
        not isinstance(response_id, str)
        or not response_id.strip()
        or model != QWEN_MODEL_ID
        or not isinstance(choices, list)
        or len(choices) != 1
        or not isinstance(choices[0], dict)
        or choices[0].get("finish_reason") != "stop"
    ):
        raise InvalidProviderResponse("Cloudflare Workers AI response is incomplete")
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise InvalidProviderResponse("Cloudflare Workers AI returned no text content")
    return response_id, content.strip()
