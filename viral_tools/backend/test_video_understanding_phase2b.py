import asyncio
import hashlib
import ipaddress
import os
import ssl
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from video_understanding.contracts import (
    AnalysisFailure,
    AnalysisFailureCode,
    ClaimModality,
    EvidenceClaim,
    MediaAccessState,
    MediaProbeResult,
    MediaRole,
    MediaSource,
    ProviderCapabilities,
    ProviderModality,
    ProviderResponse,
    SceneBoundary,
    SceneDetectionResult,
    VideoAnalysisStatus,
)
from video_understanding.media_resolver import (
    MAX_MEDIA_BYTES,
    AuthorizedMediaLocation,
    MediaResolutionError,
    ResolvedMedia,
    SecureMediaResolver,
    _HttpResponse,
)
from video_understanding.preprocessing import (
    MAX_DECODED_FRAME_PIXELS,
    MediaProcessingError,
    VideoPreprocessor,
    _ProbedFrame,
)
from video_understanding.providers.base import invoke_provider
from video_understanding.validation import validate_analysis


class _Locator:
    def __init__(self, access_state=MediaAccessState.AUTHORIZED):
        self.access_state = access_state
        self.calls = 0

    async def locate(self, source):
        self.calls += 1
        return AuthorizedMediaLocation(
            source_id=source.source_id,
            platform=source.platform,
            access_state=self.access_state,
            provenance_id="locator-record",
            media_url="https://media.example.test/video.mp4",
        )


def _source(access_state=MediaAccessState.AUTHORIZED):
    return MediaSource(
        source_id="fixture-video",
        platform="test",
        page_url="https://example.test/watch/fixture-video",
        role=MediaRole.CANDIDATE,
        resolver="test-locator",
        access_state=access_state,
        provenance_id="source-record",
    )


