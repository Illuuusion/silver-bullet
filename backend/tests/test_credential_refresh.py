"""Synthetic provider and exact provider-age versus proactive-policy contracts."""

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.infrastructure.platforms.instagram.credential_upgrade import (
    InstagramCredentialUpgradeProvider,
)
from app.infrastructure.platforms.instagram.oauth import (
    HttpxInstagramHttpClient,
    InstagramOAuthAdapterError,
)
from app.social.application.credential_lifecycle import (
    CredentialKind,
    CredentialLifetime,
    CredentialRefreshPolicy,
)
from test_instagram_oauth_adapter import FakeInstagramHttpClient
from test_production_credential_upgrade import config


def test_exact_age_and_schedule() -> None:
    issued = datetime(2026, 1, 1, tzinfo=UTC)
    lifetime = CredentialLifetime(
        kind=CredentialKind.LONG_LIVED, issued_at=issued, expires_at=issued + timedelta(days=60)
    )
    policy = CredentialRefreshPolicy(minimum_age=timedelta(hours=24))
    assert not policy.provider_eligible(
        lifetime, now=issued + timedelta(hours=24) - timedelta(microseconds=1)
    )
    assert policy.provider_eligible(lifetime, now=issued + timedelta(hours=24))
    assert not policy.provider_eligible(lifetime, now=lifetime.expires_at)
    assert policy.plan(lifetime, now=issued).next_attempt_at == issued + timedelta(days=45)
    failure = issued + timedelta(days=45)
    assert policy.plan(
        lifetime, now=failure, last_failure_at=failure
    ).next_attempt_at == failure + timedelta(hours=6)


@pytest.mark.asyncio
@pytest.mark.parametrize("same", [True, False])
async def test_refresh_accepts_opaque_same_or_different_token(same: bool) -> None:
    old = "synthetic-input"
    http = FakeInstagramHttpClient(
        [
            {
                "access_token": old if same else "synthetic-output",
                "token_type": "bearer",
                "expires_in": 60 * 86400 + 17,
            }
        ]
    )
    provider = InstagramCredentialUpgradeProvider(config(), http)
    result = await provider.refresh(old, issuer=config().app_id)
    assert result.expires_in == 60 * 86400 + 17
    assert bool(result.access_token == old) == same
    assert "synthetic" not in repr(result)
    assert len(http.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("expires_in", True),
        ("expires_in", "5184000"),
        ("expires_in", 0),
        ("expires_in", 58 * 86400),
        ("expires_in", 62 * 86400),
        ("token_type", "invalid"),
        ("token_type", None),
        ("access_token", " "),
    ],
)
async def test_malformed_refresh(field: str, value: object) -> None:
    response: dict[str, object] = {
        "access_token": "synthetic-output",
        "token_type": "bearer",
        "expires_in": 60 * 86400,
    }
    response[field] = value
    provider = InstagramCredentialUpgradeProvider(config(), FakeInstagramHttpClient([response]))
    with pytest.raises(InstagramOAuthAdapterError, match="malformed_response"):
        await provider.refresh("synthetic-input", issuer=config().app_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 400, 500])
async def test_url_and_response_never_logged(caplog: pytest.LogCaptureFixture, status: int) -> None:
    marker = "synthetic-private-canary"
    client = HttpxInstagramHttpClient(
        timeout_seconds=1,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                status,
                json={"access_token": marker, "token_type": "bearer", "expires_in": 60 * 86400},
            )
        ),
    )
    provider = InstagramCredentialUpgradeProvider(replace(config(), app_id="synthetic-app"), client)
    with caplog.at_level(logging.DEBUG):
        try:
            await provider.refresh(marker, issuer="synthetic-app")
        except InstagramOAuthAdapterError as error:
            assert marker not in str(error)
            assert error.__cause__ is None
    assert marker not in caplog.text and "refresh_access_token?" not in caplog.text


@pytest.mark.asyncio
async def test_httpcore_child_logging_and_timeout_are_sanitized(caplog: pytest.LogCaptureFixture):
    marker = "synthetic-private-query-canary"
    child = logging.getLogger("httpcore.connection")
    child.disabled = False
    child.setLevel(logging.DEBUG)
    logging.getLogger("httpx").disabled = False
    logging.getLogger("httpx").setLevel(logging.DEBUG)

    def timeout(request: httpx.Request) -> httpx.Response:
        child.debug("request %s", request.url)
        logging.getLogger("httpx").debug("request %s", request.url)
        raise httpx.ReadTimeout(str(request.url), request=request)

    client = HttpxInstagramHttpClient(timeout_seconds=1, transport=httpx.MockTransport(timeout))
    with caplog.at_level(logging.DEBUG), pytest.raises(InstagramOAuthAdapterError) as captured:
        await client.request_json(
            "GET",
            "https://graph.instagram.com/refresh_access_token",
            params={"access_token": marker},
        )
    assert str(captured.value) == "OAuth provider failure: timeout"
    assert marker not in caplog.text and marker not in str(captured.value)
    assert captured.value.__cause__ is None and captured.value.__suppress_context__


@pytest.mark.asyncio
async def test_workflow_uses_persisted_retry_delay(monkeypatch: pytest.MonkeyPatch):
    from uuid import uuid4

    from temporalio import workflow

    from app.workflows.credential_refresh import (
        CredentialRefreshInput,
        CredentialRefreshResult,
        CredentialRefreshWorkflow,
    )

    delays: list[timedelta] = []
    outcomes = iter(
        [
            CredentialRefreshResult("maintenance_retry", 6 * 3600),
            CredentialRefreshResult("refreshed"),
        ]
    )

    async def execute(*args: object, **kwargs: object):
        return next(outcomes)

    async def sleep(delay: timedelta):
        delays.append(delay)

    monkeypatch.setattr(workflow, "execute_activity", execute)
    monkeypatch.setattr(workflow, "sleep", sleep)
    data = CredentialRefreshInput(connection_id=uuid4(), owner_id=uuid4(), generation=1)
    assert await CredentialRefreshWorkflow().run(data) == "refreshed"
    assert delays == [timedelta(hours=6)]
