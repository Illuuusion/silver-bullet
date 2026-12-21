"""Mail boundaries, configuration and Redis abuse-control behavior."""

import logging
from typing import cast
from uuid import uuid4

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from app.config import Settings
from app.identity.email import AbuseControlUnavailable, MailUnavailable, SignInMail
from app.identity.security import new_secret
from app.infrastructure.auth_rate_limit import RedisAuthRateLimiter, RedisRateClient
from app.infrastructure.email import SESEmailSender, mail_content
from test_creator_auth import production_settings


@pytest.mark.parametrize(
    "changes",
    [
        {"pilot_email_allowlist": []},
        {"pilot_email_allowlist": ["*@example.com"]},
        {"mail_adapter": "capture"},
        {"email_sender_address": None},
        {"ses_region": None},
        {"token_vault_master_key": None},
        {"token_vault_master_key": "invalid"},
        {"web_origin": "https://user@creator.example"},
        {"web_origin": "https://creator.example?next=https://evil.example"},
        {"web_origin": "https://creator.example:bad"},
    ],
)
def test_production_auth_config_fails_closed(changes: dict[str, object]) -> None:
    config = production_settings()
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **(config.model_dump() | changes))  # pyright: ignore[reportCallIssue]


def test_config_normalizes_allowlist_without_mailbox_equivalence() -> None:
    config = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        pilot_email_allowlist=[" Case+pilot@EXAMPLE.COM "],
        token_vault_master_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
    )  # pyright: ignore[reportCallIssue]
    assert config.pilot_email_allowlist == ["Case+pilot@example.com"]
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="staging", mail_adapter="capture")  # pyright: ignore[reportCallIssue]


@pytest.mark.asyncio
async def test_empty_pilot_allowlist_needs_no_vault_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api import email_auth
    from test_email_auth_integration import Limiter

    monkeypatch.setattr(email_auth, "rate_limiter", Limiter)
    settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
    flow = email_auth.get_email_auth(settings)
    await flow.start("disallowed@example.com", new_secret(), "peer", "en")
    assert not settings.pilot_email_allowlist
    assert isinstance(flow.uow, email_auth.SqlAlchemyIdentityUnitOfWork)
    assert flow.uow.session is None