class MediaResolverSecurityTests(unittest.TestCase):
    def resolver(self, dns_resolver=None):
        return SecureMediaResolver(
            _Locator(),
            allowed_hosts={"test": ("media.example.test", "cdn.example.test")},
            dns_resolver=dns_resolver or self.public_dns,
        )

    @staticmethod
    async def public_dns(hostname, port):
        return (ipaddress.ip_address("93.184.216.34"),)

    def assert_denied_target(self, url, dns_resolver=None):
        resolver = self.resolver(dns_resolver)

        async def check():
            with self.assertRaises(MediaResolutionError) as raised:
                await resolver._validate_target(
                    url,
                    "test",
                    asyncio.get_running_loop().time() + 5,
                )
            self.assertEqual(
                raised.exception.status,
                VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
            )

        asyncio.run(check())

    def test_private_and_reserved_ipv4_and_ipv6_dns_answers_are_rejected(self):
        for address in (
            "127.0.0.1",
            "10.0.0.4",
            "169.254.169.254",
            "::1",
            "fc00::1",
            "fe80::1",
        ):
            async def private_dns(_hostname, _port, resolved=address):
                return (ipaddress.ip_address(resolved),)

            with self.subTest(address=address):
                self.assert_denied_target(
                    "https://media.example.test/video.mp4", private_dns
                )

    def test_invalid_request_target_and_disallowed_host_are_rejected(self):
        self.assert_denied_target("https://media.example.test/bad path")
        self.assert_denied_target("https://untrusted.example/video.mp4")
        self.assert_denied_target("https://media.example.test:8443/video.mp4")

    def test_unlisted_subdomain_is_rejected_before_dns_resolution(self):
        dns_calls = []

        async def recording_dns(hostname, _port):
            dns_calls.append(hostname)
            return (ipaddress.ip_address("93.184.216.34"),)

        self.assert_denied_target(
            "https://cdn.media.example.test/video.mp4",
            recording_dns,
        )
        self.assertEqual(dns_calls, [])

    def test_wildcard_allowlist_entries_are_rejected(self):
        with self.assertRaises(ValueError):
            SecureMediaResolver(
                _Locator(),
                allowed_hosts={"test": ("*.example.test",)},
                dns_resolver=self.public_dns,
            )

    def test_redirect_revalidates_destination_and_rejects_dns_rebinding(self):
        dns_calls = []

        async def rebinding_dns(hostname, _port):
            dns_calls.append(hostname)
            address = "93.184.216.34" if hostname == "media.example.test" else "10.0.0.8"
            return (ipaddress.ip_address(address),)

        class RedirectingResolver(SecureMediaResolver):
            async def _request_once(self, _target, _destination, *, deadline):
                return _HttpResponse(
                    302,
                    {"location": "https://cdn.example.test/video.mp4"},
                    0,
                )

        resolver = RedirectingResolver(
            _Locator(),
            allowed_hosts={"test": ("media.example.test", "cdn.example.test")},
            dns_resolver=rebinding_dns,
        )

        async def resolve():
            with self.assertRaises(MediaResolutionError) as raised:
                await resolver.resolve(_source())
            self.assertEqual(
                raised.exception.status,
                VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
            )

        asyncio.run(resolve())
        self.assertEqual(dns_calls, ["media.example.test", "cdn.example.test"])

    def test_successful_redirect_chain_is_returned_as_provenance(self):
        class RedirectingResolver(SecureMediaResolver):
            async def _request_once(self, target, destination, *, deadline):
                if target.hostname == "media.example.test":
                    return _HttpResponse(
                        302,
                        {"location": "https://cdn.example.test/video.mp4"},
                        0,
                    )
                destination.write_bytes(b"authorized media bytes")
                return _HttpResponse(
                    200,
                    {"content-type": "video/mp4"},
                    len(b"authorized media bytes"),
                )

        resolver = RedirectingResolver(
            _Locator(),
            allowed_hosts={"test": ("media.example.test", "cdn.example.test")},
            dns_resolver=self.public_dns,
        )

        async def resolve():
            media = await resolver.resolve(_source())
            try:
                self.assertEqual(
                    media.media_host_chain,
                    ("media.example.test", "cdn.example.test"),
                )
                self.assertEqual(
                    media.media_sha256,
                    hashlib.sha256(b"authorized media bytes").hexdigest(),
                )
            finally:
                media.close()

        asyncio.run(resolve())

    def test_unauthorized_source_fails_before_locator_or_network(self):
        locator = _Locator()
        resolver = SecureMediaResolver(
            locator,
            allowed_hosts={"test": ("media.example.test",)},
            dns_resolver=self.public_dns,
        )

        async def resolve():
            with self.assertRaises(MediaResolutionError) as raised:
                await resolver.resolve(_source(MediaAccessState.ACCESS_DENIED))
            self.assertEqual(
                raised.exception.status,
                VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
            )

        asyncio.run(resolve())
        self.assertEqual(locator.calls, 0)

    def test_authorized_request_still_requires_locator_authorization(self):
        locator = _Locator(MediaAccessState.ACCESS_DENIED)
        resolver = SecureMediaResolver(
            locator,
            allowed_hosts={"test": ("media.example.test",)},
            dns_resolver=self.public_dns,
        )

        async def resolve():
            with self.assertRaises(MediaResolutionError) as raised:
                await resolver.resolve(_source())
            self.assertEqual(
                raised.exception.status,
                VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
            )

        asyncio.run(resolve())
        self.assertEqual(locator.calls, 1)

    def test_locator_source_mismatch_is_rejected_before_dns(self):
        dns_calls = []

        class MismatchingLocator(_Locator):
            async def locate(self, source):
                location = await super().locate(source)
                return AuthorizedMediaLocation(
                    source_id="different-video",
                    platform=location.platform,
                    access_state=location.access_state,
                    provenance_id=location.provenance_id,
                    media_url=location.media_url,
                )

        async def recording_dns(hostname, _port):
            dns_calls.append(hostname)
            return (ipaddress.ip_address("93.184.216.34"),)

        resolver = SecureMediaResolver(
            MismatchingLocator(),
            allowed_hosts={"test": ("media.example.test",)},
            dns_resolver=recording_dns,
        )

        async def resolve():
            with self.assertRaises(MediaResolutionError) as raised:
                await resolver.resolve(_source())
            self.assertEqual(
                raised.exception.failure.code,
                AnalysisFailureCode.EVIDENCE_INVALID,
            )

        asyncio.run(resolve())
        self.assertEqual(dns_calls, [])

    def test_redirect_to_unallowlisted_destination_is_rejected(self):
        class RedirectingResolver(SecureMediaResolver):
            async def _request_once(self, _target, _destination, *, deadline):
                return _HttpResponse(
                    302,
                    {"location": "https://evil.invalid/video.mp4"},
                    0,
                )

        resolver = RedirectingResolver(
            _Locator(),
            allowed_hosts={"test": ("media.example.test", "cdn.example.test")},
            dns_resolver=self.public_dns,
        )

        async def resolve():
            with self.assertRaises(MediaResolutionError):
                await resolver.resolve(_source())

        asyncio.run(resolve())


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL is required for local TLS tests")
class MediaResolverTransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tls_directory = tempfile.TemporaryDirectory(prefix="phase2b-tls-")
        cls.certificate_path = Path(cls.tls_directory.name) / "certificate.pem"
        cls.private_key_path = Path(cls.tls_directory.name) / "private-key.pem"
        subprocess.run(
            [
                shutil.which("openssl"),
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(cls.private_key_path),
                "-out",
                str(cls.certificate_path),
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
                self.server.test_requests.append(self.path)
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", self.server.redirect_destination)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = b"real local TLS media response"
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format, *_args):
                pass

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.test_requests = []
        cls.server.redirect_destination = ""
        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(
            certfile=cls.certificate_path,
            keyfile=cls.private_key_path,
        )
        cls.server.socket = server_context.wrap_socket(
            cls.server.socket,
            server_side=True,
        )
        cls.server_thread = threading.Thread(
            target=cls.server.serve_forever,
            daemon=True,
        )
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join(timeout=5)
        cls.tls_directory.cleanup()

    def setUp(self):
        self.server.test_requests.clear()
        self.port = self.server.server_address[1]

    def make_resolver(self, media_url, dns_resolver):
        class UrlLocator:
            async def locate(_self, source):
                return AuthorizedMediaLocation(
                    source_id=source.source_id,
                    platform=source.platform,
                    access_state=MediaAccessState.AUTHORIZED,
                    provenance_id="local-tls-test-locator",
                    media_url=media_url,
                )

        class LocalTestResolver(SecureMediaResolver):
            @staticmethod
            def _is_public_address(address):
                return address == ipaddress.ip_address("127.0.0.1")

        resolver = LocalTestResolver(
            UrlLocator(),
            allowed_hosts={
                "test": (
                    "media.example.test",
                    "private.example.test",
                    "cdn.example.test",
                    "wrong.example.test",
                )
            },
            allowed_ports={
                host: (self.port,)
                for host in (
                    "media.example.test",
                    "private.example.test",
                    "cdn.example.test",
                    "wrong.example.test",
                )
            },
            dns_resolver=dns_resolver,
        )
        resolver._ssl_context = ssl.create_default_context(
            cafile=str(self.certificate_path)
        )
        return resolver

    def test_real_https_download_verifies_tls_and_hashes_response_bytes(self):
        async def local_dns(hostname, _port):
            if hostname != "media.example.test":
                raise AssertionError("unexpected TLS test hostname")
            return (ipaddress.ip_address("127.0.0.1"),)

        resolver = self.make_resolver(
            f"https://media.example.test:{self.port}/video.mp4",
            local_dns,
        )

        async def fetch():
            resolved = await resolver.resolve(_source())
            try:
                response_bytes = resolved.path.read_bytes()
                self.assertEqual(response_bytes, b"real local TLS media response")
                self.assertEqual(
                    resolved.media_sha256,
                    hashlib.sha256(response_bytes).hexdigest(),
                )
                self.assertEqual(
                    resolved.media_host_chain,
                    ("media.example.test",),
                )
            finally:
                resolved.close()

        asyncio.run(fetch())
        self.assertEqual(self.server.test_requests, ["/video.mp4"])

    def test_real_tls_rejects_certificate_hostname_mismatch(self):
        async def local_dns(_hostname, _port):
            return (ipaddress.ip_address("127.0.0.1"),)

        resolver = self.make_resolver(
            f"https://wrong.example.test:{self.port}/video.mp4",
            local_dns,
        )

        async def fetch():
            with self.assertRaises(MediaResolutionError) as raised:
                await resolver.resolve(_source())
            self.assertEqual(
                raised.exception.status,
                VideoAnalysisStatus.MEDIA_UNAVAILABLE,
            )

        asyncio.run(fetch())
        self.assertEqual(self.server.test_requests, [])

    def test_real_tls_redirect_rejects_private_ip_resolution(self):
        self.server.redirect_destination = (
            f"https://private.example.test:{self.port}/video.mp4"
        )
        dns_calls = []

        async def local_and_private_dns(hostname, _port):
            dns_calls.append(hostname)
            address = (
                "127.0.0.1"
                if hostname == "media.example.test"
                else "10.0.0.8"
            )
            return (ipaddress.ip_address(address),)

        resolver = self.make_resolver(
            f"https://media.example.test:{self.port}/redirect",
            local_and_private_dns,
        )

        async def fetch():
            with self.assertRaises(MediaResolutionError) as raised:
                await resolver.resolve(_source())
            self.assertEqual(
                raised.exception.status,
                VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
            )

        asyncio.run(fetch())
        self.assertEqual(dns_calls, ["media.example.test", "private.example.test"])
        self.assertEqual(self.server.test_requests, ["/redirect"])

    def test_real_tls_redirect_rejects_dns_rebinding(self):
        self.server.redirect_destination = (
            f"https://cdn.example.test:{self.port}/video.mp4"
        )
        dns_calls = []

        async def rebinding_dns(hostname, _port):
            dns_calls.append(hostname)
            address = (
                "127.0.0.1"
                if len(dns_calls) == 1
                else "10.0.0.9"
            )
            return (ipaddress.ip_address(address),)

        resolver = self.make_resolver(
            f"https://media.example.test:{self.port}/redirect",
            rebinding_dns,
        )

        async def fetch():
            with self.assertRaises(MediaResolutionError) as raised:
                await resolver.resolve(_source())
            self.assertEqual(
                raised.exception.status,
                VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
            )

        asyncio.run(fetch())
        self.assertEqual(dns_calls, ["media.example.test", "cdn.example.test"])
        self.assertEqual(self.server.test_requests, ["/redirect"])


@unittest.skipUnless(
    shutil.which("ffmpeg") and shutil.which("ffprobe") and shutil.which("bwrap"),
    "FFmpeg, ffprobe, and bubblewrap are required for isolated media tests",
)
class MediaPreprocessingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture_directory = tempfile.TemporaryDirectory(prefix="phase2b-test-")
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
        cls.oversized_frame_path = (
            Path(cls.fixture_directory.name) / "oversized-frame.mp4"
        )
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
                "color=c=black:s=2900x2900:r=1:d=1",
                "-frames:v",
                "1",
                "-c:v",
                "mpeg4",
                "-threads",
                "1",
                "-y",
                str(cls.oversized_frame_path),
            ],
            check=True,
            capture_output=True,
        )
        cls.fixture_hash = hashlib.sha256(cls.fixture_path.read_bytes()).hexdigest()

    @classmethod
    def tearDownClass(cls):
        cls.fixture_directory.cleanup()

    def resolved_fixture(self, source_path=None, expected_hash=None, declared_size=None):
        temporary_directory = tempfile.TemporaryDirectory(prefix="phase2b-media-")
        path = Path(temporary_directory.name) / "media.bin"
        actual_source = source_path or self.fixture_path
        shutil.copyfile(actual_source, path)
        digest = expected_hash or hashlib.sha256(path.read_bytes()).hexdigest()
        return ResolvedMedia(
            source_id="fixture-video",
            platform="test",
            provenance_id="trusted-test-locator",
            media_sha256=digest,
            byte_size=declared_size if declared_size is not None else path.stat().st_size,
            path=path,
            _temporary_directory=temporary_directory,
        )

    def test_actual_frame_and_audio_bytes_have_verified_hashes_and_probe_timestamps(self):
        media = self.resolved_fixture()
        try:
            result = VideoPreprocessor().process(media)
            self.assertGreaterEqual(len(result.frame_payloads), 8)
            self.assertEqual(result.probe.media_sha256, self.fixture_hash)
            self.assertEqual(result.probe.audio_stream_present, True)
            self.assertEqual(len(result.audio_payloads), 1)
            for payload in result.frame_payloads:
                self.assertEqual(
                    hashlib.sha256(payload.image_bytes).hexdigest(),
                    payload.frame.image_sha256,
                )
                self.assertEqual(payload.frame.media_sha256, self.fixture_hash)
                frame_duration = (
                    result.probe.frame_rate_denominator
                    / result.probe.frame_rate_numerator
                )
                pts_time = (
                    payload.frame.pts
                    * payload.frame.pts_time_base_numerator
                    / payload.frame.pts_time_base_denominator
                )
                self.assertLessEqual(
                    abs(pts_time - payload.frame.timestamp_seconds),
                    frame_duration,
                )
                self.assertEqual(
                    payload.frame.timestamp_seconds,
                    payload.frame.manifest_timestamp_seconds,
                )
            audio = result.audio_payloads[0]
            self.assertEqual(
                hashlib.sha256(audio.audio_bytes).hexdigest(),
                audio.segment.audio_sha256,
            )
            self.assertEqual(audio.segment.media_sha256, self.fixture_hash)
            self.assertEqual(result.failures, ())
        finally:
            media.close()

    def test_partial_extraction_keeps_frames_and_backend_marks_analysis_partial(self):
        class PartialPreprocessor(VideoPreprocessor):
            def _extract_audio(self, *args, **kwargs):
                return (), AnalysisFailure(
                    AnalysisFailureCode.EXTRACTION_FAILED,
                    "audio_extraction",
                    "test audio extraction failure",
                )

        media = self.resolved_fixture()
        try:
            preprocessed = PartialPreprocessor().process(media)
            self.assertGreaterEqual(len(preprocessed.frames), 8)
            self.assertEqual(len(preprocessed.audio_segments), 0)
            self.assertTrue(preprocessed.failures)
            provider_request = preprocessed.to_provider_request(
                _source(), "partial-request"
            )
            response = ProviderResponse(
                "partial-response",
                claims=(
                    EvidenceClaim(
                        "visual-claim",
                        "A scene is visible.",
                        ClaimModality.VIDEO_VISUAL,
                        (preprocessed.frames[0].frame_id,),
                    ),
                ),
            )

            class TestProvider:
                capabilities = ProviderCapabilities(
                    modalities=frozenset({ProviderModality.VIDEO_FRAME_IMAGE}),
                    accepted_image_formats=frozenset({"image/jpeg"}),
                    max_images_per_request=48,
                )

                async def analyze(self, request):
                    return response

            invocation = asyncio.run(
                invoke_provider(
                    TestProvider(),
                    provider_request,
                    provider_name="isolated-test-provider",
                    model="fixture-model",
                )
            )
            analysis_request = replace(
                preprocessed.to_analysis_request(_source(), "partial-request"),
                provider_input=invocation.input_provenance,
            )
            result = validate_analysis(
                analysis_request,
                capabilities=invocation.capabilities,
                provider_request=provider_request,
                provider_response=invocation.response,
                execution_evidence=invocation.execution_evidence,
            )
            self.assertEqual(
                result.status,
                VideoAnalysisStatus.PARTIAL_VIDEO_ANALYSIS,
            )
            self.assertGreaterEqual(result.evidence.extracted_frame_count, 8)
            self.assertTrue(result.needs_visual_check)
            self.assertFalse(result.evidence.sampling_is_continuous)
        finally:
            media.close()

    def test_scene_sample_planning_never_exceeds_global_48_frame_cap(self):
        preprocessor = VideoPreprocessor()
        probe = MediaProbeResult(
            succeeded=True,
            supported=True,
            media_sha256=self.fixture_hash,
            byte_size=self.fixture_path.stat().st_size,
            container="mp4",
            video_stream_present=True,
            video_duration_seconds=180.0,
            frame_rate_numerator=25,
            frame_rate_denominator=1,
        )
        records = tuple(
            _ProbedFrame(index, index * 2304, index * 1.8)
            for index in range(100)
        )
        scenes = SceneDetectionResult(
            succeeded=True,
            detector_name="test-scenes",
            detector_version="1",
            boundaries=tuple(
                replace(
                    SceneBoundary(
                        f"scene-{index}",
                        index * 3.5,
                        self.fixture_hash,
                        "test-scenes",
                        "1",
                    ),
                    timestamp_seconds=min(index * 3.5, 179.0),
                )
                for index in range(80)
            ),
        )
        plan, selected, _failure = preprocessor._plan_samples(
            records, probe, scenes, "manifest"
        )
        self.assertLessEqual(len(selected), 48)
        self.assertLessEqual(len(plan), 48)
        self.assertEqual(MAX_DECODED_FRAME_PIXELS, 8_000_000)

    def test_worker_uses_distinct_pid_namespace_and_unprivileged_uid_gid(self):
        media = self.resolved_fixture()
        output_directory = tempfile.TemporaryDirectory(prefix="phase2b-ns-output-")
        try:
            preprocessor = VideoPreprocessor()
            host_pid_namespace = os.readlink("/proc/self/ns/pid")
            pid_result = preprocessor._run_sandboxed(
                [shutil.which("readlink"), "/proc/self/ns/pid"],
                media.path,
                Path(output_directory.name),
                deadline=time.monotonic() + 5,
                stdout_limit=1024,
                file_limit=4096,
            )
            self.assertEqual(pid_result.returncode, 0)
            self.assertNotEqual(
                pid_result.stdout.decode().strip(),
                host_pid_namespace,
            )

            identity_result = preprocessor._run_sandboxed(
                [
                    shutil.which("grep"),
                    "-E",
                    "^(Uid|Gid):",
                    "/proc/self/status",
                ],
                media.path,
                Path(output_directory.name),
                deadline=time.monotonic() + 5,
                stdout_limit=1024,
                file_limit=4096,
            )
            self.assertEqual(identity_result.returncode, 0)
            identity = {
                line.split(":", 1)[0]: line.split(":", 1)[1].split()
                for line in identity_result.stdout.decode().splitlines()
            }
            self.assertEqual(identity["Uid"], ["65534"] * 4)
            self.assertEqual(identity["Gid"], ["65534"] * 4)
        finally:
            media.close()
            output_directory.cleanup()

    def test_worker_process_limit_rejects_excess_processes_and_cleans_cgroup(self):
        class RecordingPreprocessor(VideoPreprocessor):
            worker_cgroup = None

            def _create_worker_cgroup(self):
                self.worker_cgroup = super()._create_worker_cgroup()
                return self.worker_cgroup

        media = self.resolved_fixture()
        output_directory = tempfile.TemporaryDirectory(prefix="phase2b-pids-output-")
        preprocessor = RecordingPreprocessor(max_worker_processes=8)
        command = [
            shutil.which("dash"),
            "-c",
            " ".join(["sleep 0.2 &"] * 24) + " wait",
        ]
        try:
            result = preprocessor._run_sandboxed(
                command,
                media.path,
                Path(output_directory.name),
                deadline=time.monotonic() + 5,
                stdout_limit=0,
                file_limit=4096,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"Cannot fork", result.stderr)
            self.assertIsNotNone(preprocessor.worker_cgroup)
            self.assertFalse(preprocessor.worker_cgroup.exists())
        finally:
            media.close()
            output_directory.cleanup()

    def test_malformed_and_oversized_media_fail_before_extraction(self):
        malformed_path = Path(self.fixture_directory.name) / "malformed.bin"
        malformed_path.write_bytes(b"not a media container")
        malformed = self.resolved_fixture(malformed_path)
        try:
            with self.assertRaises(MediaProcessingError) as raised:
                VideoPreprocessor().process(malformed)
            self.assertEqual(
                raised.exception.status,
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
            )
        finally:
            malformed.close()

        oversized_directory = tempfile.TemporaryDirectory(prefix="phase2b-large-")
        oversized_path = Path(oversized_directory.name) / "sparse.bin"
        with oversized_path.open("wb") as sparse_media:
            sparse_media.truncate(MAX_MEDIA_BYTES + 1)
        oversized = ResolvedMedia(
            source_id="oversized",
            platform="test",
            provenance_id="test",
            media_sha256="",
            byte_size=MAX_MEDIA_BYTES + 1,
            path=oversized_path,
            _temporary_directory=oversized_directory,
        )
        try:
            with self.assertRaises(MediaProcessingError) as raised:
                VideoPreprocessor().process(oversized)
            self.assertEqual(
                raised.exception.status,
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
            )
        finally:
            oversized.close()

    def test_media_above_eight_megapixels_is_rejected(self):
        media = self.resolved_fixture(self.oversized_frame_path)
        try:
            with self.assertRaisesRegex(
                MediaProcessingError, "8-megapixel limit"
            ) as raised:
                VideoPreprocessor().process(media)
            self.assertEqual(
                raised.exception.status,
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
            )
        finally:
            media.close()

    def test_sandbox_enforces_wall_timeout_and_kills_worker(self):
        class RecordingPreprocessor(VideoPreprocessor):
            worker_cgroup = None

            def _create_worker_cgroup(self):
                self.worker_cgroup = super()._create_worker_cgroup()
                return self.worker_cgroup

        media = self.resolved_fixture()
        output_directory = tempfile.TemporaryDirectory(prefix="phase2b-output-")
        preprocessor = RecordingPreprocessor()
        finished_path = Path(output_directory.name) / "worker-finished"
        try:
            started = time.monotonic()
            result = preprocessor._run_sandboxed(
                [
                    shutil.which("dash"),
                    "-c",
                    "sleep 1; /usr/bin/touch /output/worker-finished",
                ],
                media.path,
                Path(output_directory.name),
                deadline=time.monotonic() + 0.2,
                timeout_seconds=0.2,
                stdout_limit=0,
                file_limit=4096,
            )
            elapsed = time.monotonic() - started
            self.assertTrue(result.timed_out)
            self.assertLess(elapsed, 2.0)
            time.sleep(1.1)
            self.assertFalse(finished_path.exists())
            self.assertIsNotNone(preprocessor.worker_cgroup)
            self.assertFalse(preprocessor.worker_cgroup.exists())
        finally:
            media.close()
            output_directory.cleanup()

    def test_memory_rlimit_terminates_worker_and_cleans_cgroup(self):
        class RecordingPreprocessor(VideoPreprocessor):
            worker_cgroup = None

            def _create_worker_cgroup(self):
                self.worker_cgroup = super()._create_worker_cgroup()
                return self.worker_cgroup

        media = self.resolved_fixture()
        output_directory = tempfile.TemporaryDirectory(prefix="phase2b-memory-output-")
        started_path = Path(output_directory.name) / "allocation-started"
        memory_limit = 64 * 1024 * 1024
        program = (
            'my $n=shift; '
            'open my $f, ">", "/output/allocation-started" or die $!; close $f; '
            'my $x = "x" x $n; print STDERR "allocation-succeeded\\n";'
        )
        preprocessor = RecordingPreprocessor(
            max_worker_memory_bytes=memory_limit,
        )
        try:
            result = preprocessor._run_sandboxed(
                [shutil.which("perl"), "-e", program, "134217728"],
                media.path,
                Path(output_directory.name),
                deadline=time.monotonic() + 5,
                timeout_seconds=5,
                stdout_limit=0,
                file_limit=4096,
            )
            self.assertTrue(started_path.is_file())
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.timed_out)
            self.assertIn(b"Out of memory", result.stderr)
            self.assertNotIn(b"allocation-succeeded", result.stderr)
            self.assertIsNotNone(preprocessor.worker_cgroup)
            self.assertFalse(preprocessor.worker_cgroup.exists())
        finally:
            media.close()
            output_directory.cleanup()

    def test_cpu_rlimit_terminates_worker_and_cleans_cgroup(self):
        class RecordingPreprocessor(VideoPreprocessor):
            worker_cgroup = None

            def _create_worker_cgroup(self):
                self.worker_cgroup = super()._create_worker_cgroup()
                return self.worker_cgroup

        media = self.resolved_fixture()
        output_directory = tempfile.TemporaryDirectory(prefix="phase2b-cpu-output-")
        started_path = Path(output_directory.name) / "cpu-started"
        program = (
            '$SIG{XCPU} = sub { print STDERR "CPU_LIMIT_REACHED\\n"; exit 42; }; '
            'open my $f, ">", "/output/cpu-started" or die $!; close $f; '
            'while (1) {}'
        )
        preprocessor = RecordingPreprocessor(
            max_worker_cpu_seconds=1,
            max_worker_wall_seconds=5,
        )
        try:
            result = preprocessor._run_sandboxed(
                [shutil.which("perl"), "-e", program],
                media.path,
                Path(output_directory.name),
                deadline=time.monotonic() + 5,
                timeout_seconds=5,
                stdout_limit=0,
                file_limit=4096,
            )
            self.assertTrue(started_path.is_file())
            self.assertEqual(result.returncode, 42)
            self.assertFalse(result.timed_out)
            self.assertIn(b"CPU_LIMIT_REACHED", result.stderr)
            self.assertIsNotNone(preprocessor.worker_cgroup)
            self.assertFalse(preprocessor.worker_cgroup.exists())
        finally:
            media.close()
            output_directory.cleanup()


if __name__ == "__main__":
    unittest.main()
