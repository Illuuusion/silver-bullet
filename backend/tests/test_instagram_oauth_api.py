"""Stage 16A browser endpoints use the existing cookie/CSRF boundary."""

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from httpx import Client

from app.api.browser_connections import get_browser_connections, get_browser_persistence
from app.api.session_auth import get_identity_service
from app.config import get_settings
from app.identity.contracts import AuthenticatedCreator, AuthenticationFailed
from app.identity.security import csrf_token
from app.main import app
from app.social.application.browser_connections import BrowserConnectionStatus, ConnectionActor
from app.social.application.connection_dtos import StartedSocialConnection
from app.social.application.errors import OAuthProviderError, OAuthStateError
from test_identity_foundation import principal, settings

BrowserFixture = tuple[Client, "RecordingService", AuthenticatedCreator, str]

ROOT = "/api/v1/social-connections/instagram"


class FakeIdentity:
    def __init__(self, actor: AuthenticatedCreator, secret: str) -> None:
        self.actor, self.secret = actor, secret

    async def authenticate_session(self, secret: str) -> AuthenticatedCreator:
        if secret != self.secret:
            raise AuthenticationFailed
        return self.actor


class RecordingService:
    def __init__(self) -> None:
        self.calls: list[ConnectionActor] = []
        self.failure: Exception | None = None

    async def start(self, actor: ConnectionActor) -> StartedSocialConnection:
        self.calls.append(actor)
        return StartedSocialConnection(
            authorization_url="https://www.instagram.com/oauth/authorize?state=" + "x" * 43,
            state="x" * 43,
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )

    async def complete(
        self, actor: ConnectionActor, *, state: str, code: str
    ) -> BrowserConnectionStatus:
        self.calls.append(actor)
        if self.failure:
            raise self.failure
        return BrowserConnectionStatus(
            provider="instagram", state="connected", username="safe_creator", connection_id=uuid4()
        )

    async def status(self, actor: ConnectionActor, provider: str) -> BrowserConnectionStatus:
        self.calls.append(actor)
        return BrowserConnectionStatus(provider=provider)

    async def disconnect(
        self, actor: ConnectionActor, provider: str, connection_id: object
    ) -> BrowserConnectionStatus:
        self.calls.append(actor)
        return BrowserConnectionStatus(provider=provider, state="disconnected")


@pytest.fixture
def browser(monkeypatch: pytest.MonkeyPatch) -> Generator[BrowserFixture]:
    actor, secret = principal()
    service = RecordingService()

    async def no_connected_accounts(
        session: object, principal: AuthenticatedCreator, requested: object
    ):
        assert principal == actor and requested is None
        return None

    monkeypatch.setattr("app.api.account_scope.resolve_account", no_connected_accounts)
    app.dependency_overrides[get_identity_service] = lambda: FakeIdentity(actor, secret)
    app.dependency_overrides[get_browser_connections] = lambda: service
    app.dependency_overrides[get_browser_persistence] = lambda: service
    app.dependency_overrides[get_settings] = lambda: settings(
        session_dev_cookie_enabled=True, web_origin="http://localhost:3000"
    )
    try:
        with TestClient(app) as client:
            yield cast(Client, client), service, actor, secret
    finally:
        app.dependency_overrides.clear()


def good_headers(secret: str) -> dict[str, str]:
    return {"Origin": "http://localhost:3000", "X-CSRF-Token": csrf_token(secret)}


def test_all_endpoints_reject_missing_cookie_even_with_operator_credentials(
    browser: BrowserFixture,
) -> None:
    client, service, _, _ = browser
    for method, path in [
        ("POST", "/start"),
        ("POST", "/complete"),
        ("GET", "/status"),
        ("POST", f"/{uuid4()}/disconnect"),
    ]:
        response = client.request(
            method,
            ROOT + path,
            headers={"Authorization": "Bearer ignored"},
            json={"state": "x" * 43, "code": "code"} if path == "/complete" else None,
        )
        assert response.status_code == 401
    assert not service.calls


