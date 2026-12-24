"""Backend-owned, measurable v1 video-analysis acceptance policy."""

from __future__ import annotations

import math
from dataclasses import dataclass

from .contracts import (
    AudioSegment,
    ExtractedFrame,
    SamplingSlot,
    SceneDetectionResult,
)

POLICY_VERSION = "v1"
MIN_VALID_FRAMES = 8
MAX_SUBMITTED_FRAMES = 48
SAMPLE_SLOT_COVERAGE_MINIMUM = 0.90
SCENE_CHANGE_COVERAGE_MINIMUM = 0.90
AUDIO_COVERAGE_MINIMUM = 0.90
SCENE_BOUNDARY_TOLERANCE_SECONDS = 1.0
MAX_SUPPORTED_DURATION_SECONDS = 180.0


@dataclass(frozen=True, slots=True)
class AcceptanceEvaluation:
    accepted_frame_ids: tuple[str, ...]
    frame_timestamps_seconds: tuple[float, ...]
    video_sample_slot_coverage: float
    maximum_sampling_gap_seconds: float | None
    scene_change_coverage: float | None
    audio_coverage: float | None
    complete: bool
    failures: tuple[str, ...]


def maximum_sampling_gap(duration_seconds: float) -> float | None:
    if (
        not isinstance(duration_seconds, (int, float))
        or isinstance(duration_seconds, bool)
        or not math.isfinite(duration_seconds)
        or duration_seconds <= 0
    ):
        return None
    if duration_seconds <= 30:
        return 2.0
    if duration_seconds <= 90:
        return 5.0
    if duration_seconds <= 180:
        return 10.0
    return None


def _audio_union_seconds(segments: tuple[AudioSegment, ...]) -> float:
    intervals = sorted((segment.start_seconds, segment.end_seconds) for segment in segments)
    if not intervals:
        return 0.0
    total = 0.0
    start, end = intervals[0]
    for next_start, next_end in intervals[1:]:
        if next_start <= end:
            end = max(end, next_end)
        else:
            total += end - start
            start, end = next_start, next_end
    return total + end - start


