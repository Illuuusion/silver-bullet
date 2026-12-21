import inspect
import ssl
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile

import httpcore
import httpx
import pytest

from app.infrastructure import media_downloader
from app.infrastructure.media_downloader import (
    HttpxMediaDownloader,
    MediaDownloadError,
    PinnedHttpcoreTransport,
    PinnedNetworkBackend,
    SocketOption,
    UnsafeMediaUrlError,
    validate_remote_url,
)


async def public_resolver(host: str, port: int) -> tuple[str, ...]:
    return ("8.8.8.8",)


def http_response(status: int, headers: dict[str, str], content: bytes = b"") -> bytes:
    header_lines = "\r\n".join(f"{name}: {value}" for name, value in headers.items())
    return f"HTTP/1.1 {status} OK\r\n{header_lines}\r\n\r\n".encode() + content


class RecordingStream(httpcore.AsyncNetworkStream):
    def __init__(
        self,
        response: bytes,
        tls_error: Exception | None = None,
        read_error: Exception | None = None,
    ) -> None:
        self._chunks = [response]
        self._tls_error = tls_error
        self._read_error = read_error
        self.writes: list[bytes] = []
        self.ssl_context: ssl.SSLContext | None = None
        self.server_hostname: str | None = None
        self.closed = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self._chunks:
            return self._chunks.pop(0)
        if self._read_error is not None:
            error, self._read_error = self._read_error, None
            raise error
        return b""

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.writes.append(buffer)

    async def aclose(self) -> None:
        self.closed = True

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if self._tls_error is not None:
            raise self._tls_error
        self.ssl_context, self.server_hostname = ssl_context, server_hostname
        return self


class RecordingBackend(httpcore.AsyncNetworkBackend):
    def __init__(
        self,
        response: bytes,
        tls_error: Exception | None = None,
        read_error: Exception | None = None,
    ) -> None:
        self.stream = RecordingStream(response, tls_error, read_error)
        self.tcp_calls: list[tuple[str, int]] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.tcp_calls.append((host, port))
        return self.stream


class FailingBackend(RecordingBackend):
    def __init__(self, error: Exception) -> None:
        super().__init__(b"")
        self._error = error

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SocketOption] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise self._error


def backend_factory(
    responses: list[bytes], backends: list[RecordingBackend]
) -> Callable[[str], httpcore.AsyncNetworkBackend]:
    def factory(address: str) -> httpcore.AsyncNetworkBackend:
        backend = RecordingBackend(responses.pop(0))
        backends.append(backend)
        return backend

    return factory


@pytest.mark.asyncio
async def test_pinned_backend_connects_to_validated_address_without_a_second_dns_lookup() -> None:
    backend = RecordingBackend(http_response(200, {"Content-Length": "0"}))
    await PinnedNetworkBackend("8.8.8.8", backend).connect_tcp("media.example.com", 443)
    assert backend.tcp_calls == [("8.8.8.8", 443)]


@pytest.mark.asyncio
async def test_pinned_transport_keeps_tls_identity_and_host_header_on_original_hostname() -> None:
    backend = RecordingBackend(http_response(200, {"Content-Length": "0"}))
    client = httpx.AsyncClient(transport=PinnedHttpcoreTransport("8.8.8.8", backend))
    try:
        response = await client.get("https://media.example.com/video.mp4")
    finally:
        await client.aclose()
    request_bytes = b"".join(backend.stream.writes)
    assert response.status_code == 200
    assert backend.tcp_calls == [("8.8.8.8", 443)]
    assert backend.stream.server_hostname == "media.example.com"
    assert backend.stream.ssl_context is not None
    assert backend.stream.ssl_context.check_hostname is True
    assert backend.stream.ssl_context.verify_mode == ssl.CERT_REQUIRED
    assert b"Host: media.example.com\r\n" in request_bytes
    assert backend.stream.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("core_error", "httpx_error"),
    [
        (httpcore.ConnectError("failed"), httpx.ConnectError),
        (httpcore.ConnectTimeout("slow"), httpx.ConnectTimeout),
    ],
)
async def test_pinned_transport_maps_httpcore_connection_errors(
    core_error: Exception, httpx_error: type[httpx.HTTPError]
) -> None:
    client = httpx.AsyncClient(
        transport=PinnedHttpcoreTransport("8.8.8.8", FailingBackend(core_error))
    )
    try:
        with pytest.raises(httpx_error):
            await client.get("https://media.example.com/video.mp4")
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_pinned_transport_maps_tls_error_to_httpx_error() -> None:
    backend = RecordingBackend(
        http_response(200, {"Content-Length": "0"}), httpcore.ConnectError("tls")
    )
    client = httpx.AsyncClient(transport=PinnedHttpcoreTransport("8.8.8.8", backend))
    try:
        with pytest.raises(httpx.ConnectError):
            await client.get("https://media.example.com/video.mp4")
    finally:
        await client.aclose()


