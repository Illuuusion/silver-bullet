"""Bounded HTTP media downloader with conservative SSRF protections."""

import asyncio
import ipaddress
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Protocol, cast
from urllib.parse import urlparse

import httpcore
import httpx
from httpx._transports.default import map_httpcore_exceptions

from app.content.media_acquisition import ContentMediaAcquisitionError, DownloadedMedia
from app.infrastructure.media_formats import UnsupportedMedia, media_format

DEFAULT_MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_REDIRECTS = 3


class UnsafeMediaUrlError(ContentMediaAcquisitionError):
    """Raised before a request can reach a non-public network destination."""


class MediaDownloadError(ContentMediaAcquisitionError):
    """Raised for unavailable, malformed, or over-budget provider media."""


class MediaDownloadPermanentError(MediaDownloadError):
    """Deterministic source or media contract violation."""


Resolver = Callable[[str, int], Awaitable[tuple[str, ...]]]
type SocketOption = (
    tuple[int, int, int] | tuple[int, int, bytes | bytearray] | tuple[int, int, None, int]
)
NetworkBackendFactory = Callable[[str], httpcore.AsyncNetworkBackend]


class _AsyncNetworkBackend(Protocol):
    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore.AsyncNetworkStream: ...
    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore.AsyncNetworkStream: ...
    async def sleep(self, seconds: float) -> None: ...


class _ClosableAsyncByteStream(Protocol):
    def __aiter__(self) -> AsyncIterator[bytes]: ...
    async def aclose(self) -> None: ...


class _HttpcoreResponse(Protocol):
    status: int
    headers: list[tuple[bytes, bytes]]
    stream: _ClosableAsyncByteStream
    extensions: dict[str, Any]


class PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Connect to one validated address while httpcore retains the origin host for TLS."""

    def __init__(self, address: str, backend: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._address = address
        self._backend: _AsyncNetworkBackend = (
            backend if backend is not None else cast(_AsyncNetworkBackend, httpcore.AnyIOBackend())
        )

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        return await self._backend.connect_tcp(
            self._address,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        return await self._backend.connect_unix_socket(
            path, timeout=timeout, socket_options=socket_options
        )

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class PinnedHttpcoreTransport(httpx.AsyncBaseTransport):
    def __init__(
        self, address: str, network_backend: httpcore.AsyncNetworkBackend | None = None
    ) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            network_backend=PinnedNetworkBackend(address, network_backend)
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.AsyncByteStream)
        core_request = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        with map_httpcore_exceptions():
            response = cast(_HttpcoreResponse, await self._pool.handle_async_request(core_request))
        return httpx.Response(
            status_code=response.status,
            headers=response.headers,
            stream=HttpcoreResponseStream(response.stream),
            extensions=response.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


class HttpcoreResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream: _ClosableAsyncByteStream) -> None:
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        with map_httpcore_exceptions():
            async for chunk in self._stream:
                yield chunk

    async def aclose(self) -> None:
        await self._stream.aclose()


class HttpxMediaDownloader:
    def __init__(
        self,
        *,
        max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        timeout: httpx.Timeout | None = None,
        resolver: Resolver | None = None,
        network_backend_factory: NetworkBackendFactory | None = None,
    ) -> None:
        self._max_download_bytes = max_download_bytes
        self._max_redirects = max_redirects
        self._timeout = timeout or httpx.Timeout(20.0, connect=5.0)
        self._resolver = resolver or resolve_public_host
        self._network_backend_factory = network_backend_factory

    async def download(self, source_url: str, media_kind: str) -> DownloadedMedia:
        try:
            async with asyncio.timeout(30 if media_kind == "image" else 120):
                return await self._download(source_url, media_kind)
        except (httpx.HTTPError, TimeoutError) as error:
            raise MediaDownloadError("media_download_failed") from error

    async def _download(self, source_url: str, media_kind: str) -> DownloadedMedia:
        current_url = source_url
        max_bytes = (
            min(self._max_download_bytes, 5 * 1024 * 1024)
            if media_kind == "image"
            else self._max_download_bytes
        )
        for redirect_count in range(self._max_redirects + 1):
            addresses = await validated_addresses(current_url, self._resolver)
            network_backend = (
                self._network_backend_factory(addresses[0])
                if self._network_backend_factory is not None
                else None
            )
            client = httpx.AsyncClient(
                timeout=self._timeout,
                trust_env=False,
                transport=PinnedHttpcoreTransport(addresses[0], network_backend),
            )
            try:
                async with client.stream("GET", current_url, follow_redirects=False) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if location is None or redirect_count == self._max_redirects:
                            raise MediaDownloadPermanentError("unsafe_or_excessive_redirect")
                        current_url = str(response.url.join(location))
                        continue
                    response.raise_for_status()
                    content_type = _content_type(response.headers.get("content-type"), media_kind)
                    content_length = response.headers.get("content-length")
                    if content_length is not None:
                        try:
                            declared_size = int(content_length)
                        except ValueError as error:
                            raise MediaDownloadPermanentError(
                                "media_content_length_invalid"
                            ) from error
                        if declared_size > max_bytes:
                            raise MediaDownloadPermanentError("media_download_too_large")
                    return await _write_bounded(response, content_type, max_bytes)
            finally:
                await client.aclose()
        raise MediaDownloadPermanentError("unsafe_or_excessive_redirect")


async def validate_remote_url(source_url: str, resolver: Resolver | None = None) -> None:
    await validated_addresses(source_url, resolver)


async def validated_addresses(source_url: str, resolver: Resolver | None = None) -> tuple[str, ...]:
    parsed = urlparse(source_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
        raise UnsafeMediaUrlError("unsupported_or_malformed_media_url")
    if parsed.hostname.lower() == "localhost":
        raise UnsafeMediaUrlError("media_host_not_public")
    try:
        literal_ip = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        literal_ip = None
    if literal_ip is not None and not literal_ip.is_global:
        raise UnsafeMediaUrlError("media_host_not_public")
    resolver = resolver or resolve_public_host
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    addresses = await resolver(parsed.hostname, port)
    if not addresses:
        raise UnsafeMediaUrlError("media_host_unresolved")
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError as error:
            raise UnsafeMediaUrlError("media_host_unresolved") from error
        if not ip.is_global:
            raise UnsafeMediaUrlError("media_host_not_public")
    return tuple(sorted(addresses))


async def resolve_public_host(host: str, port: int) -> tuple[str, ...]:
    records = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return tuple(sorted({str(record[4][0]) for record in records}))


async def _write_bounded(
    response: httpx.Response, content_type: str, max_bytes: int
) -> DownloadedMedia:
    total = 0
    digest = sha256()
    path: Path | None = None
    try:
        with NamedTemporaryFile(prefix="creator-media-", delete=False) as temporary:
            path = Path(temporary.name)
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise MediaDownloadPermanentError("media_download_too_large")
                digest.update(chunk)
                temporary.write(chunk)
        assert path is not None
        try:
            media_format(path, content_type)
        except UnsupportedMedia as error:
            raise MediaDownloadPermanentError(str(error)) from None
        return DownloadedMedia(path, content_type, total, digest.hexdigest())
    except BaseException:
        if path is not None:
            path.unlink(missing_ok=True)
        raise


def _content_type(value: str | None, media_kind: str) -> str:
    if value is None:
        raise MediaDownloadPermanentError("media_content_type_missing")
    content_type = value.split(";", 1)[0].strip().lower()
    expected_prefix = f"{media_kind}/"
    if not content_type.startswith(expected_prefix) or len(content_type) > 255:
        raise MediaDownloadPermanentError("media_content_type_invalid")
    return content_type
