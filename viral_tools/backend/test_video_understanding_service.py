import asyncio
import hashlib
import ipaddress
import json
import ssl
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))

from video_understanding.contracts import (
    AnalysisFailure,
    AnalysisFailureCode,
    ClaimModality,
    EvidenceClaim,
    MediaAccessState,
    MediaRole,
    MediaSource,
    ProviderCapabilities,
    ProviderModality,
    ProviderResponse,
    VideoAnalysisStatus,
    VideoUnderstandingOutcome,
    VideoUnderstandingRequest,
)
from video_understanding.media_resolver import (
    AuthorizedMediaLocation,
    MediaResolutionError,
    ResolvedMedia,
    SecureMediaResolver,
)
from video_understanding.preprocessing import (
    MediaProcessingError,
    VideoPreprocessor,
)
from video_understanding.providers.base import ProviderInvocationResult
from video_understanding.providers.cloudflare_qwen import (
    CloudflareQwenVisionGateway,
    CloudflareQwenVisionProvider,
    QWEN_MODEL_ID,
)
from video_understanding.service import (
    TrustedProviderGateway,
    VideoUnderstandingService,
)


def _source(access_state=MediaAccessState.AUTHORIZED):
    return MediaSource(
        source_id="fixture-video",
        platform="test",
        page_url="https://example.test/video/fixture-video",
        role=MediaRole.CANDIDATE,
        resolver="fixture-authorized-locator",
        access_state=access_state,
        provenance_id="source-record",
    )


class _FixtureResolver:
    def __init__(self, fixture_path):
        self.fixture_path = Path(fixture_path)
        self.calls = 0
        self.last_media = None

    async def resolve(self, source):
        self.calls += 1
        directory = tempfile.TemporaryDirectory(prefix="phase2c-media-")
        media_path = Path(directory.name) / "fixture.mp4"
        shutil.copyfile(self.fixture_path, media_path)
        media = ResolvedMedia(
            source_id=source.source_id,
            platform=source.platform,
            provenance_id="fixture-resolution-record",
            media_sha256=hashlib.sha256(media_path.read_bytes()).hexdigest(),
            byte_size=media_path.stat().st_size,
            path=media_path,
            _temporary_directory=directory,
            media_host_chain=("media.example.test",),
        )
        self.last_media = media
        return media


class _ClaimingProvider:
    @property
    def capabilities(self):
        return ProviderCapabilities(
            modalities=frozenset({
                ProviderModality.VIDEO_FRAME_IMAGE,
                ProviderModality.AUDIO_SEGMENT,
            }),
            accepted_image_formats=frozenset({"image/jpeg"}),
            max_images_per_request=48,
            accepts_audio_segments=True,
        )

    async def analyze(self, request):
        frame_ids = tuple(payload.frame.frame_id for payload in request.frames)
        return ProviderResponse(
            response_id="fixture-provider-response",
            claims=(
                EvidenceClaim(
                    claim_id="fixture-visual-claim",
                    text="The supplied fixture frames contain visual content.",
                    modality=ClaimModality.VIDEO_VISUAL,
                    evidence_ids=frame_ids,
                ),
            ),
        )


class _FixedPreprocessor:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    def process(self, media):
        self.calls += 1
        if media.media_sha256 != self.result.probe.media_sha256:
            raise AssertionError("fixture media hash changed")
        return self.result


class _PartialPreprocessor(_FixedPreprocessor):
    def process(self, media):
        result = super().process(media)
        return replace(
            result,
            failures=(
                AnalysisFailure(
                    AnalysisFailureCode.EXTRACTION_FAILED,
                    "audio_extraction",
                    "fixture partial-extraction condition",
                ),
            ),
        )


class _WaitingGateway:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.delegate = TrustedProviderGateway(
            _ClaimingProvider(),
            provider_name="isolated-test-provider",
            model="isolated-test-model",
        )

    async def invoke(self, request) -> ProviderInvocationResult:
        self.started.set()
        await self.release.wait()
        return await self.delegate.invoke(request)


