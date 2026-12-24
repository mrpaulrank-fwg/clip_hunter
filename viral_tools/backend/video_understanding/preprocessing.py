"""Sandboxed FFmpeg probing and extraction of frame/audio evidence."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import resource
import shutil
import subprocess
import tempfile
import time
import wave
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Sequence
from uuid import uuid4

from .contracts import (
    AnalysisFailure,
    AnalysisFailureCode,
    AudioSegment,
    ExtractedFrame,
    ExtractionManifest,
    MediaProbeResult,
    MediaSource,
    ProviderAnalysisRequest,
    ProviderAudioPayload,
    ProviderFramePayload,
    SamplingSlot,
    SceneBoundary,
    SceneDetectionResult,
    TimestampSource,
    VideoAnalysisRequest,
    VideoAnalysisStatus,
)
from .media_resolver import MAX_MEDIA_BYTES, ResolvedMedia
from .policy import (
    MAX_SUBMITTED_FRAMES,
    MAX_SUPPORTED_DURATION_SECONDS,
    maximum_sampling_gap,
)

MAX_WORKER_MEMORY_BYTES = 512 * 1024 * 1024
MAX_WORKER_CPU_SECONDS = 60
MAX_WORKER_WALL_SECONDS = 60.0
MAX_WORKER_PROCESSES = 128
_WORKER_CGROUP_ROOT = Path("/sys/fs/cgroup")
_WORKER_CGROUP_CLEANUP_SECONDS = 5.0
MAX_PROBE_OUTPUT_BYTES = 8 * 1024 * 1024
MAX_FFMPEG_DIAGNOSTICS_BYTES = 2 * 1024 * 1024
MAX_FRAME_IMAGE_BYTES = 8 * 1024 * 1024
MAX_AUDIO_OUTPUT_BYTES = 16 * 1024 * 1024
MAX_DETECTED_SCENES = 256
MAX_DECODED_FRAME_PIXELS = 8_000_000
SCENE_DETECTION_TIMEOUT_SECONDS = 20.0
_SUPPORTED_FORMATS = frozenset(
    {"avi", "matroska", "webm", "mov", "mp4", "mpegts", "m4v"}
)
_PTS_TIME_RE = re.compile(r"pts_time:([-+0-9.eE]+)")
_PTS_RE = re.compile(r"\bpts:\s*(-?\d+)")


class MediaProcessingError(RuntimeError):
    def __init__(
        self,
        status: VideoAnalysisStatus,
        code: AnalysisFailureCode,
        stage: str,
        reason: str,
    ) -> None:
        super().__init__(reason)
        self.status = status
        self.failure = AnalysisFailure(code=code, stage=stage, reason=reason)


@dataclass(frozen=True, slots=True)
class _ProcessResult:
    returncode: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool


@dataclass(frozen=True, slots=True)
class _ProbedFrame:
    ordinal: int
    pts: int
    timestamp_seconds: float


@dataclass(frozen=True, slots=True)
class VideoPreprocessingResult:
    probe: MediaProbeResult
    manifest: ExtractionManifest
    frame_payloads: tuple[ProviderFramePayload, ...]
    sampling_slots: tuple[SamplingSlot, ...]
    audio_payloads: tuple[ProviderAudioPayload, ...]
    scene_detection: SceneDetectionResult
    failures: tuple[AnalysisFailure, ...]

    @property
    def frames(self) -> tuple[ExtractedFrame, ...]:
        return tuple(payload.frame for payload in self.frame_payloads)

    @property
    def audio_segments(self) -> tuple[AudioSegment, ...]:
        return tuple(payload.segment for payload in self.audio_payloads)

    def to_analysis_request(
        self,
        source: MediaSource,
        request_id: str,
    ) -> VideoAnalysisRequest:
        return VideoAnalysisRequest(
            request_id=request_id,
            source=source,
            probe=self.probe,
            extraction_manifest=self.manifest,
            frames=self.frames,
            sampling_slots=self.sampling_slots,
            audio_segments=self.audio_segments,
            scene_detection=self.scene_detection,
            failures=self.failures,
        )

    def to_provider_request(
        self,
        source: MediaSource,
        request_id: str,
        *,
        metadata=(),
    ) -> ProviderAnalysisRequest:
        return ProviderAnalysisRequest(
            request_id=request_id,
            source_role=source.role,
            media_sha256=self.probe.media_sha256 or "",
            frames=self.frame_payloads,
            audio_segments=self.audio_payloads,
            metadata=tuple(metadata),
        )


class VideoPreprocessor:
    """Decode only local files inside a no-network bubblewrap worker."""

    def __init__(
        self,
        *,
        ffmpeg_bin: str | None = None,
        ffprobe_bin: str | None = None,
        sandbox_bin: str | None = None,
        max_worker_memory_bytes: int = MAX_WORKER_MEMORY_BYTES,
        max_worker_cpu_seconds: int = MAX_WORKER_CPU_SECONDS,
        max_worker_wall_seconds: float = MAX_WORKER_WALL_SECONDS,
        max_worker_processes: int = MAX_WORKER_PROCESSES,
    ) -> None:
        self.ffmpeg_bin = ffmpeg_bin or shutil.which("ffmpeg")
        self.ffprobe_bin = ffprobe_bin or shutil.which("ffprobe")
        self.sandbox_bin = sandbox_bin or shutil.which("bwrap")
        if not self.ffmpeg_bin or not self.ffprobe_bin or not self.sandbox_bin:
            raise MediaProcessingError(
                VideoAnalysisStatus.ANALYSIS_FAILED,
                AnalysisFailureCode.PROBE_FAILED,
                "worker_setup",
                "FFmpeg, ffprobe, and bubblewrap are required",
            )
        self.max_worker_memory_bytes = min(
            max_worker_memory_bytes, MAX_WORKER_MEMORY_BYTES
        )
        self.max_worker_cpu_seconds = min(
            max_worker_cpu_seconds, MAX_WORKER_CPU_SECONDS
        )
        self.max_worker_wall_seconds = min(
            max_worker_wall_seconds, MAX_WORKER_WALL_SECONDS
        )
        self.max_worker_processes = min(
            max_worker_processes, MAX_WORKER_PROCESSES
        )
        if (
            self.max_worker_memory_bytes <= 0
            or self.max_worker_cpu_seconds <= 0
            or self.max_worker_wall_seconds <= 0
            or self.max_worker_processes <= 0
        ):
            raise ValueError("Worker limits must be positive")

    def process(self, media: ResolvedMedia) -> VideoPreprocessingResult:
        media_path = media.path
        try:
            file_stat = media_path.lstat()
        except OSError as exc:
            raise MediaProcessingError(
                VideoAnalysisStatus.MEDIA_UNAVAILABLE,
                AnalysisFailureCode.MEDIA_UNAVAILABLE,
                "media_validation",
                "Resolved media file is unavailable",
            ) from exc
        if not media_path.is_file() or media_path.is_symlink():
            raise MediaProcessingError(
                VideoAnalysisStatus.ANALYSIS_FAILED,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "media_validation",
                "Resolved media must be a regular non-symlink file",
            )
        if file_stat.st_size <= 0 or file_stat.st_size > MAX_MEDIA_BYTES:
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "media_validation",
                "Resolved media is empty or exceeds the 100 MiB limit",
            )
        actual_hash = self._sha256_file(media_path)
        if actual_hash != media.media_sha256 or file_stat.st_size != media.byte_size:
            raise MediaProcessingError(
                VideoAnalysisStatus.ANALYSIS_FAILED,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "media_validation",
                "Resolved media bytes do not match their recorded hash or size",
            )

        with tempfile.TemporaryDirectory(prefix="clip-ffmpeg-") as worker_directory:
            worker_path = Path(worker_directory)
            os.chmod(worker_path, 0o700)
            deadline = time.monotonic() + self.max_worker_wall_seconds
            decoder_version = self._decoder_version(media_path, worker_path, deadline)
            probe, video_stream, audio_stream = self._probe(
                media_path,
                worker_path,
                deadline,
            )
            records = self._probe_frames(
                media_path,
                worker_path,
                deadline,
                probe,
            )
            scene_detection, scene_failure = self._detect_scenes(
                media_path,
                worker_path,
                deadline,
                probe,
            )
            manifest = ExtractionManifest(
                manifest_id=uuid4().hex,
                media_sha256=actual_hash,
                decoder_name="ffmpeg",
                decoder_version=decoder_version,
                time_base_numerator=probe.video_time_base_numerator or 0,
                time_base_denominator=probe.video_time_base_denominator or 0,
                policy_version="v1",
            )
            slot_plan, selected_indices, budget_failure = self._plan_samples(
                records,
                probe,
                scene_detection,
                manifest.manifest_id,
            )
            frame_payloads, extracted_indices, frame_failure = self._extract_frames(
                media_path,
                worker_path,
                deadline,
                probe,
                manifest,
                records,
                selected_indices,
            )
            slots = tuple(
                SamplingSlot(
                    slot_id=slot_id,
                    target_timestamp_seconds=target,
                    extracted_frame_id=(
                        f"{manifest.manifest_id}:frame:{frame_index}"
                        if frame_index in extracted_indices
                        else None
                    ),
                )
                for slot_id, target, frame_index in slot_plan
            )
            audio_payloads, audio_failure = self._extract_audio(
                media_path,
                worker_path,
                deadline,
                probe,
                audio_stream,
                manifest,
            )
            failures = tuple(
                failure
                for failure in (scene_failure, budget_failure, frame_failure, audio_failure)
                if failure is not None
            )
            return VideoPreprocessingResult(
                probe=probe,
                manifest=manifest,
                frame_payloads=frame_payloads,
                sampling_slots=slots,
                audio_payloads=audio_payloads,
                scene_detection=scene_detection,
                failures=failures,
            )

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as media_file:
            for chunk in iter(lambda: media_file.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _decoder_version(
        self,
        media_path: Path,
        output_directory: Path,
        deadline: float,
    ) -> str:
        result = self._run_sandboxed(
            [self.ffmpeg_bin, "-version"],
            media_path,
            output_directory,
            deadline=deadline,
            stdout_limit=64 * 1024,
            file_limit=64 * 1024,
        )
        if result.timed_out or result.returncode != 0:
            raise self._processing_error(
                AnalysisFailureCode.PROBE_FAILED,
                "decoder_version",
                "Could not verify the FFmpeg decoder version",
            )
        first_line = result.stdout.decode("utf-8", errors="replace").splitlines()
        if not first_line or not first_line[0].startswith("ffmpeg version "):
            raise self._processing_error(
                AnalysisFailureCode.PROBE_FAILED,
                "decoder_version",
                "FFmpeg returned an invalid version record",
            )
        return first_line[0].removeprefix("ffmpeg version ").split(" ", 1)[0]

    def _probe(
        self,
        media_path: Path,
        output_directory: Path,
        deadline: float,
    ) -> tuple[MediaProbeResult, dict, dict | None]:
        result = self._run_sandboxed(
            [
                self.ffprobe_bin,
                "-v",
                "error",
                "-protocol_whitelist",
                "file,pipe",
                "-show_format",
                "-show_streams",
                "-of",
                "json",
                "/input/media",
            ],
            media_path,
            output_directory,
            deadline=deadline,
            stdout_limit=MAX_PROBE_OUTPUT_BYTES,
            file_limit=MAX_PROBE_OUTPUT_BYTES,
        )
        if result.timed_out:
            raise self._processing_error(
                AnalysisFailureCode.PROBE_FAILED,
                "probe",
                "Media probe exceeded the worker timeout",
            )
        if result.returncode != 0:
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "probe",
                "FFprobe rejected malformed or unsupported media",
            )
        try:
            document = json.loads(result.stdout)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "probe",
                "FFprobe returned malformed media metadata",
            ) from exc
        streams = document.get("streams")
        media_format = document.get("format")
        if not isinstance(streams, list) or not isinstance(media_format, dict):
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "probe",
                "Media probe omitted stream or container metadata",
            )
        video_streams = [
            stream
            for stream in streams
            if isinstance(stream, dict) and stream.get("codec_type") == "video"
        ]
        audio_streams = [
            stream
            for stream in streams
            if isinstance(stream, dict) and stream.get("codec_type") == "audio"
        ]
        if not video_streams:
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "probe",
                "Media has no video stream",
            )
        video_stream = video_streams[0]
        audio_stream = audio_streams[0] if audio_streams else None
        format_names = {
            name.strip().casefold()
            for name in str(media_format.get("format_name", "")).split(",")
        }
        if not format_names.intersection(_SUPPORTED_FORMATS):
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "probe",
                "Media container is not allowlisted",
            )

        duration = self._stream_duration(video_stream, media_format)
        if duration is None or duration <= 0:
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "probe",
                "Video duration is missing or invalid",
            )
        if duration > MAX_SUPPORTED_DURATION_SECONDS:
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "probe",
                "Video exceeds the 180-second duration limit",
            )
        frame_rate = self._parse_fraction(
            video_stream.get("avg_frame_rate")
        ) or self._parse_fraction(video_stream.get("r_frame_rate"))
        time_base = self._parse_fraction(video_stream.get("time_base"))
        width = self._positive_int(video_stream.get("width"))
        height = self._positive_int(video_stream.get("height"))
        if frame_rate is None or time_base is None or width is None or height is None:
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "probe",
                "Video stream omitted valid frame rate, time base, or dimensions",
            )
        if width * height > MAX_DECODED_FRAME_PIXELS:
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "probe",
                "Decoded video frame exceeds the 8-megapixel limit",
            )
        audio_duration = (
            self._stream_duration(
                audio_stream,
                media_format,
                allow_format_fallback=len(audio_streams) == 1,
            )
            if audio_stream is not None and len(audio_streams) == 1
            else None
        )
        if audio_stream is not None and (
            audio_duration is None or audio_duration <= 0
        ):
            audio_duration = None
        probe = MediaProbeResult(
            succeeded=True,
            supported=True,
            media_sha256=self._sha256_file(media_path),
            byte_size=media_path.stat().st_size,
            container=str(media_format.get("format_name", "")),
            video_stream_present=True,
            video_duration_seconds=duration,
            frame_rate_numerator=frame_rate.numerator,
            frame_rate_denominator=frame_rate.denominator,
            audio_stream_present=audio_stream is not None,
            audio_duration_seconds=audio_duration,
            video_codec_name=str(video_stream.get("codec_name", "")) or None,
            video_width=width,
            video_height=height,
            video_time_base_numerator=time_base.numerator,
            video_time_base_denominator=time_base.denominator,
            audio_codec_name=(
                str(audio_stream.get("codec_name", "")) or None
                if audio_stream is not None
                else None
            ),
            audio_stream_count=len(audio_streams),
        )
        return probe, video_stream, audio_stream

    def _probe_frames(
        self,
        media_path: Path,
        output_directory: Path,
        deadline: float,
        probe: MediaProbeResult,
    ) -> tuple[_ProbedFrame, ...]:
        result = self._run_sandboxed(
            [
                self.ffprobe_bin,
                "-v",
                "error",
                "-protocol_whitelist",
                "file,pipe",
                "-select_streams",
                "v:0",
                "-show_frames",
                "-show_entries",
                "frame=best_effort_timestamp,best_effort_timestamp_time",
                "-of",
                "json",
                "/input/media",
            ],
            media_path,
            output_directory,
            deadline=deadline,
            stdout_limit=MAX_PROBE_OUTPUT_BYTES,
            file_limit=MAX_PROBE_OUTPUT_BYTES,
        )
        if result.timed_out:
            raise self._processing_error(
                AnalysisFailureCode.PROBE_FAILED,
                "frame_probe",
                "Frame timestamp probe exceeded the worker timeout",
            )
        if result.returncode != 0:
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "frame_probe",
                "FFprobe could not enumerate actual video frame timestamps",
            )
        try:
            document = json.loads(result.stdout)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "frame_probe",
                "FFprobe returned malformed frame timestamps",
            ) from exc
        raw_frames = document.get("frames")
        if not isinstance(raw_frames, list) or not raw_frames:
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "frame_probe",
                "Media contains no decodable video frames",
            )
        if len(raw_frames) > 100_000:
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "frame_probe",
                "Video frame count exceeds the bounded probe limit",
            )
        frames = []
        for ordinal, frame in enumerate(raw_frames):
            if not isinstance(frame, dict):
                continue
            try:
                pts = int(frame["best_effort_timestamp"])
                timestamp = float(frame["best_effort_timestamp_time"])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(timestamp) or not 0 <= timestamp <= (
                probe.video_duration_seconds or 0
            ):
                continue
            if frames and timestamp <= frames[-1].timestamp_seconds:
                continue
            frames.append(_ProbedFrame(ordinal, pts, timestamp))
        if not frames:
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "frame_probe",
                "Video has no verifiable monotonic frame timestamps",
            )
        return tuple(frames)

    def _detect_scenes(
        self,
        media_path: Path,
        output_directory: Path,
        deadline: float,
        probe: MediaProbeResult,
    ) -> tuple[SceneDetectionResult, AnalysisFailure | None]:
        remaining = deadline - time.monotonic()
        timeout = min(SCENE_DETECTION_TIMEOUT_SECONDS, remaining)
        if timeout <= 0:
            failure = self._failure(
                AnalysisFailureCode.EXTRACTION_FAILED,
                "scene_detection",
                "No worker time remained for scene detection",
            )
            return (
                SceneDetectionResult(
                    succeeded=False,
                    detector_name="ffmpeg_scene_score",
                    detector_version="ffmpeg",
                    failure_reason=failure.reason,
                ),
                failure,
            )
        result = self._run_sandboxed(
            [
                self.ffmpeg_bin,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "info",
                "-filter_threads",
                "1",
                "-threads",
                "1",
                "-protocol_whitelist",
                "file,pipe",
                "-i",
                "/input/media",
                "-map",
                "0:v:0",
                "-vf",
                "select='gt(scene,0.3)',showinfo",
                "-an",
                "-sn",
                "-dn",
                "-f",
                "null",
                "-",
            ],
            media_path,
            output_directory,
            deadline=deadline,
            timeout_seconds=timeout,
            stdout_limit=0,
            file_limit=MAX_FFMPEG_DIAGNOSTICS_BYTES,
        )
        if result.timed_out or result.returncode != 0:
            reason = (
                "Scene detection exceeded its bounded timeout"
                if result.timed_out
                else "FFmpeg scene detection failed"
            )
            failure = self._failure(
                AnalysisFailureCode.EXTRACTION_FAILED,
                "scene_detection",
                reason,
            )
            return (
                SceneDetectionResult(
                    succeeded=False,
                    detector_name="ffmpeg_scene_score",
                    detector_version="ffmpeg",
                    failure_reason=reason,
                ),
                failure,
            )
        boundaries = []
        for line in result.stderr.decode("utf-8", errors="replace").splitlines():
            time_match = _PTS_TIME_RE.search(line)
            if time_match is None:
                continue
            try:
                timestamp = float(time_match.group(1))
            except ValueError:
                continue
            if not math.isfinite(timestamp) or not 0 <= timestamp <= (
                probe.video_duration_seconds or 0
            ):
                continue
            pts_match = _PTS_RE.search(line)
            if pts_match is None:
                continue
            boundaries.append(
                SceneBoundary(
                    boundary_id=f"scene:{len(boundaries)}",
                    timestamp_seconds=timestamp,
                    media_sha256=probe.media_sha256 or "",
                    detector_name="ffmpeg_scene_score",
                    detector_version="ffmpeg",
                )
            )
            if len(boundaries) > MAX_DETECTED_SCENES:
                reason = "Scene detector exceeded the bounded boundary count"
                failure = self._failure(
                    AnalysisFailureCode.EXTRACTION_FAILED,
                    "scene_detection",
                    reason,
                )
                return (
                    SceneDetectionResult(
                        succeeded=False,
                        detector_name="ffmpeg_scene_score",
                        detector_version="ffmpeg",
                        failure_reason=reason,
                    ),
                    failure,
                )
        return (
            SceneDetectionResult(
                succeeded=True,
                detector_name="ffmpeg_scene_score",
                detector_version="ffmpeg",
                boundaries=tuple(boundaries),
            ),
            None,
        )

    def _plan_samples(
        self,
        records: tuple[_ProbedFrame, ...],
        probe: MediaProbeResult,
        scene_detection: SceneDetectionResult,
        manifest_id: str,
    ) -> tuple[
        tuple[tuple[str, float, int | None], ...],
        tuple[int, ...],
        AnalysisFailure | None,
    ]:
        duration = probe.video_duration_seconds
        gap = maximum_sampling_gap(duration or 0.0)
        if duration is None or gap is None:
            raise MediaProcessingError(
                VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                AnalysisFailureCode.UNSUPPORTED_MEDIA,
                "sampling",
                "Video duration is outside the v1 sampling policy",
            )
        slot_count = max(8, math.ceil(duration / gap) + 1)
        slot_count = min(slot_count, MAX_SUBMITTED_FRAMES)
        used_indices: set[int] = set()
        slot_plan: list[tuple[str, float, int | None]] = []
        for index in range(slot_count):
            target = duration * index / (slot_count - 1)
            available = [
                record
                for record in records
                if record.ordinal not in used_indices
            ]
            if not available:
                slot_plan.append((f"{manifest_id}:slot:{index}", target, None))
                continue
            nearest = min(
                available,
                key=lambda record: abs(record.timestamp_seconds - target),
            )
            used_indices.add(nearest.ordinal)
            slot_plan.append(
                (f"{manifest_id}:slot:{index}", target, nearest.ordinal)
            )

        budget_failure = None
        if scene_detection.succeeded:
            for boundary in scene_detection.boundaries:
                nearest = min(
                    records,
                    key=lambda record: abs(
                        record.timestamp_seconds - boundary.timestamp_seconds
                    ),
                )
                if abs(nearest.timestamp_seconds - boundary.timestamp_seconds) > 1.0:
                    continue
                if nearest.ordinal in used_indices:
                    continue
                if len(used_indices) >= MAX_SUBMITTED_FRAMES:
                    budget_failure = self._failure(
                        AnalysisFailureCode.EXTRACTION_FAILED,
                        "sampling",
                        "Scene sampling exceeded the global 48-frame budget",
                    )
                    break
                used_indices.add(nearest.ordinal)
                slot_plan.append(
                    (
                        f"{manifest_id}:scene-slot:{len(slot_plan)}",
                        nearest.timestamp_seconds,
                        nearest.ordinal,
                    )
                )
        return tuple(slot_plan), tuple(sorted(used_indices)), budget_failure

    def _extract_frames(
        self,
        media_path: Path,
        output_directory: Path,
        deadline: float,
        probe: MediaProbeResult,
        manifest: ExtractionManifest,
        records: tuple[_ProbedFrame, ...],
        selected_indices: tuple[int, ...],
    ) -> tuple[
        tuple[ProviderFramePayload, ...],
        frozenset[int],
        AnalysisFailure | None,
    ]:
        if not selected_indices:
            return (), frozenset(), self._failure(
                AnalysisFailureCode.EXTRACTION_FAILED,
                "frame_extraction",
                "Sampling produced no valid frame indices",
            )
        selection = "+".join(f"eq(n\\,{index})" for index in selected_indices)
        result = self._run_sandboxed(
            [
                self.ffmpeg_bin,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "info",
                "-filter_threads",
                "1",
                "-threads",
                "1",
                "-protocol_whitelist",
                "file,pipe",
                "-i",
                "/input/media",
                "-map",
                "0:v:0",
                "-vf",
                (
                    f"select='{selection}',showinfo,"
                    "scale=w='min(iw,2828)':h='min(ih,2828)':"
                    "force_original_aspect_ratio=decrease"
                ),
                "-fps_mode",
                "passthrough",
                "-frames:v",
                str(MAX_SUBMITTED_FRAMES),
                "-an",
                "-sn",
                "-dn",
                "-q:v",
                "2",
                "-threads",
                "1",
                "-y",
                "frame_%03d.jpg",
            ],
            media_path,
            output_directory,
            deadline=deadline,
            stdout_limit=0,
            file_limit=MAX_FRAME_IMAGE_BYTES,
        )
        showinfo = []
        for line in result.stderr.decode("utf-8", errors="replace").splitlines():
            pts_time_match = _PTS_TIME_RE.search(line)
            pts_match = _PTS_RE.search(line)
            if pts_time_match is None or pts_match is None:
                continue
            try:
                pts = int(pts_match.group(1))
                pts_time = float(pts_time_match.group(1))
            except ValueError:
                continue
            if math.isfinite(pts_time):
                showinfo.append((pts, pts_time))

        output_files = sorted(output_directory.glob("frame_*.jpg"))
        record_by_ordinal = {record.ordinal: record for record in records}
        payloads = []
        extracted_indices: set[int] = set()
        frame_duration = (
            (probe.frame_rate_denominator or 0)
            / (probe.frame_rate_numerator or 1)
        )
        for extraction_order, output_path in enumerate(output_files):
            if extraction_order >= len(selected_indices) or extraction_order >= len(showinfo):
                break
            ordinal = selected_indices[extraction_order]
            record = record_by_ordinal.get(ordinal)
            if record is None:
                continue
            pts, timestamp = showinfo[extraction_order]
            time_base_numerator = probe.video_time_base_numerator or 0
            time_base_denominator = probe.video_time_base_denominator or 0
            probed_pts_time = (
                record.pts * time_base_numerator / time_base_denominator
                if time_base_denominator
                else math.inf
            )
            if (
                pts != record.pts
                or abs(timestamp - record.timestamp_seconds) > frame_duration
                or abs(probed_pts_time - record.timestamp_seconds) > frame_duration
            ):
                continue
            try:
                image_bytes = output_path.read_bytes()
            except OSError:
                continue
            if (
                len(image_bytes) < 4
                or len(image_bytes) > MAX_FRAME_IMAGE_BYTES
                or not image_bytes.startswith(b"\xff\xd8")
                or not image_bytes.endswith(b"\xff\xd9")
            ):
                continue
            frame = ExtractedFrame(
                frame_id=f"{manifest.manifest_id}:frame:{ordinal}",
                image_sha256=hashlib.sha256(image_bytes).hexdigest(),
                media_sha256=manifest.media_sha256,
                manifest_id=manifest.manifest_id,
                pts=pts,
                pts_time_base_numerator=time_base_numerator,
                pts_time_base_denominator=time_base_denominator,
                timestamp_seconds=timestamp,
                manifest_timestamp_seconds=record.timestamp_seconds,
                timestamp_source=TimestampSource.DECODER_PTS,
            )
            payloads.append(ProviderFramePayload(frame, image_bytes))
            extracted_indices.add(ordinal)

        failure = None
        if result.timed_out:
            failure = self._failure(
                AnalysisFailureCode.EXTRACTION_FAILED,
                "frame_extraction",
                "Frame extraction exceeded the worker timeout",
            )
        elif result.returncode != 0:
            failure = self._failure(
                AnalysisFailureCode.EXTRACTION_FAILED,
                "frame_extraction",
                "FFmpeg failed during frame extraction",
            )
        elif len(payloads) != len(selected_indices):
            failure = self._failure(
                AnalysisFailureCode.EXTRACTION_FAILED,
                "frame_extraction",
                "One or more planned frames could not be extracted and verified",
            )
        return tuple(payloads), frozenset(extracted_indices), failure

    def _extract_audio(
        self,
        media_path: Path,
        output_directory: Path,
        deadline: float,
        probe: MediaProbeResult,
        audio_stream: dict | None,
        manifest: ExtractionManifest,
    ) -> tuple[tuple[ProviderAudioPayload, ...], AnalysisFailure | None]:
        if audio_stream is None:
            return (), None
        if probe.audio_duration_seconds is None:
            return (), self._failure(
                AnalysisFailureCode.EXTRACTION_FAILED,
                "audio_extraction",
                "Audio stream duration is unavailable",
            )
        if time.monotonic() >= deadline:
            return (), self._failure(
                AnalysisFailureCode.EXTRACTION_FAILED,
                "audio_extraction",
                "No worker time remained for audio extraction",
            )
        result = self._run_sandboxed(
            [
                self.ffmpeg_bin,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-threads",
                "1",
                "-protocol_whitelist",
                "file,pipe",
                "-i",
                "/input/media",
                "-map",
                "0:a:0",
                "-vn",
                "-sn",
                "-dn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                "-threads",
                "1",
                "-f",
                "wav",
                "-y",
                "audio.wav",
            ],
            media_path,
            output_directory,
            deadline=deadline,
            stdout_limit=0,
            file_limit=MAX_AUDIO_OUTPUT_BYTES,
        )
        audio_path = output_directory / "audio.wav"
        if result.timed_out or result.returncode != 0 or not audio_path.is_file():
            reason = (
                "Audio extraction exceeded the worker timeout"
                if result.timed_out
                else "FFmpeg failed during audio extraction"
            )
            return (), self._failure(
                AnalysisFailureCode.EXTRACTION_FAILED,
                "audio_extraction",
                reason,
            )
        try:
            audio_bytes = audio_path.read_bytes()
            with wave.open(str(audio_path), "rb") as audio_file:
                sample_rate = audio_file.getframerate()
                channels = audio_file.getnchannels()
                duration = audio_file.getnframes() / sample_rate
        except (OSError, wave.Error, ZeroDivisionError):
            return (), self._failure(
                AnalysisFailureCode.EXTRACTION_FAILED,
                "audio_extraction",
                "Extracted audio container is malformed",
            )
        if (
            not audio_bytes
            or len(audio_bytes) > MAX_AUDIO_OUTPUT_BYTES
            or duration <= 0
            or sample_rate <= 0
            or channels <= 0
        ):
            return (), self._failure(
                AnalysisFailureCode.EXTRACTION_FAILED,
                "audio_extraction",
                "Extracted audio exceeded limits or had invalid stream metadata",
            )
        segment = AudioSegment(
            segment_id=f"{manifest.manifest_id}:audio:0",
            audio_sha256=hashlib.sha256(audio_bytes).hexdigest(),
            media_sha256=manifest.media_sha256,
            start_seconds=0.0,
            end_seconds=min(duration, probe.audio_duration_seconds),
            sample_rate_hz=sample_rate,
            channels=channels,
            extraction_manifest_id=manifest.manifest_id,
        )
        return (ProviderAudioPayload(segment, audio_bytes),), None

    def _run_sandboxed(
        self,
        command: Sequence[str],
        media_path: Path,
        output_directory: Path,
        *,
        deadline: float,
        stdout_limit: int,
        file_limit: int,
        timeout_seconds: float | None = None,
    ) -> _ProcessResult:
        remaining = deadline - time.monotonic()
        timeout = min(
            timeout_seconds or self.max_worker_wall_seconds,
            self.max_worker_wall_seconds,
            remaining,
        )
        if timeout <= 0:
            return _ProcessResult(None, b"", b"", True)
        worker_cgroup = self._create_worker_cgroup()
        sandbox_command = [
            self.sandbox_bin,
            "--unshare-user",
            "--unshare-pid",
            "--unshare-net",
            "--die-with-parent",
            "--new-session",
            "--ro-bind",
            "/usr",
            "/usr",
            "--ro-bind",
            "/etc",
            "/etc",
        ]
        for library_path in ("/lib", "/lib64"):
            resolved_library_path = Path(library_path).resolve()
            if resolved_library_path.exists():
                sandbox_command.extend(
                    ["--ro-bind", str(resolved_library_path), library_path]
                )
        sandbox_command.extend(
            [
                "--dev",
                "/dev",
                "--proc",
                "/proc",
                "--tmpfs",
                "/tmp",
                "--dir",
                "/input",
                "--ro-bind",
                str(media_path),
                "/input/media",
                "--bind",
                str(output_directory),
                "/output",
                "--chdir",
                "/output",
                "--clearenv",
                "--setenv",
                "PATH",
                "/usr/bin:/bin",
                "--setenv",
                "LANG",
                "C",
                "--setenv",
                "HOME",
                "/nonexistent",
                "--uid",
                "65534",
                "--gid",
                "65534",
                "--cap-drop",
                "ALL",
                "--",
                *command,
            ]
        )
        cpu_seconds = max(1, min(self.max_worker_cpu_seconds, math.ceil(timeout)))
        hard_file_limit = max(file_limit, stdout_limit, MAX_FFMPEG_DIAGNOSTICS_BYTES)

        def set_worker_limits() -> None:
            resource.setrlimit(
                resource.RLIMIT_AS,
                (self.max_worker_memory_bytes, self.max_worker_memory_bytes),
            )
            resource.setrlimit(
                resource.RLIMIT_CPU,
                (cpu_seconds, cpu_seconds + 1),
            )
            resource.setrlimit(
                resource.RLIMIT_FSIZE,
                (hard_file_limit, hard_file_limit),
            )
            resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            (worker_cgroup / "cgroup.procs").write_text(
                str(os.getpid()),
                encoding="ascii",
            )

        try:
            with tempfile.TemporaryFile() as stderr_file:
                with tempfile.TemporaryFile() as stdout_file:
                    stdout_target = stdout_file if stdout_limit else subprocess.DEVNULL
                    try:
                        process = subprocess.Popen(
                            sandbox_command,
                            stdin=subprocess.DEVNULL,
                            stdout=stdout_target,
                            stderr=stderr_file,
                            cwd=output_directory,
                            env={"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"},
                            close_fds=True,
                            start_new_session=True,
                            preexec_fn=set_worker_limits,
                        )
                    except (OSError, subprocess.SubprocessError) as exc:
                        raise self._processing_error(
                            AnalysisFailureCode.PROBE_FAILED,
                            "worker_launch",
                            "Could not launch the isolated, resource-limited worker",
                        ) from exc
                    timed_out = False
                    try:
                        returncode = process.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        self._kill_worker_cgroup(worker_cgroup)
                        returncode = process.wait()
                    stderr_file.seek(0, os.SEEK_END)
                    stderr_size = stderr_file.tell()
                    stderr_file.seek(
                        max(0, stderr_size - MAX_FFMPEG_DIAGNOSTICS_BYTES)
                    )
                    stderr = stderr_file.read(MAX_FFMPEG_DIAGNOSTICS_BYTES)
                    if stdout_limit:
                        stdout_file.seek(0, os.SEEK_END)
                        stdout_size = stdout_file.tell()
                        if stdout_size > stdout_limit:
                            return _ProcessResult(
                                returncode,
                                b"",
                                stderr,
                                timed_out,
                            )
                        stdout_file.seek(0)
                        stdout = stdout_file.read(stdout_limit + 1)
                    else:
                        stdout = b""
            return _ProcessResult(returncode, stdout, stderr, timed_out)
        finally:
            self._cleanup_worker_cgroup(worker_cgroup)

    def _create_worker_cgroup(self) -> Path:
        try:
            controllers = (_WORKER_CGROUP_ROOT / "cgroup.controllers").read_text(
                encoding="ascii"
            ).split()
        except OSError as exc:
            raise self._processing_error(
                AnalysisFailureCode.PROBE_FAILED,
                "worker_limits",
                "A delegated cgroup v2 process controller is required",
            ) from exc
        if "pids" not in controllers:
            raise self._processing_error(
                AnalysisFailureCode.PROBE_FAILED,
                "worker_limits",
                "The delegated cgroup v2 pids controller is unavailable",
            )

        cgroup = _WORKER_CGROUP_ROOT / f"clip-hunter-{uuid4().hex}"
        created = False
        try:
            cgroup.mkdir(mode=0o700)
            created = True
            if not (cgroup / "cgroup.kill").is_file():
                raise OSError("cgroup.kill is unavailable")
            (cgroup / "pids.max").write_text(
                str(self.max_worker_processes),
                encoding="ascii",
            )
        except OSError as exc:
            if created:
                try:
                    cgroup.rmdir()
                except OSError as cleanup_error:
                    raise self._processing_error(
                        AnalysisFailureCode.PROBE_FAILED,
                        "worker_limits_cleanup",
                        "Could not remove an unstarted worker cgroup",
                    ) from cleanup_error
            raise self._processing_error(
                AnalysisFailureCode.PROBE_FAILED,
                "worker_limits",
                "Could not configure the delegated cgroup process limit",
            ) from exc
        return cgroup

    @staticmethod
    def _kill_worker_cgroup(cgroup: Path) -> None:
        try:
            (cgroup / "cgroup.kill").write_text("1", encoding="ascii")
        except OSError as exc:
            raise MediaProcessingError(
                VideoAnalysisStatus.ANALYSIS_FAILED,
                AnalysisFailureCode.EXTRACTION_FAILED,
                "worker_termination",
                "Could not terminate every process in the worker cgroup",
            ) from exc

    def _cleanup_worker_cgroup(self, cgroup: Path) -> None:
        try:
            current = int((cgroup / "pids.current").read_text(encoding="ascii"))
            if current:
                self._kill_worker_cgroup(cgroup)
            deadline = time.monotonic() + _WORKER_CGROUP_CLEANUP_SECONDS
            while time.monotonic() < deadline:
                current = int((cgroup / "pids.current").read_text(encoding="ascii"))
                if current == 0:
                    break
                time.sleep(0.02)
            if current:
                raise OSError("worker cgroup remained populated after termination")
            cgroup.rmdir()
        except (OSError, ValueError) as exc:
            raise self._processing_error(
                AnalysisFailureCode.EXTRACTION_FAILED,
                "worker_cgroup_cleanup",
                "Could not verify and remove the worker process cgroup",
            ) from exc

    @staticmethod
    def _parse_fraction(value) -> Fraction | None:
        if not isinstance(value, str) or not value or value in ("0/0", "N/A"):
            return None
        try:
            result = Fraction(value)
        except (ValueError, ZeroDivisionError, OverflowError):
            return None
        return result if result.numerator > 0 and result.denominator > 0 else None

    @staticmethod
    def _positive_int(value) -> int | None:
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if number > 0 else None

    @classmethod
    def _stream_duration(
        cls,
        stream: dict | None,
        media_format: dict,
        *,
        allow_format_fallback: bool = True,
    ) -> float | None:
        if stream is None:
            return None
        duration_values = [stream.get("duration")]
        if allow_format_fallback:
            duration_values.append(media_format.get("duration"))
        for value in duration_values:
            try:
                duration = float(value)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(duration) and duration > 0:
                return duration
        duration_ts = stream.get("duration_ts")
        time_base = cls._parse_fraction(stream.get("time_base"))
        if duration_ts is not None and time_base is not None:
            try:
                duration = int(duration_ts) * float(time_base)
            except (TypeError, ValueError, OverflowError):
                return None
            if math.isfinite(duration) and duration > 0:
                return duration
        return None

    @staticmethod
    def _failure(
        code: AnalysisFailureCode,
        stage: str,
        reason: str,
    ) -> AnalysisFailure:
        return AnalysisFailure(code=code, stage=stage, reason=reason)

    @classmethod
    def _processing_error(
        cls,
        code: AnalysisFailureCode,
        stage: str,
        reason: str,
    ) -> MediaProcessingError:
        return MediaProcessingError(
            VideoAnalysisStatus.ANALYSIS_FAILED,
            code,
            stage,
            reason,
        )