def evaluate_acceptance(
    *,
    duration_seconds: float,
    source_frame_duration_seconds: float | None,
    submitted_frame_count: int,
    frames_by_id: dict[str, ExtractedFrame],
    slots: tuple[SamplingSlot, ...],
    processed_frame_ids: frozenset[str],
    audio_stream_present: bool | None,
    audio_duration_seconds: float | None,
    audio_segments_by_id: dict[str, AudioSegment],
    processed_audio_segment_ids: frozenset[str],
    scene_detection: SceneDetectionResult | None,
) -> AcceptanceEvaluation:
    """Evaluate validated extraction/provider records; never infer continuity."""
    failures: list[str] = []
    max_gap_limit = maximum_sampling_gap(duration_seconds)
    if max_gap_limit is None:
        return AcceptanceEvaluation(
            accepted_frame_ids=(),
            frame_timestamps_seconds=(),
            video_sample_slot_coverage=0.0,
            maximum_sampling_gap_seconds=None,
            scene_change_coverage=None,
            audio_coverage=None,
            complete=False,
            failures=("unsupported_video_duration",),
        )

    if submitted_frame_count > MAX_SUBMITTED_FRAMES or len(slots) > MAX_SUBMITTED_FRAMES:
        failures.append("sampling_budget_exceeded")
    valid_frame_tolerance = (
        isinstance(source_frame_duration_seconds, (int, float))
        and not isinstance(source_frame_duration_seconds, bool)
        and math.isfinite(source_frame_duration_seconds)
        and source_frame_duration_seconds > 0
    )
    if not valid_frame_tolerance:
        frame_tolerance = 0.0
    else:
        frame_tolerance = source_frame_duration_seconds
    if (
        not isinstance(source_frame_duration_seconds, (int, float))
        or isinstance(source_frame_duration_seconds, bool)
        or not math.isfinite(source_frame_duration_seconds)
        or source_frame_duration_seconds <= 0
    ):
        failures.append("probed_frame_rate_unavailable")
    if not slots:
        failures.append("no_planned_sample_slots")
        slot_coverage = 0.0
    else:
        successful_slots = 0
        assigned_frame_ids: set[str] = set()
        for slot in slots:
            if (
                not isinstance(slot.target_timestamp_seconds, (int, float))
                or isinstance(slot.target_timestamp_seconds, bool)
                or not math.isfinite(slot.target_timestamp_seconds)
                or not 0 <= slot.target_timestamp_seconds <= duration_seconds
            ):
                continue
            frame_id = slot.extracted_frame_id
            frame = frames_by_id.get(frame_id) if frame_id else None
            if frame is None or frame_id not in processed_frame_ids:
                continue
            if frame_id in assigned_frame_ids:
                continue
            if abs(frame.timestamp_seconds - slot.target_timestamp_seconds) > (
                frame_tolerance
            ):
                continue
            assigned_frame_ids.add(frame_id)
            successful_slots += 1
        slot_coverage = successful_slots / len(slots)
        if slot_coverage < SAMPLE_SLOT_COVERAGE_MINIMUM:
            failures.append("video_sample_slot_coverage_below_90_percent")

    accepted_frame_ids = tuple(
        slot.extracted_frame_id
        for slot in slots
        if slot.extracted_frame_id is not None
        and isinstance(slot.target_timestamp_seconds, (int, float))
        and not isinstance(slot.target_timestamp_seconds, bool)
        and math.isfinite(slot.target_timestamp_seconds)
        and 0 <= slot.target_timestamp_seconds <= duration_seconds
        and slot.extracted_frame_id in frames_by_id
        and slot.extracted_frame_id in processed_frame_ids
        and abs(
            frames_by_id[slot.extracted_frame_id].timestamp_seconds
            - slot.target_timestamp_seconds
        ) <= frame_tolerance
    )
    accepted_frame_ids = tuple(dict.fromkeys(accepted_frame_ids))
    timestamps = tuple(sorted(
        frames_by_id[frame_id].timestamp_seconds for frame_id in accepted_frame_ids
    ))
    if len(accepted_frame_ids) < MIN_VALID_FRAMES:
        failures.append("fewer_than_8_provider_analyzed_frames")

    maximum_gap = max(
        (right - left for left, right in zip(timestamps, timestamps[1:])),
        default=None,
    )
    if maximum_gap is not None and maximum_gap > max_gap_limit:
        failures.append("maximum_sampling_gap_exceeded")
    if timestamps and (
        timestamps[0] > max_gap_limit
        or duration_seconds - timestamps[-1] > max_gap_limit
    ):
        failures.append("video_endpoint_sampling_gap_exceeded")

    scene_coverage: float | None = None
    if scene_detection is None or not scene_detection.succeeded:
        failures.append("scene_detection_unavailable_or_failed")
    elif scene_detection.boundaries:
        covered_boundaries = sum(
            any(
                abs(timestamp - boundary.timestamp_seconds)
                <= SCENE_BOUNDARY_TOLERANCE_SECONDS
                for timestamp in timestamps
            )
            for boundary in scene_detection.boundaries
        )
        scene_coverage = covered_boundaries / len(scene_detection.boundaries)
        if scene_coverage < SCENE_CHANGE_COVERAGE_MINIMUM:
            failures.append("scene_change_coverage_below_90_percent")

    audio_coverage: float | None = None
    if audio_stream_present is None:
        failures.append("audio_stream_presence_unknown")
    elif audio_stream_present:
        if (
            audio_duration_seconds is None
            or not isinstance(audio_duration_seconds, (int, float))
            or isinstance(audio_duration_seconds, bool)
            or not math.isfinite(audio_duration_seconds)
            or audio_duration_seconds <= 0
        ):
            failures.append("audio_duration_unknown")
        else:
            processed_segments = tuple(
                audio_segments_by_id[segment_id]
                for segment_id in processed_audio_segment_ids
                if segment_id in audio_segments_by_id
            )
            audio_coverage = min(
                1.0,
                _audio_union_seconds(processed_segments) / audio_duration_seconds,
            )
            if audio_coverage < AUDIO_COVERAGE_MINIMUM:
                failures.append("audio_coverage_below_90_percent")

    return AcceptanceEvaluation(
        accepted_frame_ids=accepted_frame_ids,
        frame_timestamps_seconds=timestamps,
        video_sample_slot_coverage=slot_coverage,
        maximum_sampling_gap_seconds=maximum_gap,
        scene_change_coverage=scene_coverage,
        audio_coverage=audio_coverage,
        complete=not failures,
        failures=tuple(failures),
    )