@pytest.mark.parametrize("bad", ["missing_origin", "foreign_origin", "missing_csrf", "wrong_csrf"])
def test_every_mutation_validates_origin_and_csrf(browser: BrowserFixture, bad: str) -> None:
    client, service, _, secret = browser
    client.cookies.set("superapp_session_dev", secret)
    headers = good_headers(secret)
    if bad == "missing_origin":
        headers.pop("Origin")
    if bad == "foreign_origin":
        headers["Origin"] = "http://evil.test"
    if bad == "missing_csrf":
        headers.pop("X-CSRF-Token")
    if bad == "wrong_csrf":
        headers["X-CSRF-Token"] = "0" * 64
    for path in ["/start", "/complete", f"/{uuid4()}/disconnect", "/mock/consent"]:
        body = {"state": "x" * 43, "code": "code"} if path == "/complete" else {"state": "x" * 43}
        assert client.post(ROOT + path, headers=headers, json=body).status_code == 403
    assert not service.calls


def test_start_uses_owned_actor_and_returns_only_safe_metadata(browser: BrowserFixture) -> None:
    client, service, actor, secret = browser
    client.cookies.set("superapp_session_dev", secret)
    response = client.post(
        ROOT + "/start",
        headers=good_headers(secret)
        | {
            "X-Development-Creator-Id": str(uuid4()),
            "X-Creator-Id": str(uuid4()),
        },
    )
    assert response.status_code == 200
    assert set(response.json()) == {"authorization_url", "provider", "expires_at"}
    assert service.calls == [
        ConnectionActor(
            user_id=actor.principal.user.id,
            session_id=actor.principal.session.id,
            creator_id=actor.creator.id,
        )
    ]
    assert "secret" not in response.text and secret not in response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert (
        client.post(
            ROOT + "/start", headers=good_headers(secret), json={"creator_id": str(uuid4())}
        ).status_code
        == 400
    )


def test_completion_is_explicit_and_safe_and_status_is_read_only(browser: BrowserFixture) -> None:
    client, service, _, secret = browser
    client.cookies.set("superapp_session_dev", secret)
    assert (
        client.get(
            ROOT + "/callback", params={"code": "secret-code", "state": "x" * 43}
        ).status_code
        == 404
    )
    assert not service.calls
    response = client.post(
        ROOT + "/complete",
        headers=good_headers(secret),
        json={"state": "x" * 43, "code": "secret-code"},
    )
    assert response.status_code == 200 and response.json()["state"] == "connected"
    for forbidden in ("access_token", "secret_ref", "secret-code", secret):
        assert forbidden not in response.text
    for _ in range(2):
        response = client.get(ROOT + "/status")
        assert response.status_code == 200 and response.json()["state"] == "not_connected"
    response = client.post(ROOT + f"/{uuid4()}/disconnect", headers=good_headers(secret))
    assert response.status_code == 200 and response.json()["state"] == "disconnected"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"state": "x" * 43},
        {"state": "bad", "code": "secret-code"},
        {"state": "x" * 43, "code": "secret-code", "creator_id": "foreign"},
        {"state": "x" * 43, "code": "x" * 2049},
        {"state": "x" * 43, "error": "provider-private-error"},
    ],
)
def test_malformed_or_provider_error_callback_never_echoes_inputs(
    browser: BrowserFixture, body: object
) -> None:
    client, service, _, secret = browser
    client.cookies.set("superapp_session_dev", secret)
    response = client.post(ROOT + "/complete", headers=good_headers(secret), json=body)
    assert response.status_code == 400
    assert "secret-code" not in response.text and "provider-private-error" not in response.text
    assert not service.calls


def test_provider_and_state_errors_are_safe(browser: BrowserFixture) -> None:
    client, service, _, secret = browser
    client.cookies.set("superapp_session_dev", secret)
    for failure, expected in [
        (OAuthStateError("private"), 400),
        (OAuthProviderError("timeout"), 502),
    ]:
        service.failure = failure
        response = client.post(
            ROOT + "/complete",
            headers=good_headers(secret),
            json={"state": "x" * 43, "code": "secret-code"},
        )
        assert response.status_code == expected and "secret-code" not in response.text
    response = client.post(
        ROOT + "/complete",
        headers=good_headers(secret),
        content='{"state":"x","state":"y","code":"private"}',
    )
    assert response.status_code == 400 and "private" not in response.text
    response = client.post(ROOT + "/complete", headers=good_headers(secret), content="x" * 4097)
    assert response.status_code == 413
