import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import clip_engine
from video_understanding.contracts import (
    ClaimModality,
    EvidenceClaim,
    VideoAnalysisStatus,
    VideoUnderstandingOutcome,
)


def _enrichment(claims, *, outcome=VideoUnderstandingOutcome.PARTIAL):
    analysis = SimpleNamespace(
        status=VideoAnalysisStatus.PARTIAL_VIDEO_ANALYSIS,
        evidence=SimpleNamespace(
            verified_frame_ids=("frame-1", "frame-2"),
            frame_timestamps_seconds=(0.5, 1.0),
            extracted_frame_count=2,
            audio_available=False,
            claims=tuple(claims),
        ),
    )
    return SimpleNamespace(
        outcome=outcome,
        result=SimpleNamespace(analysis=analysis),
    )


class VideoUnderstandingJudgeInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_judge_receives_only_validated_frame_grounded_visual_claims(self):
        clip = {
            "id": "tt:123",
            "platform": "tiktok",
            "title": "A clip",
            "description": "",
            "tags": [],
            "channel": "creator",
            "duration_seconds": 8,
        }
        claims = [
            EvidenceClaim(
                claim_id="claim-valid",
                text="A person tosses a ball at 0.5 seconds.",
                modality=ClaimModality.VIDEO_VISUAL,
                evidence_ids=("frame-1",),
            ),
            EvidenceClaim(
                claim_id="claim-unverified",
                text="An unsupported claim.",
                modality=ClaimModality.VIDEO_VISUAL,
                evidence_ids=("invented-frame",),
            ),
            EvidenceClaim(
                claim_id="claim-audio",
                text="Someone says something.",
                modality=ClaimModality.AUDIO,
                evidence_ids=("frame-1",),
            ),
        ]
        video_evidence = clip_engine._video_evidence_for_judge({
            "tt:123": _enrichment(claims),
        })
        with patch.object(
            clip_engine,
            "llm_json",
            new=AsyncMock(return_value={
                "scores": [{
                    "id": "c1",
                    "score": 82,
                    "taste_score": None,
                    "violates": [],
                }],
            }),
        ) as llm:
            verdicts, errors = await clip_engine.judge_clips(
                object(), {}, [clip], "English", video_evidence=video_evidence
            )

        self.assertEqual(errors, [])
        self.assertEqual(verdicts["tt:123"]["score_basis"], "video_and_metadata")
        self.assertEqual(
            verdicts["tt:123"]["visual_status"],
            "VIDEO_EVIDENCE_SAMPLED",
        )
        submitted = llm.await_args.args[2]["candidates"][0]["video_evidence"]
        self.assertEqual(submitted["frame_timestamps_seconds"], [0.5, 1.0])
        self.assertEqual(len(submitted["claims"]), 1)
        self.assertEqual(submitted["claims"][0]["text"], claims[0].text)

    async def test_failed_or_absent_video_analysis_keeps_metadata_only_judge_input(self):
        clip = {
            "id": "tt:123",
            "platform": "tiktok",
            "title": "A clip",
            "description": "",
            "tags": [],
            "channel": "creator",
            "duration_seconds": 8,
        }
        failed = _enrichment(
            [EvidenceClaim(
                claim_id="claim-failed",
                text="Not eligible.",
                modality=ClaimModality.VIDEO_VISUAL,
                evidence_ids=("frame-1",),
            )],
            outcome=VideoUnderstandingOutcome.FAILED,
        )
        self.assertEqual(
            clip_engine._video_evidence_for_judge({"tt:123": failed}),
            {},
        )
        with patch.object(
            clip_engine,
            "llm_json",
            new=AsyncMock(return_value={
                "scores": [{
                    "id": "c1",
                    "score": 70,
                    "taste_score": None,
                    "violates": [],
                }],
            }),
        ) as llm:
            verdicts, errors = await clip_engine.judge_clips(
                object(), {}, [clip], "English"
            )

        self.assertEqual(errors, [])
        self.assertEqual(verdicts["tt:123"]["score_basis"], "metadata_only")
        self.assertEqual(verdicts["tt:123"]["visual_status"], "NEEDS_VISUAL_CHECK")
        self.assertNotIn("video_evidence", llm.await_args.args[2]["candidates"][0])


if __name__ == "__main__":
    unittest.main()
