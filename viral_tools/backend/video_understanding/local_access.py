"""Local-owner authorization for single-user TikTok feed operations."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from typing import Protocol


_FORWARDED_HEADERS = (
    "forwarded",
    "x-forwarded-for",
    "x-real-ip",
    "x-forwarded-host",
)


class RequestLike(Protocol):
    client: object
    headers: object
    state: object


@dataclass(frozen=True, slots=True)
class LocalOwnerAuthorization:
    principal_id: str = "local-owner"


_LOCAL_OWNER_AUTHORIZATION = LocalOwnerAuthorization()


def is_direct_loopback_request(request: RequestLike) -> bool:
    """Accept loopback peers only when no proxy-forwarded identity is present."""
    client = getattr(request, "client", None)
    host = getattr(client, "host", None)
    if not isinstance(host, str):
        return False
    try:
        if not ipaddress.ip_address(host).is_loopback:
            return False
    except ValueError:
        return False
    return not any(request.headers.get(name) for name in _FORWARDED_HEADERS)


def trusted_video_authorization(request: RequestLike) -> object | None:
    """Prefer server middleware identity; otherwise grant the local owner principal."""
    state_authorization = getattr(
        getattr(request, "state", None),
        "video_understanding_authorization",
        None,
    )
    if state_authorization is not None:
        return state_authorization
    if is_direct_loopback_request(request):
        return _LOCAL_OWNER_AUTHORIZATION
    return None