class _FailingProvider:
    @property
    def capabilities(self):
        return _ClaimingProvider().capabilities

    async def analyze(self, request):
        raise RuntimeError("simulated provider transport failure")


class _MalformedProvider:
    @property
    def capabilities(self):
        return _ClaimingProvider().capabilities

    async def analyze(self, request):
        return None


@unittest.skipUnless(
    shutil.which("ffmpeg")
    and shutil.which("ffprobe")
    and shutil.which("bwrap"),
    "FFmpeg, ffprobe, and bubblewrap are required for service tests",
)
class VideoUnderstandingServiceTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture_directory = tempfile.TemporaryDirectory(prefix="phase2c-test-")
        cls.fixture_path = Path(cls.fixture_directory.name) / "fixture.mp4"
        subprocess.run(
            [
                shutil.which("ffmpeg"),
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=320x240:rate=25:duration=12",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=48000:duration=12",
                "-c:v",
                "mpeg4",
                "-threads",
                "1",
                "-q:v",
                "5",
                "-c:a",
                "aac",
                "-shortest",
                "-y",
                str(cls.fixture_path),
            ],
            check=True,
            capture_output=True,
        )
        cls.fixture_media_hash = hashlib.sha256(
            cls.fixture_path.read_bytes()
        ).hexdigest()
        directory = tempfile.TemporaryDirectory(prefix="phase2c-preprocess-")
        media_path = Path(directory.name) / "fixture.mp4"
        shutil.copyfile(cls.fixture_path, media_path)
        media = ResolvedMedia(
            source_id="fixture-video",
            platform="test",
            provenance_id="fixture-resolution-record",
            media_sha256=cls.fixture_media_hash,
            byte_size=media_path.stat().st_size,
            path=media_path,
            _temporary_directory=directory,
            media_host_chain=("media.example.test",),
        )
        try:
            cls.preprocessed_fixture = VideoPreprocessor().process(media)
        finally:
            media.close()

    @classmethod
    def tearDownClass(cls):
        cls.fixture_directory.cleanup()

    def make_service(
        self,
        *,
        gateway=None,
        preprocessor=None,
        resolver=None,
        timeout=1.0,
    ):
        self.resolver = resolver or _FixtureResolver(self.fixture_path)
        return VideoUnderstandingService(
            self.resolver,
            preprocessor or _FixedPreprocessor(self.preprocessed_fixture),
            gateway,
            provider_timeout_seconds=timeout,
        )

    async def test_missing_provider_preserves_extraction_without_claiming_analysis(self):
        preprocessor = _FixedPreprocessor(self.preprocessed_fixture)
        service = self.make_service(preprocessor=preprocessor)
        result = await service.analyze(
            VideoUnderstandingRequest("request-no-provider", _source())
        )

        self.assertEqual(result.outcome, VideoUnderstandingOutcome.NOT_CONFIGURED)
        self.assertEqual(
            result.analysis.status,
            VideoAnalysisStatus.ANALYSIS_FAILED,
        )
        self.assertTrue(result.analysis.evidence.verified_frame_ids)
        self.assertEqual(result.analysis.evidence.claims, ())
        self.assertTrue(result.analysis.needs_visual_check)
        self.assertEqual(
            result.failure.code,
            AnalysisFailureCode.PROVIDER_NOT_CONFIGURED,
        )
        self.assertTrue(
            any(
                failure.code is AnalysisFailureCode.PROVIDER_NOT_CONFIGURED
                for failure in result.analysis.evidence.failures
            )
        )
        self.assertEqual(self.resolver.calls, 1)
        self.assertEqual(preprocessor.calls, 1)
        self.assertEqual(
            result.media_resolution_provenance_id,
            "fixture-resolution-record",
        )
        self.assertFalse(self.resolver.last_media.path.exists())

    async def test_qwen_frame_analysis_is_partial_when_extracted_audio_is_omitted(self):
        observed = {}

        def provider_response(request):
            body = json.loads(request.content)
            observed["body"] = body
            return httpx.Response(
                200,
                json={
                    "id": "qwen-fixture-response",
                    "model": QWEN_MODEL_ID,
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "A concise description of the sampled frames.",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                },
            )

        provider = CloudflareQwenVisionProvider(
            base_url=(
                "https://api.cloudflare.com/client/v4/accounts/test-account/ai/v1"
            ),
            api_token="test-token",
            transport=httpx.MockTransport(provider_response),
        )
        service = self.make_service(
            gateway=CloudflareQwenVisionGateway(provider),
        )

        result = await service.analyze(
            VideoUnderstandingRequest("request-qwen-visual", _source())
        )

        self.assertEqual(result.outcome, VideoUnderstandingOutcome.PARTIAL)
        self.assertEqual(
            result.analysis.status,
            VideoAnalysisStatus.PARTIAL_VIDEO_ANALYSIS,
        )
        self.assertEqual(result.analysis.evidence.provider, "cloudflare-workers-ai")
        self.assertEqual(result.analysis.evidence.model, QWEN_MODEL_ID)
        self.assertEqual(
            result.analysis.evidence.provider_response_id,
            "qwen-fixture-response",
        )
        self.assertTrue(result.analysis.evidence.verified_frame_ids)
        self.assertEqual(result.analysis.evidence.audio_available, True)
        self.assertEqual(result.analysis.evidence.audio_coverage, 0)
        self.assertTrue(
            any(
                failure.stage == "audio_analysis"
                for failure in result.analysis.evidence.failures
            )
        )
        content = observed["body"]["messages"][0]["content"]
        self.assertEqual(
            sum(part["type"] == "image_url" for part in content),
            len(self.preprocessed_fixture.frame_payloads),
        )
        self.assertFalse(
            any(
                "data:audio/" in part.get("text", "")
                for part in content
            )
        )
        self.assertFalse(self.resolver.last_media.path.exists())

    async def test_invalid_extracted_frame_bytes_are_rejected_before_provider_call(self):
        first_payload = self.preprocessed_fixture.frame_payloads[0]
        tampered_payload = replace(
            first_payload,
            image_bytes=b"\xff\xd8\xff\xe0tampered-frame-bytes\xff\xd9",
        )
        preprocessed = replace(
            self.preprocessed_fixture,
            frame_payloads=(
                tampered_payload,
                *self.preprocessed_fixture.frame_payloads[1:],
            ),
        )

        class RecordingGateway:
            def __init__(self):
                self.calls = 0

            async def invoke(self, _request):
                self.calls += 1
                raise AssertionError("invalid extracted frame reached provider")

        gateway = RecordingGateway()
        service = self.make_service(
            gateway=gateway,
            preprocessor=_FixedPreprocessor(preprocessed),
        )
        result = await service.analyze(
            VideoUnderstandingRequest("request-tampered-frame", _source())
        )

        self.assertEqual(gateway.calls, 0)
        self.assertEqual(result.outcome, VideoUnderstandingOutcome.NEEDS_REVIEW)
        self.assertEqual(
            result.analysis.status,
            VideoAnalysisStatus.ANALYSIS_FAILED,
        )
        self.assertEqual(result.analysis.evidence.claims, ())
        self.assertEqual(
            result.failure.code,
            AnalysisFailureCode.EVIDENCE_INVALID,
        )
        self.assertFalse(self.resolver.last_media.path.exists())

    async def test_real_https_resolution_preprocessing_and_deferred_result(self):
        if not shutil.which("openssl"):
            self.skipTest("OpenSSL is required for local HTTPS integration")

        with tempfile.TemporaryDirectory(prefix="phase2c-local-tls-") as tls_dir:
            certificate_path = Path(tls_dir) / "certificate.pem"
            key_path = Path(tls_dir) / "private-key.pem"
            subprocess.run(
                [
                    shutil.which("openssl"),
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(key_path),
                    "-out",
                    str(certificate_path),
                    "-days",
                    "1",
                    "-subj",
                    "/CN=media.example.test",
                    "-addext",
                    "subjectAltName=DNS:media.example.test",
                    "-addext",
                    "basicConstraints=critical,CA:TRUE",
                ],
                check=True,
                capture_output=True,
            )

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    self.server.requests.append(self.path)
                    body = self.server.media_bytes
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, _format, *_args):
                    pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server.media_bytes = self.fixture_path.read_bytes()
            server.requests = []
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certificate_path, key_path)
            server.socket = context.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.server_address[1]

                class LocalLocator:
                    async def locate(_self, source):
                        return AuthorizedMediaLocation(
                            source_id=source.source_id,
                            platform=source.platform,
                            access_state=MediaAccessState.AUTHORIZED,
                            provenance_id="real-local-https-locator",
                            media_url=(
                                f"https://media.example.test:{port}/fixture.mp4"
                            ),
                        )

                class LocalSecureResolver(SecureMediaResolver):
                    @staticmethod
                    def _is_public_address(address):
                        return address == ipaddress.ip_address("127.0.0.1")

                async def local_dns(hostname, _port):
                    if hostname != "media.example.test":
                        raise AssertionError(f"unexpected DNS host: {hostname}")
                    return (ipaddress.ip_address("127.0.0.1"),)

                resolver = LocalSecureResolver(
                    LocalLocator(),
                    allowed_hosts={"test": ("media.example.test",)},
                    allowed_ports={"media.example.test": (port,)},
                    dns_resolver=local_dns,
                )
                resolver._ssl_context = ssl.create_default_context(
                    cafile=str(certificate_path)
                )
                class RecordingPreprocessor(VideoPreprocessor):
                    def process(self, media):
                        self.result = super().process(media)
                        return self.result

                preprocessor = RecordingPreprocessor()
                service = VideoUnderstandingService(
                    resolver,
                    preprocessor,
                    provider_gateway=None,
                )

                result = await service.analyze(
                    VideoUnderstandingRequest("request-local-https", _source())
                )

                self.assertEqual(server.requests, ["/fixture.mp4"])
                self.assertEqual(
                    result.outcome,
                    VideoUnderstandingOutcome.NOT_CONFIGURED,
                )
                self.assertEqual(
                    result.failure.code,
                    AnalysisFailureCode.PROVIDER_NOT_CONFIGURED,
                )
                self.assertEqual(
                    result.media_resolution_provenance_id,
                    "real-local-https-locator",
                )
                self.assertEqual(
                    result.media_resolution_hosts,
                    ("media.example.test",),
                )
                self.assertEqual(
                    result.analysis.evidence.media_sha256,
                    self.fixture_media_hash,
                )
                self.assertGreaterEqual(
                    result.analysis.evidence.extracted_frame_count,
                    8,
                )
                self.assertEqual(result.analysis.evidence.audio_available, True)
                self.assertTrue(result.analysis.evidence.verified_frame_ids)
                self.assertEqual(
                    result.analysis.evidence.scene_boundaries,
                    preprocessor.result.scene_detection.boundaries,
                )
                for payload in preprocessor.result.frame_payloads:
                    self.assertEqual(
                        hashlib.sha256(payload.image_bytes).hexdigest(),
                        payload.frame.image_sha256,
                    )
                    self.assertEqual(
                        payload.frame.media_sha256,
                        self.fixture_media_hash,
                    )
                for payload in preprocessor.result.audio_payloads:
                    self.assertEqual(
                        hashlib.sha256(payload.audio_bytes).hexdigest(),
                        payload.segment.audio_sha256,
                    )
                    self.assertEqual(
                        payload.segment.media_sha256,
                        self.fixture_media_hash,
                    )
                self.assertEqual(result.analysis.evidence.claims, ())
                self.assertTrue(result.analysis.needs_visual_check)
                self.assertEqual(
                    result.analysis.status,
                    VideoAnalysisStatus.ANALYSIS_FAILED,
                )
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    async def test_invalid_request_fails_before_resolution(self):
        service = self.make_service(gateway=object())
        result = await service.analyze(VideoUnderstandingRequest("", _source()))

        self.assertEqual(result.outcome, VideoUnderstandingOutcome.REJECTED)
        self.assertEqual(result.failure.code, AnalysisFailureCode.INVALID_REQUEST)
        self.assertEqual(self.resolver.calls, 0)

    async def test_denied_source_fails_before_resolution_even_without_provider(self):
        service = self.make_service()
        result = await service.analyze(
            VideoUnderstandingRequest(
                "request-denied",
                _source(MediaAccessState.ACCESS_DENIED),
            )
        )

        self.assertEqual(result.outcome, VideoUnderstandingOutcome.REJECTED)
        self.assertEqual(
            result.analysis.status,
            VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
        )
        self.assertEqual(self.resolver.calls, 0)

    async def test_locator_access_denial_is_preserved(self):
        class DenyingResolver:
            async def resolve(self, source):
                raise MediaResolutionError(
                    VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
                    AnalysisFailureCode.MEDIA_ACCESS_DENIED,
                    "authorization",
                    "Fixture access denied",
                )

        service = self.make_service(
            gateway=TrustedProviderGateway(
                _ClaimingProvider(),
                provider_name="isolated-test-provider",
                model="isolated-test-model",
            ),
            resolver=DenyingResolver(),
        )
        result = await service.analyze(
            VideoUnderstandingRequest("request-locator-denied", _source())
        )

        self.assertEqual(result.outcome, VideoUnderstandingOutcome.REJECTED)
        self.assertEqual(
            result.analysis.status,
            VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
        )
        self.assertEqual(
            result.analysis.evidence.source.access_state,
            MediaAccessState.ACCESS_DENIED,
        )

    async def test_unavailable_media_has_a_distinct_workflow_outcome(self):
        class UnavailableResolver:
            async def resolve(self, source):
                raise MediaResolutionError(
                    VideoAnalysisStatus.MEDIA_UNAVAILABLE,
                    AnalysisFailureCode.MEDIA_UNAVAILABLE,
                    "media_resolution",
                    "Fixture media is unavailable",
                )

        service = self.make_service(resolver=UnavailableResolver())
        result = await service.analyze(
            VideoUnderstandingRequest("request-unavailable", _source())
        )

        self.assertEqual(result.outcome, VideoUnderstandingOutcome.MEDIA_UNAVAILABLE)
        self.assertEqual(
            result.analysis.status,
            VideoAnalysisStatus.MEDIA_UNAVAILABLE,
        )
        self.assertEqual(
            result.failure.code,
            AnalysisFailureCode.MEDIA_UNAVAILABLE,
        )

    async def test_resolver_source_mismatch_is_rejected_and_media_is_closed(self):
        class MismatchingResolver(_FixtureResolver):
            async def resolve(self, source):
                media = await super().resolve(source)
                media.source_id = "different-video"
                return media

        resolver = MismatchingResolver(self.fixture_path)
        service = self.make_service(
            gateway=TrustedProviderGateway(
                _ClaimingProvider(),
                provider_name="isolated-test-provider",
                model="isolated-test-model",
            ),
            resolver=resolver,
        )
        result = await service.analyze(
            VideoUnderstandingRequest("request-mismatched-source", _source())
        )

        self.assertEqual(result.outcome, VideoUnderstandingOutcome.REJECTED)
        self.assertEqual(
            result.failure.code,
            AnalysisFailureCode.EVIDENCE_INVALID,
        )
        self.assertFalse(resolver.last_media.path.exists())

    async def test_real_preprocessing_and_provider_receipt_validate(self):
        service = self.make_service(
            gateway=TrustedProviderGateway(
                _ClaimingProvider(),
                provider_name="isolated-test-provider",
                model="isolated-test-model",
            ),
            preprocessor=VideoPreprocessor(),
        )
        result = await service.analyze(
            VideoUnderstandingRequest("request-real-fixture", _source())
        )

        self.assertEqual(result.outcome, VideoUnderstandingOutcome.SUCCEEDED)
        self.assertEqual(
            result.analysis.status,
            VideoAnalysisStatus.VIDEO_CONTENT_ANALYZED,
        )
        self.assertEqual(
            result.analysis.evidence.media_sha256,
            self.fixture_media_hash,
        )
        self.assertTrue(result.analysis.evidence.verified_frame_ids)
        self.assertEqual(
            result.media_resolution_provenance_id,
            "fixture-resolution-record",
        )
        self.assertEqual(
            result.media_resolution_hosts,
            ("media.example.test",),
        )
        self.assertEqual(
            result.analysis.evidence.scene_boundaries,
            self.preprocessed_fixture.scene_detection.boundaries,
        )
        self.assertEqual(
            result.analysis.evidence.provider_response_id,
            "fixture-provider-response",
        )
        self.assertFalse(result.analysis.needs_visual_check)
        self.assertFalse(self.resolver.last_media.path.exists())

    async def test_fabricated_claim_reference_is_rejected_and_remains_partial(self):
        class FabricatingProvider(_ClaimingProvider):
            async def analyze(self, request):
                return ProviderResponse(
                    response_id="fabricated-reference-response",
                    claims=(
                        EvidenceClaim(
                            "fabricated-claim",
                            "Unsupported claim.",
                            ClaimModality.VIDEO_VISUAL,
                            ("invented-frame-id",),
                        ),
                    ),
                )

        service = self.make_service(
            gateway=TrustedProviderGateway(
                FabricatingProvider(),
                provider_name="isolated-test-provider",
                model="isolated-test-model",
            )
        )
        result = await service.analyze(
            VideoUnderstandingRequest("request-fabricated-claim", _source())
        )

        self.assertEqual(result.outcome, VideoUnderstandingOutcome.NEEDS_REVIEW)
        self.assertEqual(
            result.analysis.status,
            VideoAnalysisStatus.PARTIAL_VIDEO_ANALYSIS,
        )
        self.assertEqual(
            result.analysis.rejected_claim_ids,
            ("fabricated-claim",),
        )
        self.assertEqual(result.analysis.evidence.claims, ())

    async def test_preprocessing_partial_status_is_preserved(self):
        service = self.make_service(
            gateway=TrustedProviderGateway(
                _ClaimingProvider(),
                provider_name="isolated-test-provider",
                model="isolated-test-model",
            ),
            preprocessor=_PartialPreprocessor(self.preprocessed_fixture),
        )
        result = await service.analyze(
            VideoUnderstandingRequest("request-partial", _source())
        )

        self.assertEqual(result.outcome, VideoUnderstandingOutcome.PARTIAL)
        self.assertEqual(
            result.analysis.status,
            VideoAnalysisStatus.PARTIAL_VIDEO_ANALYSIS,
        )
        self.assertEqual(
            result.analysis.evidence.media_sha256,
            self.fixture_media_hash,
        )
        self.assertTrue(result.analysis.evidence.failures)

    async def test_provider_failure_is_explicit_and_keeps_extraction_provenance(self):
        service = self.make_service(
            gateway=TrustedProviderGateway(
                _FailingProvider(),
                provider_name="isolated-test-provider",
                model="isolated-test-model",
            )
        )
        result = await service.analyze(
            VideoUnderstandingRequest("request-provider-failure", _source())
        )

        self.assertEqual(result.outcome, VideoUnderstandingOutcome.FAILED)
        self.assertEqual(
            result.analysis.status,
            VideoAnalysisStatus.ANALYSIS_FAILED,
        )
        self.assertEqual(
            result.analysis.evidence.media_sha256,
            self.fixture_media_hash,
        )
        self.assertTrue(result.analysis.evidence.verified_frame_ids)
        self.assertEqual(result.analysis.evidence.claims, ())
        self.assertEqual(
            result.failure.code,
            AnalysisFailureCode.PROVIDER_FAILED,
        )
        self.assertFalse(self.resolver.last_media.path.exists())

    async def test_preprocessing_failure_is_explicit_and_closes_resolved_media(self):
        class FailingPreprocessor:
            def process(self, media):
                raise MediaProcessingError(
                    VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                    AnalysisFailureCode.UNSUPPORTED_MEDIA,
                    "probe",
                    "Fixture format unsupported",
                )

        service = self.make_service(
            gateway=TrustedProviderGateway(
                _ClaimingProvider(),
                provider_name="isolated-test-provider",
                model="isolated-test-model",
            ),
            preprocessor=FailingPreprocessor(),
        )
        result = await service.analyze(
            VideoUnderstandingRequest("request-preprocessing-failure", _source())
        )

        self.assertEqual(result.outcome, VideoUnderstandingOutcome.INVALID_MEDIA)
        self.assertIsNone(result.analysis)
        self.assertFalse(self.resolver.last_media.path.exists())

    async def test_provider_timeout_is_explicit_and_closes_resolved_media(self):
        gateway = _WaitingGateway()
        service = self.make_service(gateway=gateway, timeout=0.01)
        result = await service.analyze(
            VideoUnderstandingRequest("request-provider-timeout", _source())
        )

        self.assertEqual(result.outcome, VideoUnderstandingOutcome.PROVIDER_TIMEOUT)
        self.assertEqual(
            result.analysis.status,
            VideoAnalysisStatus.ANALYSIS_FAILED,
        )
        self.assertEqual(
            result.failure.stage,
            "provider_timeout",
        )
        self.assertEqual(
            result.failure.code,
            AnalysisFailureCode.PROVIDER_TIMEOUT,
        )
        self.assertEqual(
            result.analysis.evidence.media_sha256,
            self.fixture_media_hash,
        )
        self.assertTrue(result.analysis.evidence.verified_frame_ids)
        self.assertEqual(
            result.media_resolution_provenance_id,
            "fixture-resolution-record",
        )
        self.assertEqual(
            result.media_resolution_hosts,
            ("media.example.test",),
        )
        self.assertFalse(self.resolver.last_media.path.exists())

    async def test_malformed_provider_response_is_invalid_and_never_successful(self):
        service = self.make_service(
            gateway=TrustedProviderGateway(
                _MalformedProvider(),
                provider_name="isolated-test-provider",
                model="isolated-test-model",
            )
        )
        result = await service.analyze(
            VideoUnderstandingRequest("request-malformed-provider", _source())
        )

        self.assertEqual(result.outcome, VideoUnderstandingOutcome.INVALID_RESPONSE)
        self.assertEqual(
            result.failure.code,
            AnalysisFailureCode.INVALID_PROVIDER_RESPONSE,
        )
        self.assertEqual(
            result.analysis.status,
            VideoAnalysisStatus.ANALYSIS_FAILED,
        )
        self.assertEqual(result.analysis.evidence.claims, ())
        self.assertTrue(result.analysis.evidence.verified_frame_ids)
        self.assertEqual(
            result.media_resolution_hosts,
            ("media.example.test",),
        )
        self.assertEqual(
            result.media_resolution_provenance_id,
            "fixture-resolution-record",
        )
        self.assertFalse(self.resolver.last_media.path.exists())

    async def test_cancellation_during_provider_propagates_and_closes_media(self):
        gateway = _WaitingGateway()
        service = self.make_service(gateway=gateway)
        task = asyncio.create_task(
            service.analyze(VideoUnderstandingRequest("request-cancel", _source()))
        )
        await asyncio.wait_for(gateway.started.wait(), timeout=5)
        media = self.resolver.last_media

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertFalse(media.path.exists())

    async def test_cancellation_waits_for_preprocessing_before_releasing_media(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingPreprocessor:
            def process(self, media):
                entered.set()
                release.wait(timeout=3)
                return self_result

        self_result = self.preprocessed_fixture
        service = self.make_service(
            gateway=TrustedProviderGateway(
                _ClaimingProvider(),
                provider_name="isolated-test-provider",
                model="isolated-test-model",
            ),
            preprocessor=BlockingPreprocessor(),
        )
        task = asyncio.create_task(
            service.analyze(
                VideoUnderstandingRequest("request-cancel-worker", _source())
            )
        )
        self.assertTrue(await asyncio.to_thread(entered.wait, 5))
        media = self.resolver.last_media

        task.cancel()
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())
        self.assertTrue(media.path.exists())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertFalse(media.path.exists())


if __name__ == "__main__":
    unittest.main()
