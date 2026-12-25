"""
Clip Hunter HTTP API

Standalone:   uvicorn clip_api:app --app-dir backend --port 8010
Existing app: from clip_api import router  ->  app.include_router(router)
"""

import os
import shutil
from pathlib import Path
from typing import Annotated, List, Literal, Union

from fastapi import APIRouter, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, model_validator

import clip_engine
from video_understanding.application import VideoUnderstandingApplication
from video_understanding.local_access import (
    is_direct_loopback_request,
    trusted_video_authorization,
)
from video_understanding.preprocessing import VideoPreprocessor
from video_understanding.providers.cloudflare_qwen import (
    QWEN_MODEL_ID,
    CloudflareQwenVisionGateway,
    CloudflareQwenVisionProvider,
)
from video_understanding.tiktok_locator import TikTokForYouMediaLocator
from tiktok_search import TIKTOK_PLAYBACK_HOSTS


def load_env_file(path: Path) -> None:
    """Tiny .env reader. Real environment variables (Codespaces secrets) win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        if value:
            os.environ.setdefault(key.strip(), value)


load_env_file(Path(__file__).with_name(".env"))

router = APIRouter(prefix="/api/v1/clip-hunter", tags=["clip-hunter"])
_DISABLED_VIDEO_UNDERSTANDING = VideoUnderstandingApplication(
    locator=None,
    preprocessor=None,
    provider_gateway=None,
    allowed_hosts=None,
)


def _create_video_understanding_application() -> VideoUnderstandingApplication:
    provider_gateway = None
    provider_model = os.environ.get("VIDEO_UNDERSTANDING_MODEL", QWEN_MODEL_ID)
    provider_base_url = (
        os.environ.get("VIDEO_UNDERSTANDING_BASE_URL", "").strip()
        or os.environ.get("LLM_BASE_URL", "").strip()
        or os.environ.get("LLM_BASH_URL", "").strip()
    )
    provider_api_key = (
        os.environ.get("VIDEO_UNDERSTANDING_API_KEY", "").strip()
        or os.environ.get("LLM_API_KEY", "").strip()
    )
    provider_configuration_error = None
    if provider_model != QWEN_MODEL_ID:
        provider_configuration_error = (
            "Configured VIDEO_UNDERSTANDING_MODEL is unsupported by this adapter"
        )
    elif not provider_base_url or not provider_api_key:
        provider_configuration_error = (
            "Configure VIDEO_UNDERSTANDING_BASE_URL and "
            "VIDEO_UNDERSTANDING_API_KEY, or provide a Cloudflare LLM endpoint "
            "and LLM_API_KEY"
        )
    else:
        try:
            provider_gateway = CloudflareQwenVisionGateway(
                CloudflareQwenVisionProvider(
                    base_url=provider_base_url,
                    api_token=provider_api_key,
                )
            )
        except ValueError:
            provider_configuration_error = (
                "Cloudflare video provider settings are invalid; expected the "
                "HTTPS Workers AI OpenAI-compatible account endpoint"
            )

    preprocessor = None
    if all(shutil.which(binary) for binary in ("ffmpeg", "ffprobe", "bwrap")):
        preprocessor = VideoPreprocessor()

    return VideoUnderstandingApplication(
        locator=TikTokForYouMediaLocator(),
        preprocessor=preprocessor,
        provider_gateway=provider_gateway,
        allowed_hosts={"tiktok": tuple(TIKTOK_PLAYBACK_HOSTS)},
        provider_configuration_error=provider_configuration_error,
    )


FeedbackReason = Literal[
    "plot_twist",
    "high_absurdity",
    "instant_karma",
    "chain_reaction",
    "good_pacing",
    "generic_random",
    "predictable",
    "no_twist",
    "compilation_long",
    "unsafe_injury",
    "watermark_repost",
]


class FeedbackExample(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    reasons: List[FeedbackReason] = Field(default_factory=list, max_length=4)


class SearchRequest(BaseModel):
    query: str = Field(min_length=2, max_length=300)
    learn_from_favorites: bool = True
    instruction: str = Field("", max_length=2000)
    category: str = Field("auto", max_length=40)
    category_guidance: str = Field("", max_length=600)
    seed_query: str = Field("", max_length=80)
    platforms: List[Literal[
        "youtube", "tiktok", "tiktok_apify", "tiktok_playwright"
    ]] = Field(
        default_factory=lambda: ["tiktok_playwright"], min_length=1
    )
    time_window: Literal["24h", "7d", "30d", "any"] = "7d"
    ignore_time_words: bool = False
    max_seconds: int = Field(60, ge=5, le=180)
    min_seconds: int = Field(0, ge=0, le=180)
    top_n: int = Field(5, ge=1, le=20)
    min_score: int = Field(70, ge=0, le=100)
    min_views: int = Field(0, ge=0)
    exclude_words: List[str] = Field(default_factory=list, max_length=30)
    single_clip_only: bool = True
    region: str = Field("", pattern=r"^([A-Z]{2})?$")
    reply_language: Literal["km", "en"] = "km"
    include_comments: bool = True
    liked: List[Union[str, FeedbackExample]] = Field(default_factory=list, max_length=30)
    disliked: List[Union[str, FeedbackExample]] = Field(default_factory=list, max_length=30)
    blocked_ids: List[str] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def validate_duration_range(self):
        if self.min_seconds > self.max_seconds:
            raise ValueError("min_seconds must not exceed max_seconds")
        return self


class SuggestionsRequest(BaseModel):
    history: List[Annotated[str, Field(max_length=300)]] = Field(default_factory=list, max_length=10)
    saved: List[Annotated[str, Field(max_length=160)]] = Field(default_factory=list, max_length=10)
    liked: List[FeedbackExample] = Field(default_factory=list, max_length=20)
    disliked: List[FeedbackExample] = Field(default_factory=list, max_length=20)
    reply_language: Literal["km", "en"] = "km"


@router.get("/status")
async def get_status(request: Request):
    status = clip_engine.status()
    application = (
        getattr(request.app.state, "video_understanding_application", None)
        or _DISABLED_VIDEO_UNDERSTANDING
    )
    issues = application.readiness_issues()
    video_model = os.environ.get("VIDEO_UNDERSTANDING_MODEL", QWEN_MODEL_ID)
    status["video_understanding"] = {
        "model": video_model,
        "ready": not issues,
        "issues": [
            {"dependency": issue.dependency, "reason": issue.reason}
            for issue in issues
        ],
    }
    return status


@router.post("/suggestions")
async def suggest_topics(payload: SuggestionsRequest):
    try:
        return await clip_engine.make_suggestions(payload.model_dump())
    except clip_engine.EngineError as exc:
        raise HTTPException(
            status_code=exc.status, detail={"code": exc.code, "message": str(exc)}
        )


@router.post("/search")
async def search_clips(payload: SearchRequest, request: Request):
    try:
        middleware_authorization = getattr(
            request.state,
            "video_understanding_authorization",
            None,
        )
        if (
            "tiktok_playwright" in payload.platforms
            and middleware_authorization is None
            and not is_direct_loopback_request(request)
        ):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "tiktok_search_local_only",
                    "message": (
                        "TikTok For You search is available only to direct "
                        "loopback clients unless server authentication is configured."
                    ),
                },
            )
        video_understanding = (
            getattr(request.app.state, "video_understanding_application", None)
            or _DISABLED_VIDEO_UNDERSTANDING
        )
        authorization = trusted_video_authorization(request)
        return await clip_engine.run_research(
            payload.model_dump(),
            video_understanding=video_understanding,
            authorization=authorization,
        )
    except clip_engine.EngineError as exc:
        raise HTTPException(
            status_code=exc.status, detail={"code": exc.code, "message": str(exc)}
        )


app = FastAPI(title="Clip Hunter API")
app.include_router(router)
app.state.video_understanding_application = _create_video_understanding_application()