class SESStub:
    def close(self) -> None:
        pass

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, object]] = []

    def send_email(self, **kwargs: object) -> object:
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return {"MessageId": "accepted"}


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["en", "ru"])
async def test_ses_text_html_content_and_no_secret_logs(
    language: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="app")
    stub = SESStub()
    mail = SignInMail(
        "pilot@example.com",
        "https://creator.example/auth/email/callback?token=" + new_secret(),
        language,
    )
    await SESEmailSender("signin@example.com", "us-east-1", stub).send(mail)
    subject, text, html = mail_content(mail)
    assert "Silver Bullet" in subject and "10" in text
    assert mail.url in text and "href=" in html
    assert "single-use" in text if language == "en" else "одноразовая" in text
    assert stub.calls[0]["Destination"] == {"ToAddresses": [mail.recipient]}
    assert mail.url not in caplog.text and mail.url not in repr(mail)
    assert mail.recipient not in repr(mail)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        EndpointConnectionError(endpoint_url="https://email.example"),
        ClientError({"Error": {"Code": "MessageRejected", "Message": "private-data"}}, "SendEmail"),
        ClientError({"Error": {"Code": "Throttling", "Message": "private-data"}}, "SendEmail"),
    ],
)
async def test_ses_failure_maps_safely(error: Exception, caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(MailUnavailable) as failure:
        await SESEmailSender("signin@example.com", "us-east-1", SESStub(error)).send(
            SignInMail("pilot@example.com", "https://creator.example/?token=private-token")
        )
    assert str(failure.value) == ""
    assert "private-data" not in caplog.text and "private-token" not in caplog.text
    assert "auth_mail_delivery_failed" in caplog.text


class UnavailableRedis:
    async def eval(self, script: str, numkeys: int, *keys_and_args: str) -> int:
        raise RedisConnectionError("private-config")


@pytest.mark.asyncio
async def test_redis_failure_is_closed() -> None:
    with pytest.raises(AbuseControlUnavailable) as failure:
        await RedisAuthRateLimiter(UnavailableRedis()).allow("hashed-key", 3, 600)
    assert str(failure.value) == ""


@pytest.mark.redis_integration
@pytest.mark.asyncio
async def test_real_redis_atomic_limit_and_expiry() -> None:
    import asyncio
    from os import environ

    if environ.get("RUN_REDIS_INTEGRATION") != "1":
        pytest.skip("set RUN_REDIS_INTEGRATION=1")
    client = Redis.from_url("redis://localhost:6379/0")  # pyright: ignore[reportUnknownMemberType]
    key = "test:" + uuid4().hex
    try:
        limiter = RedisAuthRateLimiter(cast(RedisRateClient, client))
        results = await asyncio.gather(*(limiter.allow(key, 3, 1) for _ in range(10)))
        assert sum(results) == 3
        assert await client.ttl("superapp:auth-rate:v1:" + key) in (0, 1)
        await asyncio.sleep(1.1)
        assert await limiter.allow(key, 3, 1)
    finally:
        await client.delete("superapp:auth-rate:v1:" + key)
        await client.aclose()


def test_smoke_is_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.operations.ses_smoke import main

    monkeypatch.delenv("RUN_SES_SMOKE", raising=False)
    with pytest.raises(SystemExit, match="disabled"):
        main()


@pytest.mark.asyncio
async def test_local_capture_is_explicit_loopback_and_absent_from_normal_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from httpx import ASGITransport, AsyncClient

    from app.api.email_auth import capture_sender
    from app.dev import email_capture
    from app.main import app

    assert all(getattr(route, "path", "") != "/__dev/mail" for route in app.routes)
    monkeypatch.setattr(email_capture, "get_settings", production_settings)
    with pytest.raises(RuntimeError, match="explicit loopback"):
        email_capture.create_app()
    config = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        web_origin="http://localhost:3000",
        session_dev_cookie_enabled=True,
    )
    monkeypatch.setattr(email_capture, "get_settings", lambda: config)
    local = email_capture.create_app()
    mail = SignInMail(
        "pilot@example.com", "http://localhost:3000/auth/email/callback?token=" + new_secret()
    )
    capture_sender().messages.clear()
    await capture_sender().send(mail)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=local, client=("127.0.0.1", 123)),
            base_url="http://localhost:8000",
        ) as client:
            response = await client.get("/__dev/mail")
            assert response.status_code == 200 and mail.url in response.text
            assert response.headers["referrer-policy"] == "no-referrer"
            assert response.headers["cache-control"] == "private, no-store"
        async with AsyncClient(
            transport=ASGITransport(app=local, client=("198.51.100.1", 123)),
            base_url="http://localhost:8000",
        ) as client:
            assert (await client.get("/__dev/mail")).status_code == 404
        assert all(getattr(route, "path", "") != "/__dev/mail" for route in app.routes)
    finally:
        capture_sender().messages.clear()


