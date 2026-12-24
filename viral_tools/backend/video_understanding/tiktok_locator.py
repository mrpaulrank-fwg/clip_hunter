"""Resolve only authenticated For You playback URLs for the local owner."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from .application import CandidateMediaReference, TrustedAuthorizationContext
from .contracts import (
    AnalysisFailureCode,
    MediaAccessState,
    VideoAnalysisStatus,
)
from .local_access import LocalOwnerAuthorization
from .media_resolver import AuthorizedMediaLocation, MediaResolutionError


_TIKTOK_VIDEO_PATH = re.compile(r"^/@[^/]+/video/(\d+)/?$")


class TikTokForYouMediaLocator:
    """Use a playback URL captured from the server's authenticated feed response."""

    async def locate(
        self,
        candidate: CandidateMediaReference,
        authorization: TrustedAuthorizationContext,
    ) -> AuthorizedMediaLocation:
        if not isinstance(authorization, LocalOwnerAuthorization):
            raise MediaResolutionError(
                VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
                AnalysisFailureCode.MEDIA_ACCESS_DENIED,
                "authorization",
                "TikTok media is restricted to the local owner",
            )
        page = urlsplit(candidate.page_url)
        match = _TIKTOK_VIDEO_PATH.fullmatch(page.path)
        if (
            candidate.platform.casefold() != "tiktok"
            or page.scheme != "https"
            or page.hostname != "www.tiktok.com"
            or page.username is not None
            or page.password is not None
            or page.query
            or page.fragment
            or match is None
            or match.group(1) != candidate.source_id
        ):
            raise MediaResolutionError(
                VideoAnalysisStatus.ANALYSIS_FAILED,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "media_locator",
                "TikTok candidate page identity is invalid",
            )

        from tiktok_search import cached_for_you_media_url

        media_url = cached_for_you_media_url(candidate.source_id)
        if media_url is None:
            raise MediaResolutionError(
                VideoAnalysisStatus.MEDIA_UNAVAILABLE,
                AnalysisFailureCode.MEDIA_UNAVAILABLE,
                "media_locator",
                "No fresh playback URL is available from the authenticated feed",
            )
        return AuthorizedMediaLocation(
            source_id=candidate.source_id,
            platform="tiktok",
            access_state=MediaAccessState.AUTHORIZED,
            provenance_id=f"tiktok-for-you:{candidate.source_id}",
            media_url=media_url,
        )