def test_downloader_does_not_accept_an_arbitrary_httpx_client() -> None:
    assert "client" not in inspect.signature(HttpxMediaDownloader).parameters


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("core_error", "httpx_error"),
    [
        (httpcore.ReadError("read failed"), httpx.ReadError),
        (httpcore.ReadTimeout("slow"), httpx.ReadTimeout),
    ],
)
async def test_downloader_maps_stream_failures_and_cleans_up(
    core_error: Exception,
    httpx_error: type[httpx.HTTPError],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = RecordingBackend(
        http_response(200, {"Content-Type": "video/mp4", "Content-Length": "4"}),
        read_error=core_error,
    )
    monkeypatch.setattr(
        media_downloader, "NamedTemporaryFile", partial(NamedTemporaryFile, dir=tmp_path)
    )

    def factory(address: str) -> httpcore.AsyncNetworkBackend:
        return backend

    with pytest.raises(MediaDownloadError, match="media_download_failed") as error:
        await HttpxMediaDownloader(
            resolver=public_resolver, network_backend_factory=factory
        ).download("https://media.example.com/video", "video")

    assert isinstance(error.value.__cause__, httpx_error)
    assert backend.stream.closed is True
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_downloader_rebinding_uses_validated_ip_through_production_transport() -> None:
    resolver_calls = 0
    backends: list[RecordingBackend] = []

    async def rebinding_resolver(host: str, port: int) -> tuple[str, ...]:
        nonlocal resolver_calls
        resolver_calls += 1
        return ("8.8.8.8",) if resolver_calls == 1 else ("10.0.0.8",)

    result = await HttpxMediaDownloader(
        resolver=rebinding_resolver,
        network_backend_factory=backend_factory(
            [
                http_response(
                    200,
                    {"Content-Type": "video/mp4", "Content-Length": "24"},
                    b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp42",
                )
            ],
            backends,
        ),
    ).download("https://media.example.com/video", "video")
    try:
        assert resolver_calls == 1
        assert backends[0].tcp_calls == [("8.8.8.8", 443)]
    finally:
        result.path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_downloader_pins_public_ipv6_and_preserves_tls_and_host() -> None:
    backends: list[RecordingBackend] = []

    async def ipv6_resolver(host: str, port: int) -> tuple[str, ...]:
        return ("2001:4860:4860::8888",)

    result = await HttpxMediaDownloader(
        resolver=ipv6_resolver,
        network_backend_factory=backend_factory(
            [
                http_response(
                    200,
                    {"Content-Type": "video/mp4", "Content-Length": "24"},
                    b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp42",
                )
            ],
            backends,
        ),
    ).download("https://media.example.com/video", "video")
    try:
        backend = backends[0]
        assert backend.tcp_calls == [("2001:4860:4860::8888", 443)]
        assert backend.stream.server_hostname == "media.example.com"
        assert b"Host: media.example.com\r\n" in b"".join(backend.stream.writes)
    finally:
        result.path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_downloader_maps_transport_failure_to_media_download_error() -> None:
    def factory(address: str) -> httpcore.AsyncNetworkBackend:
        return FailingBackend(httpcore.ConnectError("failed"))

    with pytest.raises(MediaDownloadError, match="media_download_failed"):
        await HttpxMediaDownloader(
            resolver=public_resolver, network_backend_factory=factory
        ).download("https://media.example.com/video", "video")


@pytest.mark.asyncio
async def test_downloader_repins_every_redirect_target() -> None:
    resolved: list[str] = []
    backends: list[RecordingBackend] = []

    async def resolver(host: str, port: int) -> tuple[str, ...]:
        resolved.append(host)
        return {"origin.example": ("8.8.8.8",), "cdn.example": ("1.1.1.1",)}[host]

    result = await HttpxMediaDownloader(
        resolver=resolver,
        network_backend_factory=backend_factory(
            [
                http_response(
                    302, {"Location": "https://cdn.example/media", "Content-Length": "0"}
                ),
                http_response(
                    200,
                    {"Content-Type": "video/mp4", "Content-Length": "24"},
                    b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp42",
                ),
            ],
            backends,
        ),
    ).download("https://origin.example/start", "video")
    try:
        assert resolved == ["origin.example", "cdn.example"]
        assert [backend.tcp_calls for backend in backends] == [
            [("8.8.8.8", 443)],
            [("1.1.1.1", 443)],
        ]
    finally:
        result.path.unlink(missing_ok=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/video.mp4",
        "http://localhost/video",
        "http://127.0.0.1/video",
        "http://192.168.1.1/video",
        "http://169.254.1.1/video",
        "http://[::1]/video",
        "http://[fc00::1]/video",
        "http://[fe80::1]/video",
    ],
)
async def test_downloader_rejects_non_public_urls(url: str) -> None:
    with pytest.raises(UnsafeMediaUrlError):
        await validate_remote_url(url, public_resolver)