@pytest.mark.asyncio
async def test_redis_downtime_has_uniform_safe_http_response() -> None:
    from httpx import ASGITransport, AsyncClient

    from app.api.email_auth import get_email_auth
    from app.config import get_settings
    from app.identity.email import EmailAuthentication, EmailPolicy
    from app.infrastructure.email_dispatch import TransactionalSignInMailQueue
    from app.infrastructure.persistence.identity import SqlAlchemyIdentityUnitOfWork
    from app.infrastructure.token_vault import PostgresEncryptedTokenVault
    from app.main import app

    class UnavailableLimit:
        async def allow(self, key: str, limit: int, window_seconds: int) -> bool:
            raise AbuseControlUnavailable

    config = production_settings()
    uow = SqlAlchemyIdentityUnitOfWork()
    flow = EmailAuthentication(
        uow,
        TransactionalSignInMailQueue(
            uow, PostgresEncryptedTokenVault("AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        ),
        UnavailableLimit(),
        EmailPolicy(frozenset(["pilot@example.com"]), "https://creator.example"),
    )
    app.dependency_overrides[get_settings] = lambda: config
    app.dependency_overrides[get_email_auth] = lambda: flow
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://creator.example"
        ) as client:
            responses: list[tuple[int, object]] = []
            for email in ("pilot@example.com", "unknown@example.com", "bad"):
                response = await client.post(
                    "/api/v1/auth/email/start",
                    json={"email": email},
                    headers={"Origin": "https://creator.example"},
                )
                responses.append((response.status_code, response.json()))
            assert responses[0] == responses[1] == responses[2] and responses[0][0] == 503
            response = await client.post(
                "/api/v1/auth/email/complete",
                json={"token": new_secret()},
                headers={"Origin": "https://creator.example"},
            )
            assert response.status_code == 503 and "Set-Cookie" not in response.headers
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8000", "[::1]:8000"])
@pytest.mark.parametrize("peer", ["127.0.0.1", "::1"])
async def test_dev_capture_trusted_host(
    host: str, peer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from httpx import ASGITransport, AsyncClient

    from app.dev import email_capture

    config = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        web_origin="http://localhost:3000",
        session_dev_cookie_enabled=True,
    )
    monkeypatch.setattr(email_capture, "get_settings", lambda: config)
    async with AsyncClient(
        transport=ASGITransport(app=email_capture.create_app(), client=(peer, 123)),
        base_url="http://localhost:8000",
    ) as client:
        response = await client.get(
            "/__dev/mail", headers={"Host": host, "X-Forwarded-Host": "attacker.example"}
        )
        assert response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "host",
    [
        "attacker.example",
        "localhost.attacker.example:8000",
        "127.0.0.1.attacker.example:8000",
        "localhost",
        "127.0.0.1",
        "[::1]",
        "localhost:3000",
        "localhost:bad",
        "localhost:8000@attacker.example",
        "localhost:8000/",
        "localhost:8000,attacker.example",
        "[::1",
        "::1:8000",
        " localhost:8000",
        "localhost:08000",
        "",
        "localhost:8000:8000",
    ],
)
async def test_dev_capture_hostile_host(host: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from httpx import ASGITransport, AsyncClient

    from app.dev import email_capture

    config = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        web_origin="http://localhost:3000",
        session_dev_cookie_enabled=True,
    )
    monkeypatch.setattr(email_capture, "get_settings", lambda: config)
    async with AsyncClient(
        transport=ASGITransport(app=email_capture.create_app(), client=("127.0.0.1", 123)),
        base_url="http://localhost:8000",
    ) as client:
        response = await client.get(
            "/__dev/mail", headers={"Host": host, "X-Forwarded-Host": "localhost:8000"}
        )
        assert response.status_code == 404 and "href=" not in response.text


@pytest.mark.asyncio
async def test_dev_capture_configured_port_duplicate_host_and_remote_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from httpx import ASGITransport, AsyncClient

    from app.dev import email_capture

    config = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        web_origin="http://localhost:3000",
        session_dev_cookie_enabled=True,
        dev_mail_capture_port=8080,
    )  # pyright: ignore[reportCallIssue]
    monkeypatch.setattr(email_capture, "get_settings", lambda: config)
    local = email_capture.create_app()
    async with AsyncClient(
        transport=ASGITransport(app=local, client=("127.0.0.1", 123)),
        base_url="http://localhost:8080",
    ) as client:
        assert (await client.get("/__dev/mail")).status_code == 200
        assert (
            await client.get("/__dev/mail", headers={"Host": "localhost:8000"})
        ).status_code == 404
        assert (
            await client.get(
                "/__dev/mail", headers=[("Host", "localhost:8080"), ("Host", "attacker.example")]
            )
        ).status_code == 404
    async with AsyncClient(
        transport=ASGITransport(app=local, client=("198.51.100.1", 123)),
        base_url="http://localhost:8080",
    ) as client:
        assert (
            await client.get("/__dev/mail", headers={"X-Forwarded-For": "127.0.0.1"})
        ).status_code == 404
