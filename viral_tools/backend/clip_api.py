"""
Clip Hunter HTTP API

Standalone:   uvicorn clip_api:app --app-dir backend --port 8010
Existing app: from clip_api import router  ->  app.include_router(router)
"""

import os
from pathlib import Path
from typing import List, Literal

from fastapi import APIRouter, FastAPI, HTTPException
from pydantic import BaseModel, Field

import clip_engine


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


class SearchRequest(BaseModel):
    query: str = Field(min_length=2, max_length=300)
    instruction: str = Field("", max_length=2000)
    category: str = Field("auto", max_length=40)
    category_guidance: str = Field("", max_length=600)
    seed_query: str = Field("", max_length=80)
    platforms: List[Literal["youtube", "tiktok"]] = Field(
        default_factory=lambda: ["youtube"], min_length=1
    )
    time_window: Literal["24h", "7d", "30d", "any"] = "7d"
    ignore_time_words: bool = False
    max_seconds: int = Field(60, ge=5, le=180)
    top_n: int = Field(5, ge=1, le=20)
    min_score: int = Field(70, ge=0, le=100)
    min_views: int = Field(0, ge=0)
    exclude_words: List[str] = Field(default_factory=list, max_length=30)
    single_clip_only: bool = True
    region: str = Field("", pattern=r"^([A-Z]{2})?$")
    reply_language: Literal["km", "en"] = "km"
    liked: List[str] = Field(default_factory=list, max_length=10)
    disliked: List[str] = Field(default_factory=list, max_length=10)
    blocked_ids: List[str] = Field(default_factory=list, max_length=500)


@router.get("/status")
async def get_status():
    return clip_engine.status()


@router.post("/search")
async def search_clips(payload: SearchRequest):
    try:
        return await clip_engine.run_research(payload.model_dump())
    except clip_engine.EngineError as exc:
        raise HTTPException(
            status_code=exc.status, detail={"code": exc.code, "message": str(exc)}
        )


app = FastAPI(title="Clip Hunter API")
app.include_router(router)