@pytest.mark.asyncio
async def test_downloader_rejects_any_private_answer_in_mixed_dns_results() -> None:
    async def mixed_resolver(host: str, port: int) -> tuple[str, ...]:
        return ("8.8.8.8", "10.0.0.8")

    with pytest.raises(UnsafeMediaUrlError):
        await validate_remote_url("https://cdn.example/video", mixed_resolver)


@pytest.mark.asyncio
async def test_downloader_rejects_redirect_to_private_destination() -> None:
    backends: list[RecordingBackend] = []

    async def resolver(host: str, port: int) -> tuple[str, ...]:
        return ("8.8.8.8",)

    with pytest.raises(UnsafeMediaUrlError):
        await HttpxMediaDownloader(
            resolver=resolver,
            network_backend_factory=backend_factory(
                [http_response(302, {"Location": "http://127.0.0.1/media", "Content-Length": "0"})],
                backends,
            ),
        ).download("https://cdn.example/media", "video")


@pytest.mark.asyncio
async def test_downloader_rejects_redirect_loop_at_limit() -> None:
    backends: list[RecordingBackend] = []
    with pytest.raises(MediaDownloadError, match="unsafe_or_excessive_redirect"):
        await HttpxMediaDownloader(
            resolver=public_resolver,
            max_redirects=1,
            network_backend_factory=backend_factory(
                [
                    http_response(302, {"Location": "/again", "Content-Length": "0"}),
                    http_response(302, {"Location": "/again", "Content-Length": "0"}),
                ],
                backends,
            ),
        ).download("https://cdn.example/media", "video")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Type": "image/jpeg", "Content-Length": "1"},
        {"Content-Type": "video/mp4", "Content-Length": "6"},
    ],
)
async def test_downloader_rejects_invalid_mime_or_oversized_length(headers: dict[str, str]) -> None:
    backends: list[RecordingBackend] = []
    with pytest.raises(MediaDownloadError):
        await HttpxMediaDownloader(
            resolver=public_resolver,
            max_download_bytes=5,
            network_backend_factory=backend_factory(
                [http_response(200, headers, b"123456")], backends
            ),
        ).download("https://cdn.example/media", "video")


@pytest.mark.asyncio
async def test_downloader_cleans_up_temp_file_after_streamed_overflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    backends: list[RecordingBackend] = []
    monkeypatch.setattr(
        media_downloader, "NamedTemporaryFile", partial(NamedTemporaryFile, dir=tmp_path)
    )
    with pytest.raises(MediaDownloadError, match="too_large"):
        await HttpxMediaDownloader(
            resolver=public_resolver,
            max_download_bytes=5,
            network_backend_factory=backend_factory(
                [http_response(200, {"Content-Type": "video/mp4"}, b"123456")], backends
            ),
        ).download("https://cdn.example/media", "video")
    assert list(tmp_path.iterdir()) == []
