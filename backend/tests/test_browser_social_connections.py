"""Security of the provider-neutral browser authorization orchestration."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.infrastructure.oauth_local import InMemoryOAuthStateStore
from app.infrastructure.platforms.instagram.mock_connection import MockInstagramConnectionProvider
from app.social.application.account_discovery_dtos import DiscoveredProviderAccount
from app.social.application.browser_connections import (
    BrowserConnectionStatus,
    BrowserSocialConnections,
    ConnectionActor,
)
from app.social.application.connection_dtos import AuthorizationResult, OAuthState
from app.social.application.connections import StartSocialConnection
from app.social.application.errors import OAuthProviderError, OAuthStateError


class RecordingPersistence:
    def __init__(self) -> None:
        self.writes = 0

    async def status(self, actor: ConnectionActor, provider: str) -> BrowserConnectionStatus:
        return BrowserConnectionStatus(provider=provider)

    async def authorize(
        self,
        actor: ConnectionActor,
        provider: str,
        result: AuthorizationResult,
        account: DiscoveredProviderAccount,
        *,
        expected_connection_id: object,
        expected_generation: int,
        basic_scope: str,
        insights_scope: str,
        operation_hash: str | None = None,
    ) -> BrowserConnectionStatus:
        self.writes += 1
        return BrowserConnectionStatus(provider=provider, state="connected")

    async def disconnect(
        self,
        actor: ConnectionActor,
        provider: str,
        connection_id: object,
    ) -> BrowserConnectionStatus:
        raise AssertionError("unused")


class ControlledProvider(MockInstagramConnectionProvider):
    missing_basic = False
    mismatch = False
    exchanges = 0

    async def exchange_code(
        self, authorization_code: str, redirect_uri: str
    ) -> AuthorizationResult:
        self.exchanges += 1
        result = await super().exchange_code(authorization_code, redirect_uri)
        return (
            replace(result, tokens=replace(result.tokens, granted_scopes=()))
            if self.missing_basic
            else result
        )

    async def discover_account(self, access_token: str) -> DiscoveredProviderAccount:
        account = await super().discover_account(access_token)
        return replace(account, identity=None) if self.mismatch else account


def setup(ttl: timedelta = timedelta(minutes=5)):
    states, persistence = InMemoryOAuthStateStore(), RecordingPersistence()
    provider = ControlledProvider("https://app.test", "test-subject")
    service = BrowserSocialConnections(
        StartSocialConnection(provider, states, state_ttl=ttl),
        provider,
        provider,
        states,
        persistence,
        redirect_uri="https://app.test/connect/instagram/callback",
        basic_scope="instagram_business_basic",
        insights_scope="instagram_business_manage_insights",
    )
    actor = ConnectionActor(user_id=uuid4(), session_id=uuid4(), creator_id=uuid4())
    return service, actor, provider, persistence, states


@pytest.mark.parametrize("field", ["user_id", "session_id", "creator_id"])
def test_state_is_bound_to_every_principal_dimension(field: str) -> None:
    async def scenario() -> None:
        service, actor, provider, persistence, _ = setup()
        started = await service.start(actor)
        other = replace(actor, **{field: uuid4()})
        with pytest.raises(OAuthStateError):
            await service.complete(other, state=started.state, code="code")
        assert provider.exchanges == persistence.writes == 0
        with pytest.raises(OAuthStateError):
            await service.complete(actor, state=started.state, code="code")

    asyncio.run(scenario())


def test_state_expiry_precedes_provider_exchange() -> None:
    async def scenario() -> None:
        service, actor, provider, persistence, _ = setup(timedelta(seconds=-1))
        started = await service.start(actor)
        with pytest.raises(OAuthStateError):
            await service.complete(actor, state=started.state, code="code")
        assert provider.exchanges == persistence.writes == 0

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "field,value",
    [
        ("provider", "foreign"),
        ("purpose", "legacy"),
        ("redirect_uri", "https://evil.test/callback"),
    ],
)
def test_state_contract_cannot_be_substituted(field: str, value: str) -> None:
    async def scenario() -> None:
        service, actor, provider, persistence, states = setup()
        started = await service.start(actor)
        original = await states.consume(started.state, now=datetime.now(UTC))
        assert original is not None
        altered = replace(original, **{field: value})
        assert isinstance(altered, OAuthState)
        await states.create(altered)
        with pytest.raises(OAuthStateError):
            await service.complete(actor, state=started.state, code="code")
        assert provider.exchanges == persistence.writes == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["missing_basic", "mismatch"])
def test_permissions_and_identity_are_verified_before_storage(failure: str) -> None:
    async def scenario() -> None:
        from urllib.parse import parse_qs, urlsplit

        service, actor, provider, persistence, _ = setup()
        setattr(provider, failure, True)
        started = await service.start(actor)
        code = parse_qs(urlsplit(provider.consent(started.state)).query)["code"][0]
        with pytest.raises(OAuthProviderError):
            await service.complete(actor, state=started.state, code=code)
        assert persistence.writes == 0

    asyncio.run(scenario())


def test_concurrent_completion_has_one_winner_and_no_code_reuse() -> None:
    async def scenario() -> None:
        from urllib.parse import parse_qs, urlsplit

        service, actor, provider, persistence, _ = setup()
        started = await service.start(actor)
        code = parse_qs(urlsplit(provider.consent(started.state)).query)["code"][0]
        results = await asyncio.gather(
            *(service.complete(actor, state=started.state, code=code) for _ in range(3)),
            return_exceptions=True,
        )
        assert sum(isinstance(item, BrowserConnectionStatus) for item in results) == 1
        assert sum(isinstance(item, OAuthStateError) for item in results) == 2
        assert persistence.writes == provider.exchanges == 1
        second = await service.start(actor)
        with pytest.raises(OAuthProviderError):
            await service.complete(actor, state=second.state, code=code)
        assert persistence.writes == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("dimension", ["subject", "issuer", "resource", "missing_identity"])
def test_discovery_must_match_each_authorized_identity_dimension(
    dimension: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        from urllib.parse import parse_qs, urlsplit

        service, actor, provider, persistence, _ = setup()
        discovery = provider.discover_account

        async def substituted(token: str) -> DiscoveredProviderAccount:
            account = await discovery(token)
            assert account.identity is not None
            if dimension == "subject":
                return replace(account, identity=replace(account.identity, subject_id="foreign"))
            if dimension == "issuer":
                return replace(account, identity=replace(account.identity, issuer="foreign-app"))
            if dimension == "resource":
                return replace(account, provider_account_id="foreign-account")
            return replace(account, identity=None)

        monkeypatch.setattr(provider, "discover_account", substituted)
        started = await service.start(actor)
        code = parse_qs(urlsplit(provider.consent(started.state)).query)["code"][0]
        with pytest.raises(OAuthProviderError, match="identity_mismatch"):
            await service.complete(actor, state=started.state, code=code)
        assert persistence.writes == 0

    asyncio.run(scenario())
