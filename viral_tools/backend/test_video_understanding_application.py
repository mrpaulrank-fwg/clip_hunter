import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from video_understanding import application
from video_understanding.contracts import (
    AnalysisFailure,
    AnalysisFailureCode,
    MediaAccessState,
    MediaRole,
    MediaSource,
    ProviderModality,
    VideoUnderstandingOutcome,
    VideoUnderstandingResult,
)
from video_understanding.media_resolver import AuthorizedMediaLocation


class _Authorization:
    principal_id = "server-principal"


class _Locator:
    def __init__(self, location=None):
        self.location = location or AuthorizedMediaLocation(
            source_id="123",
            platform="test",
            access_state=MediaAccessState.AUTHORIZED,
            provenance_id="locator-issued-provenance",
            media_url="https://media.example.test/123.mp4",
        )
        self.calls = []

    async def locate(self, candidate, authorization):
        self.calls.append((candidate, authorization))
        return self.location


class _Preprocessor:
    def process(self, media):
        raise AssertionError(
            f"unexpected preprocessing of {media.source_id} in this boundary test"
        )


class _ProviderGateway:
    verification_id = "deployment-verification-record"
    verified_modalities = frozenset({ProviderModality.VIDEO_FRAME_IMAGE})

    async def invoke(self, request):
        raise AssertionError(
            f"unexpected provider invocation for {request.request_id}"
        )


class _ConfiguredService:
    instances = []

    def __init__(self, resolver, preprocessor, provider_gateway):
        self.resolver = resolver
        self.preprocessor = preprocessor
        self.provider_gateway = provider_gateway
        self.requests = []
        type(self).instances.append(self)

    async def analyze(self, request):
        self.requests.append(request)
        failure = AnalysisFailure(
            AnalysisFailureCode.PROVIDER_TIMEOUT,
            "provider_timeout",
            "Fixture timeout",
        )
        return VideoUnderstandingResult(
            request_id=request.request_id,
            source=request.source,
            outcome=VideoUnderstandingOutcome.PROVIDER_TIMEOUT,
            failure=failure,
        )


class _Resolver:
    instances = []

    def __init__(self, locator, *, allowed_hosts):
        self.locator = locator
        self.allowed_hosts = allowed_hosts
        type(self).instances.append(self)


def _candidate():
    return application.CandidateMediaReference(
        candidate_id="tt:123",
        source_id="123",
        platform="test",
        page_url="https://www.example.test/video/123",
    )


def _configured_application(locator):
    return application.VideoUnderstandingApplication(
        locator=locator,
        preprocessor=_Preprocessor(),
        provider_gateway=_ProviderGateway(),
        allowed_hosts={"test": ("media.example.test",)},
    )


class VideoUnderstandingApplicationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _ConfiguredService.instances.clear()
        _Resolver.instances.clear()

    async def test_missing_locator_is_not_configured_without_media_work(self):
        app = application.VideoUnderstandingApplication(
            locator=None,
            preprocessor=_Preprocessor(),
            provider_gateway=_ProviderGateway(),
            allowed_hosts={"test": ("media.example.test",)},
        )
        with (
            patch.object(application, "SecureMediaResolver") as resolver,
            patch.object(application, "VideoUnderstandingService", _ConfiguredService),
        ):
            result = await app.enrich_shortlist(
                (_candidate(),), authorization=_Authorization()
            )

        self.assertEqual(result["tt:123"].outcome, VideoUnderstandingOutcome.NOT_CONFIGURED)
        self.assertEqual(
            result["tt:123"].readiness_issues[0].dependency,
            "authorized_media_locator",
        )
        resolver.assert_not_called()
        self.assertEqual(_ConfiguredService.instances, [])

    async def test_missing_verified_provider_skips_locator_and_media_work(self):
        locator = _Locator()
        app = application.VideoUnderstandingApplication(
            locator=locator,
            preprocessor=_Preprocessor(),
            provider_gateway=None,
            allowed_hosts={"test": ("media.example.test",)},
        )
        with (
            patch.object(application, "SecureMediaResolver") as resolver,
            patch.object(application, "VideoUnderstandingService", _ConfiguredService),
        ):
            result = await app.enrich_shortlist(
                (_candidate(),), authorization=_Authorization()
            )

        self.assertEqual(result["tt:123"].outcome, VideoUnderstandingOutcome.NOT_CONFIGURED)
        self.assertEqual(locator.calls, [])
        resolver.assert_not_called()
        self.assertEqual(_ConfiguredService.instances, [])

    async def test_text_only_provider_is_not_ready(self):
        locator = _Locator()
        provider = _ProviderGateway()
        provider.verified_modalities = frozenset({ProviderModality.METADATA_TEXT})
        app = application.VideoUnderstandingApplication(
            locator=locator,
            preprocessor=_Preprocessor(),
            provider_gateway=provider,
            allowed_hosts={"test": ("media.example.test",)},
        )

        result = await app.enrich_shortlist(
            (_candidate(),), authorization=_Authorization()
        )

        self.assertEqual(result["tt:123"].outcome, VideoUnderstandingOutcome.NOT_CONFIGURED)
        self.assertEqual(locator.calls, [])

    async def test_missing_trusted_context_rejects_before_locator(self):
        locator = _Locator()
        app = _configured_application(locator)

        result = await app.enrich_shortlist((_candidate(),), authorization=None)

        self.assertEqual(result["tt:123"].outcome, VideoUnderstandingOutcome.REJECTED)
        self.assertEqual(
            result["tt:123"].failure.code,
            AnalysisFailureCode.INVALID_REQUEST,
        )
        self.assertEqual(locator.calls, [])

    async def test_caller_media_source_cannot_be_used_as_candidate_authorization(self):
        app = _configured_application(_Locator())
        forged_source = MediaSource(
            source_id="123",
            platform="test",
            page_url="https://www.example.test/video/123",
            role=MediaRole.CANDIDATE,
            resolver="caller",
            access_state=MediaAccessState.AUTHORIZED,
            provenance_id="caller-asserted",
        )

        with self.assertRaisesRegex(TypeError, "CandidateMediaReference"):
            await app.enrich_shortlist(
                (forged_source,), authorization=_Authorization()
            )

    async def test_locator_denial_stops_before_secure_resolution(self):
        locator = _Locator(AuthorizedMediaLocation(
            source_id="123",
            platform="test",
            access_state=MediaAccessState.ACCESS_DENIED,
            provenance_id="denial-record",
            media_url="https://media.example.test/123.mp4",
        ))
        app = _configured_application(locator)
        with (
            patch.object(application, "SecureMediaResolver") as resolver,
            patch.object(application, "VideoUnderstandingService", _ConfiguredService),
        ):
            result = await app.enrich_shortlist(
                (_candidate(),), authorization=_Authorization()
            )

        self.assertEqual(result["tt:123"].outcome, VideoUnderstandingOutcome.REJECTED)
        self.assertEqual(
            result["tt:123"].failure.code,
            AnalysisFailureCode.MEDIA_ACCESS_DENIED,
        )
        resolver.assert_not_called()
        self.assertEqual(_ConfiguredService.instances, [])

    async def test_locator_provenance_is_required_before_secure_resolution(self):
        locator = _Locator(AuthorizedMediaLocation(
            source_id="123",
            platform="test",
            access_state=MediaAccessState.AUTHORIZED,
            provenance_id=" ",
            media_url="https://media.example.test/123.mp4",
        ))
        app = _configured_application(locator)
        with (
            patch.object(application, "SecureMediaResolver") as resolver,
            patch.object(application, "VideoUnderstandingService", _ConfiguredService),
        ):
            result = await app.enrich_shortlist(
                (_candidate(),), authorization=_Authorization()
            )

        self.assertEqual(result["tt:123"].outcome, VideoUnderstandingOutcome.REJECTED)
        self.assertEqual(
            result["tt:123"].failure.code,
            AnalysisFailureCode.EVIDENCE_INVALID,
        )
        resolver.assert_not_called()

    async def test_sidecar_uses_candidate_id_and_locator_provenance(self):
        locator = _Locator()
        app = _configured_application(locator)
        authorization = _Authorization()
        candidates = (_candidate(),)
        original_candidates = tuple(candidates)
        with (
            patch.object(application, "SecureMediaResolver", _Resolver),
            patch.object(application, "VideoUnderstandingService", _ConfiguredService),
        ):
            sidecar = await app.enrich_shortlist(
                candidates, authorization=authorization
            )

        self.assertEqual(tuple(candidates), original_candidates)
        self.assertEqual(set(sidecar), {"tt:123"})
        self.assertEqual(
            sidecar["tt:123"].outcome,
            VideoUnderstandingOutcome.PROVIDER_TIMEOUT,
        )
        self.assertIsNotNone(sidecar["tt:123"].failure)
        request = _ConfiguredService.instances[0].requests[0]
        self.assertEqual(request.request_id, "tt:123")
        self.assertEqual(request.source.provenance_id, "locator-issued-provenance")
        self.assertEqual(locator.calls, [(candidates[0], authorization)])

    async def test_locator_timeout_is_reported_and_cancellation_propagates(self):
        class WaitingLocator:
            def __init__(self):
                self.started = asyncio.Event()

            async def locate(self, candidate, authorization):
                if not candidate.candidate_id or not authorization.principal_id:
                    raise AssertionError("waiting locator received incomplete input")
                self.started.set()
                await asyncio.Event().wait()

        timeout_app = application.VideoUnderstandingApplication(
            locator=WaitingLocator(),
            preprocessor=_Preprocessor(),
            provider_gateway=_ProviderGateway(),
            allowed_hosts={"test": ("media.example.test",)},
            locator_timeout_seconds=0.01,
        )
        result = await timeout_app.enrich_shortlist(
            (_candidate(),), authorization=_Authorization()
        )
        self.assertEqual(
            result["tt:123"].outcome,
            VideoUnderstandingOutcome.MEDIA_UNAVAILABLE,
        )

        cancellation_locator = WaitingLocator()
        cancellation_app = application.VideoUnderstandingApplication(
            locator=cancellation_locator,
            preprocessor=_Preprocessor(),
            provider_gateway=_ProviderGateway(),
            allowed_hosts={"test": ("media.example.test",)},
        )
        task = asyncio.create_task(
            cancellation_app.enrich_shortlist(
                (_candidate(),), authorization=_Authorization()
            )
        )
        await cancellation_locator.started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
