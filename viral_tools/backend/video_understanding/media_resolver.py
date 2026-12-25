"""Authorized HTTPS media retrieval with strict destination validation."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import os
import socket
import ssl
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Protocol, Sequence
from urllib.parse import urljoin, urlsplit

from .contracts import (
    AnalysisFailure,
    AnalysisFailureCode,
    MediaAccessState,
    MediaSource,
    VideoAnalysisStatus,
)

MAX_MEDIA_BYTES = 100 * 1024 * 1024
MAX_REDIRECTS = 5
MAX_RESPONSE_HEADER_BYTES = 64 * 1024
_READ_CHUNK_BYTES = 64 * 1024
_VIDEO_CONTENT_TYPES = frozenset(
    {"application/octet-stream", "application/mp4", "video/mp4", "video/quicktime"}
)


class MediaResolutionError(RuntimeError):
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
class AuthorizedMediaLocation:
    source_id: str
    platform: str
    access_state: MediaAccessState
    provenance_id: str
    media_url: str = field(repr=False)


class AuthorizedMediaLocator(Protocol):
    """Trusted, platform-specific adapter that returns only authorized media URLs."""

    async def locate(self, source: MediaSource) -> AuthorizedMediaLocation: ...


@dataclass(slots=True)
class ResolvedMedia:
    source_id: str
    platform: str
    provenance_id: str
    media_sha256: str
    byte_size: int
    path: Path
    _temporary_directory: tempfile.TemporaryDirectory = field(
        repr=False, compare=False
    )
    media_host_chain: tuple[str, ...] = ()

    def close(self) -> None:
        self._temporary_directory.cleanup()

    def __enter__(self) -> ResolvedMedia:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()


@dataclass(frozen=True, slots=True)
class _ValidatedTarget:
    hostname: str
    port: int
    path_and_query: str
    addresses: tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...]


@dataclass(frozen=True, slots=True)
class _HttpResponse:
    status_code: int
    headers: Mapping[str, str]
    bytes_written: int


class SecureMediaResolver:
    """Fetch direct media URLs returned by a trusted authorization-aware locator.

    Connections are made to validated numeric addresses while TLS verification and
    SNI continue to use the allowlisted hostname. No cookies, credentials, or
    browser state are sent.
    """

    def __init__(
        self,
        locator: AuthorizedMediaLocator,
        *,
        allowed_hosts: Mapping[str, Sequence[str]],
        allowed_ports: Mapping[str, Sequence[int]] | None = None,
        timeout_seconds: float = 30.0,
        max_bytes: int = MAX_MEDIA_BYTES,
        max_redirects: int = MAX_REDIRECTS,
        dns_resolver=None,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        if not 0 <= max_redirects <= MAX_REDIRECTS:
            raise ValueError(f"max_redirects must be between 0 and {MAX_REDIRECTS}")
        self._locator = locator
        self._allowed_hosts = {
            platform.casefold(): frozenset(self._normalize_host(host) for host in hosts)
            for platform, hosts in allowed_hosts.items()
        }
        self._allowed_ports = {
            self._normalize_host(host): frozenset(ports)
            for host, ports in (allowed_ports or {}).items()
        }
        if any(
            isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535
            for ports in self._allowed_ports.values()
            for port in ports
        ):
            raise ValueError("allowed_ports must contain valid TCP port numbers")
        self._timeout_seconds = timeout_seconds
        self._max_bytes = min(max_bytes, MAX_MEDIA_BYTES)
        self._max_redirects = max_redirects
        self._dns_resolver = dns_resolver or self._resolve_dns
        self._ssl_context = ssl.create_default_context()
        self._ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2

    @staticmethod
    def _normalize_host(host: str) -> str:
        try:
            normalized = host.encode("idna").decode("ascii").casefold().rstrip(".")
        except UnicodeError as exc:
            raise ValueError("Invalid host in media allowlist") from exc
        if not normalized or "/" in normalized or ":" in normalized or "*" in normalized:
            raise ValueError("Invalid host in media allowlist")
        return normalized

    @staticmethod
    async def _resolve_dns(
        hostname: str, port: int
    ) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...]:
        loop = asyncio.get_running_loop()
        records = await loop.getaddrinfo(
            hostname,
            port,
            type=socket.SOCK_STREAM,
        )
        addresses = []
        for _family, _socktype, _protocol, _canonical_name, sockaddr in records:
            raw_address = sockaddr[0].split("%", 1)[0]
            addresses.append(ipaddress.ip_address(raw_address))
        return tuple(dict.fromkeys(addresses))

    @staticmethod
    def _is_public_address(
        address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> bool:
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        return (
            address.is_global
            and not address.is_private
            and not address.is_loopback
            and not address.is_link_local
            and not address.is_multicast
            and not address.is_reserved
            and not address.is_unspecified
        )

    def _host_allowed(self, hostname: str, platform: str) -> bool:
        allowlist = self._allowed_hosts.get(platform.casefold(), frozenset())
        return hostname in allowlist

    async def _validate_target(
        self,
        url: str,
        platform: str,
        deadline: float,
    ) -> _ValidatedTarget:
        try:
            parsed = urlsplit(url)
            hostname = parsed.hostname
            port = parsed.port
        except ValueError as exc:
            raise self._denied("Media URL is malformed") from exc
        if (
            parsed.scheme.casefold() != "https"
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise self._denied("Media URL must be credential-free HTTPS")
        try:
            hostname = self._normalize_host(hostname)
        except ValueError as exc:
            raise self._denied("Media URL hostname is invalid") from exc
        port = 443 if port is None else port
        if port != 443 and port not in self._allowed_ports.get(hostname, frozenset()):
            raise self._denied("Media URL uses a disallowed port")
        if not self._host_allowed(hostname, platform):
            raise self._denied("Media URL host is not allowlisted for this platform")
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            pass
        else:
            raise self._denied("IP-literal media URLs are not allowed")

        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise self._unavailable("Media resolution timed out")
        try:
            addresses = await asyncio.wait_for(
                self._dns_resolver(hostname, 443),
                timeout=remaining,
            )
        except (OSError, asyncio.TimeoutError) as exc:
            raise self._unavailable("Media hostname could not be resolved") from exc
        if not addresses:
            raise self._unavailable("Media hostname returned no addresses")
        if any(not self._is_public_address(address) for address in addresses):
            raise self._denied("Media hostname resolved to a private or reserved address")
        request_target = parsed.path or "/"
        if parsed.query:
            request_target += "?" + parsed.query
        if not request_target.isascii() or any(
            ord(character) <= 0x20 or ord(character) >= 0x7F
            for character in request_target
        ):
            raise self._denied("Media URL contains an invalid HTTP request target")
        return _ValidatedTarget(hostname, port, request_target, tuple(addresses))

    async def resolve(self, source: MediaSource) -> ResolvedMedia:
        if (
            not isinstance(source, MediaSource)
            or not isinstance(source.source_id, str)
            or not source.source_id.strip()
            or not isinstance(source.platform, str)
            or not source.platform.strip()
            or not isinstance(source.provenance_id, str)
            or not source.provenance_id.strip()
            or not isinstance(source.access_state, MediaAccessState)
        ):
            raise MediaResolutionError(
                VideoAnalysisStatus.ANALYSIS_FAILED,
                AnalysisFailureCode.INVALID_REQUEST,
                "authorization",
                "Media source identity and provenance are invalid",
            )
        if source.access_state is not MediaAccessState.AUTHORIZED:
            if source.access_state is MediaAccessState.ACCESS_DENIED:
                raise MediaResolutionError(
                    VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
                    AnalysisFailureCode.MEDIA_ACCESS_DENIED,
                    "authorization",
                    "Media source access was denied",
                )
            raise MediaResolutionError(
                VideoAnalysisStatus.MEDIA_UNAVAILABLE,
                AnalysisFailureCode.MEDIA_UNAVAILABLE,
                "authorization",
                "Media source is unavailable",
            )

        location = await self._locator.locate(source)
        if (
            not isinstance(location, AuthorizedMediaLocation)
            or not isinstance(location.source_id, str)
            or not isinstance(location.platform, str)
            or not isinstance(location.provenance_id, str)
            or not location.provenance_id.strip()
            or not isinstance(location.access_state, MediaAccessState)
            or not isinstance(location.media_url, str)
            or not location.media_url.strip()
            or location.source_id != source.source_id
            or location.platform.casefold() != source.platform.casefold()
        ):
            raise MediaResolutionError(
                VideoAnalysisStatus.ANALYSIS_FAILED,
                AnalysisFailureCode.EVIDENCE_INVALID,
                "authorization",
                "Media locator returned mismatched source provenance",
            )
        if location.access_state is MediaAccessState.ACCESS_DENIED:
            raise MediaResolutionError(
                VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
                AnalysisFailureCode.MEDIA_ACCESS_DENIED,
                "authorization",
                "Media locator denied access",
            )
        if location.access_state is not MediaAccessState.AUTHORIZED:
            raise MediaResolutionError(
                VideoAnalysisStatus.MEDIA_UNAVAILABLE,
                AnalysisFailureCode.MEDIA_UNAVAILABLE,
                "authorization",
                "Media locator reported no authorized media",
            )

        temporary_directory = tempfile.TemporaryDirectory(prefix="clip-media-")
        path = Path(temporary_directory.name) / "authorized-media.bin"
        os.chmod(temporary_directory.name, 0o700)
        retain_temporary_directory = False
        try:
            deadline = asyncio.get_running_loop().time() + self._timeout_seconds
            current_url = location.media_url
            media_host_chain = []
            for redirect_count in range(self._max_redirects + 1):
                target = await self._validate_target(
                    current_url, source.platform, deadline
                )
                media_host_chain.append(target.hostname)
                response = await self._request_once(
                    target,
                    path,
                    deadline=deadline,
                )
                if response.status_code in (301, 302, 303, 307, 308):
                    if redirect_count == self._max_redirects:
                        raise self._denied("Media exceeded the redirect limit")
                    redirect = response.headers.get("location")
                    if not redirect:
                        raise self._denied("Media redirect omitted its destination")
                    current_url = urljoin(current_url, redirect)
                    if self._looks_like_login_redirect(current_url):
                        raise MediaResolutionError(
                            VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
                            AnalysisFailureCode.MEDIA_ACCESS_DENIED,
                            "media_resolution",
                            "Media service redirected to an authentication or CAPTCHA page",
                        )
                    continue
                if response.status_code in (401, 403):
                    raise MediaResolutionError(
                        VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
                        AnalysisFailureCode.MEDIA_ACCESS_DENIED,
                        "media_resolution",
                        "Media service denied access",
                    )
                if response.status_code in (404, 410):
                    raise self._unavailable("Authorized media no longer exists")
                if response.status_code != 200:
                    raise self._unavailable(
                        f"Media service returned HTTP {response.status_code}"
                    )
                content_type = response.headers.get("content-type", "")
                content_type = content_type.split(";", 1)[0].strip().casefold()
                if content_type not in _VIDEO_CONTENT_TYPES and not content_type.startswith(
                    "video/"
                ):
                    if content_type in ("text/html", "application/xhtml+xml"):
                        raise MediaResolutionError(
                            VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
                            AnalysisFailureCode.MEDIA_ACCESS_DENIED,
                            "media_resolution",
                            "Media service returned an HTML access page",
                        )
                    raise MediaResolutionError(
                        VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                        AnalysisFailureCode.UNSUPPORTED_MEDIA,
                        "media_resolution",
                        "Media service did not return a video media type",
                    )
                if response.bytes_written <= 0 or response.bytes_written > self._max_bytes:
                    raise MediaResolutionError(
                        VideoAnalysisStatus.UNSUPPORTED_MEDIA,
                        AnalysisFailureCode.UNSUPPORTED_MEDIA,
                        "media_download",
                        "Media size is empty or exceeds the configured byte limit",
                    )
                digest = hashlib.sha256()
                with path.open("rb") as media_file:
                    for chunk in iter(lambda: media_file.read(_READ_CHUNK_BYTES), b""):
                        digest.update(chunk)
                resolved_media = ResolvedMedia(
                    source_id=source.source_id,
                    platform=source.platform,
                    provenance_id=location.provenance_id,
                    media_sha256=digest.hexdigest(),
                    byte_size=response.bytes_written,
                    path=path,
                    _temporary_directory=temporary_directory,
                    media_host_chain=tuple(media_host_chain),
                )
                retain_temporary_directory = True
                return resolved_media
            raise self._denied("Media redirect processing did not terminate")
        finally:
            if not retain_temporary_directory:
                temporary_directory.cleanup()

    async def _request_once(
        self,
        target: _ValidatedTarget,
        destination: Path,
        *,
        deadline: float,
    ) -> _HttpResponse:
        reader = None
        writer = None
        last_connect_error: OSError | asyncio.TimeoutError | None = None
        for address in target.addresses:
            family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise self._unavailable("Media download timed out")
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(
                        host=str(address),
                        port=target.port,
                        family=family,
                        ssl=self._ssl_context,
                        server_hostname=target.hostname,
                        limit=MAX_RESPONSE_HEADER_BYTES,
                    ),
                    timeout=remaining,
                )
                break
            except (OSError, asyncio.TimeoutError) as exc:
                last_connect_error = exc
        if reader is None or writer is None:
            raise self._unavailable("Could not connect to authorized media host") from last_connect_error

        try:
            request = (
                f"GET {target.path_and_query} HTTP/1.1\r\n"
                f"Host: {target.hostname}"
                f"{':' + str(target.port) if target.port != 443 else ''}\r\n"
                "User-Agent: clip-hunter-media-resolver/1\r\n"
                "Accept: video/*,application/octet-stream\r\n"
                "Accept-Encoding: identity\r\n"
                "Connection: close\r\n\r\n"
            )
            writer.write(request.encode("ascii"))
            await writer.drain()
            status_line = await self._readline(reader, deadline)
            parts = status_line.decode("latin-1").strip().split(" ", 2)
            if len(parts) < 2 or not parts[0].startswith("HTTP/1."):
                raise self._denied("Media server returned a malformed HTTP status")
            try:
                status_code = int(parts[1])
            except ValueError as exc:
                raise self._denied("Media server returned a malformed HTTP status") from exc

            headers: dict[str, str] = {}
            header_bytes = len(status_line)
            while True:
                line = await self._readline(reader, deadline)
                header_bytes += len(line)
                if header_bytes > MAX_RESPONSE_HEADER_BYTES:
                    raise self._denied("Media response headers exceeded the limit")
                if line in (b"\r\n", b"\n"):
                    break
                name, separator, value = line.partition(b":")
                if not separator or not name:
                    raise self._denied("Media server returned malformed headers")
                key = name.decode("latin-1").strip().casefold()
                if key in headers:
                    raise self._denied("Media server returned duplicate headers")
                headers[key] = value.decode("latin-1").strip()

            if status_code != 200:
                return _HttpResponse(status_code, headers, 0)

            length_header = headers.get("content-length")
            if length_header is not None:
                try:
                    content_length = int(length_header)
                except ValueError as exc:
                    raise self._denied("Media server returned an invalid content length") from exc
                if content_length < 0:
                    raise self._denied("Media server returned an invalid content length")
                if content_length > self._max_bytes:
                    raise self._too_large()
            transfer_encoding = headers.get("transfer-encoding", "").casefold()
            if transfer_encoding and transfer_encoding != "chunked":
                raise self._denied("Media server used an unsupported transfer encoding")
            if transfer_encoding == "chunked" and length_header is not None:
                raise self._denied("Media server returned conflicting body framing")

            written = 0
            with destination.open("wb") as media_file:
                if transfer_encoding == "chunked":
                    written = await self._read_chunked_body(
                        reader, media_file, deadline
                    )
                elif length_header is not None:
                    written = await self._read_fixed_body(
                        reader,
                        media_file,
                        content_length,
                        deadline,
                    )
                else:
                    written = await self._read_until_eof(
                        reader, media_file, deadline
                    )
            return _HttpResponse(status_code, headers, written)
        except (OSError, asyncio.IncompleteReadError) as exc:
            raise self._unavailable("Media server connection failed") from exc
        finally:
            writer.close()

    async def _readline(self, reader: asyncio.StreamReader, deadline: float) -> bytes:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise self._unavailable("Media download timed out")
        try:
            return await asyncio.wait_for(reader.readline(), timeout=remaining)
        except asyncio.TimeoutError as exc:
            raise self._unavailable("Media download timed out") from exc
        except asyncio.IncompleteReadError as exc:
            raise self._unavailable("Media server closed during its response") from exc
        except (asyncio.LimitOverrunError, ValueError) as exc:
            raise self._denied("Media server returned an overlong HTTP line") from exc

    async def _read_fixed_body(
        self,
        reader: asyncio.StreamReader,
        media_file,
        content_length: int,
        deadline: float,
    ) -> int:
        written = 0
        while written < content_length:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise self._unavailable("Media download timed out")
            try:
                chunk = await asyncio.wait_for(
                    reader.read(min(_READ_CHUNK_BYTES, content_length - written)),
                    timeout=remaining,
                )
            except asyncio.TimeoutError as exc:
                raise self._unavailable("Media download timed out") from exc
            if not chunk:
                raise self._unavailable("Media response ended before content length")
            written += len(chunk)
            if written > self._max_bytes:
                raise self._too_large()
            media_file.write(chunk)
        return written

    async def _read_chunked_body(self, reader, media_file, deadline: float) -> int:
        written = 0
        while True:
            line = await self._readline(reader, deadline)
            if not line.endswith(b"\r\n"):
                raise self._denied("Media server returned malformed chunk framing")
            try:
                chunk_size = int(line.split(b";", 1)[0].strip(), 16)
            except ValueError as exc:
                raise self._denied("Media server returned malformed chunk framing") from exc
            if chunk_size < 0 or written + chunk_size > self._max_bytes:
                raise self._too_large()
            if chunk_size == 0:
                trailer_bytes = 0
                while True:
                    trailer = await self._readline(reader, deadline)
                    trailer_bytes += len(trailer)
                    if trailer_bytes > MAX_RESPONSE_HEADER_BYTES:
                        raise self._denied("Media trailers exceeded the header limit")
                    if trailer in (b"\r\n", b"\n"):
                        return written
                    if b":" not in trailer:
                        raise self._denied("Media server returned malformed trailers")
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise self._unavailable("Media download timed out")
            try:
                chunk = await asyncio.wait_for(
                    reader.readexactly(chunk_size + 2),
                    timeout=remaining,
                )
            except (asyncio.IncompleteReadError, asyncio.TimeoutError) as exc:
                raise self._unavailable("Media response ended during a chunk") from exc
            if not chunk.endswith(b"\r\n"):
                raise self._denied("Media server returned malformed chunk framing")
            media_file.write(chunk[:-2])
            written += chunk_size

    async def _read_until_eof(self, reader, media_file, deadline: float) -> int:
        written = 0
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise self._unavailable("Media download timed out")
            try:
                chunk = await asyncio.wait_for(
                    reader.read(_READ_CHUNK_BYTES),
                    timeout=remaining,
                )
            except asyncio.TimeoutError as exc:
                raise self._unavailable("Media download timed out") from exc
            if not chunk:
                return written
            written += len(chunk)
            if written > self._max_bytes:
                raise self._too_large()
            media_file.write(chunk)

    @staticmethod
    def _looks_like_login_redirect(url: str) -> bool:
        path = urlsplit(url).path.casefold()
        return any(marker in path for marker in ("login", "signin", "captcha", "verify"))

    @staticmethod
    def _denied(reason: str) -> MediaResolutionError:
        return MediaResolutionError(
            VideoAnalysisStatus.MEDIA_ACCESS_DENIED,
            AnalysisFailureCode.MEDIA_ACCESS_DENIED,
            "media_security",
            reason,
        )

    @staticmethod
    def _unavailable(reason: str) -> MediaResolutionError:
        return MediaResolutionError(
            VideoAnalysisStatus.MEDIA_UNAVAILABLE,
            AnalysisFailureCode.MEDIA_UNAVAILABLE,
            "media_resolution",
            reason,
        )

    @staticmethod
    def _too_large() -> MediaResolutionError:
        return MediaResolutionError(
            VideoAnalysisStatus.UNSUPPORTED_MEDIA,
            AnalysisFailureCode.UNSUPPORTED_MEDIA,
            "media_download",
            "Media exceeded the configured byte limit",
        )
