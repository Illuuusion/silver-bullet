"""Identity wire security without database or external delivery."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException, Response
from pydantic import ValidationError
from starlette.requests import Request

from app.api.session_auth import (
    clear_session_cookie,
    session_cookie_name,
    set_session_cookie,
    validate_csrf,
    validate_origin,
)
from app.config import Settings
from app.identity.contracts import (
    AuthenticatedCreator,
    AuthenticatedUser,
    IssuedSession,
    OwnedCreator,
    User,
    UserSession,
    UserStatus,
)
from app.identity.security import aware_now, csrf_token, digest, new_secret, normalize_email
from test_creator_auth import production_settings


def settings(**changes: object) -> Settings:
    return Settings(_env_file=None, **changes)  # pyright: ignore[reportCallIssue, reportArgumentType]


def principal() -> tuple[AuthenticatedCreator, str]:
    now, secret, user_id = datetime.now(UTC), new_secret(), uuid4()
    user = User(user_id, UserStatus.ACTIVE, now, now)
    session = UserSession(
        uuid4(),
        user_id,
        digest("session", secret),
        digest("csrf", csrf_token(secret)),
        now,
        now,
        now + timedelta(days=7),
    )
    return AuthenticatedCreator(
        AuthenticatedUser(user, session), OwnedCreator(uuid4(), user_id, "Creator")
    ), secret


def request(headers: list[tuple[str, str]]) -> Request:
    return Request({"type": "http", "headers": [(k.encode(), v.encode()) for k, v in headers]})


def test_email_normalization_is_conservative() -> None:
    assert normalize_email("  Case.Name+alias@EXAMPLE.COM  ") == "Case.Name+alias@example.com"
    assert normalize_email("case.name+alias@example.com") != normalize_email(
        "Case.Name+alias@example.com"
    )
    assert normalize_email("a.b@example.com") != normalize_email("ab@example.com")
    for invalid in ("", "a@@x.com", "a b@x.com", "a@x..com", ".a@x.com", "a@-x.com", "a@é.com"):
        with pytest.raises(ValueError, match="Invalid email identity"):
            normalize_email(invalid)


def test_digest_separation_and_secret_repr() -> None:
    auth, secret = principal()
    token = csrf_token(secret)
    assert len(secret) == 43 and len(token) == 64
    assert (
        len({digest(purpose, secret) for purpose in ("session", "csrf", "challenge", "binding")})
        == 4
    )
    assert secret not in repr(IssuedSession(auth.principal.session, secret))
    assert token != secret and secret not in repr(auth)
    assert auth.principal.session.secret_digest not in repr(auth)
    with pytest.raises(ValueError, match="timezone-aware"):
        aware_now(datetime(2026, 1, 1))


@pytest.mark.parametrize("development", [False, True])
def test_cookie_policy_and_absolute_expiry(development: bool) -> None:
    config = settings(session_dev_cookie_enabled=True) if development else production_settings()
    auth, secret = principal()
    response = Response()
    set_session_cookie(response, IssuedSession(auth.principal.session, secret), config)
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{session_cookie_name(config)}=")
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Path=/" in cookie
    assert "Domain" not in cookie and "expires=" in cookie and "Max-Age" not in cookie
    assert ("Secure" in cookie) is not development
    response = Response()
    clear_session_cookie(response, config)
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert ("Secure" in response.headers["set-cookie"]) is not development


def test_production_never_falls_back_to_dev_cookie() -> None:
    config = production_settings()
    assert session_cookie_name(config) == "__Host-superapp_session"
    with pytest.raises(ValidationError, match="production forbids"):
        Settings(_env_file=None, **(config.model_dump() | {"session_dev_cookie_enabled": True}))  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValidationError, match="development environment"):
        settings(environment="staging", session_dev_cookie_enabled=True)


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [("origin", "https://evil.example")],
        [("origin", "null")],
        [("origin", "https://creator.example"), ("origin", "https://creator.example")],
    ],
)
def test_origin_rejects_missing_foreign_or_duplicate(headers: list[tuple[str, str]]) -> None:
    with pytest.raises(HTTPException) as error:
        validate_origin(request(headers), production_settings())
    assert error.value.status_code == 403


def test_csrf_is_session_bound_and_origin_is_required() -> None:
    auth, secret = principal()
    other, other_secret = principal()
    for headers in (
        [],
        [("x-csrf-token", "0" * 64)],
        [("x-csrf-token", csrf_token(other_secret))],
        [("x-csrf-token", csrf_token(secret)), ("x-csrf-token", csrf_token(secret))],
    ):
        with pytest.raises(HTTPException) as error:
            validate_csrf(request(headers), auth)
        assert error.value.status_code == 403
    good = request([("origin", "https://creator.example"), ("x-csrf-token", csrf_token(secret))])
    validate_origin(good, production_settings())
    validate_csrf(good, auth)
    with pytest.raises(HTTPException):
        validate_csrf(good, other)
