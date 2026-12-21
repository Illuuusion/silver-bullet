"""Изоляция cookies и opt-in auth surface, без БД/провайдеров/media."""

from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from starlette.requests import Request

from app.api.read_only import read_only_route
from app.api.session_auth import request_session_secret, session_cookie_name
from app.identity.application import IdentityService
from app.identity.contracts import AuthenticationFailed
from app.identity.security import new_secret, valid_secret
from test_read_only import profile


def test_canary_configuration_is_limited_to_copy() -> None:
    with pytest.raises(ValidationError):
        profile(canary_auth_enabled=True)
    settings = profile(
        canary_auth_enabled=True,
        database_url="postgresql+asyncpg://sb_view_copy:private@db/sb_view_copy",
    )
    assert session_cookie_name(settings) == "__Host-sb_canary_session"
    secret = new_secret()
    cookie = "sbcanary1." + secret
    assert not valid_secret(cookie)  # Даже переименованная cookie не подходит runtime.
    request = Request({"type": "http", "headers": [(b"cookie", (
        session_cookie_name(settings) + "=" + cookie
    ).encode())]})
    assert request_session_secret(request, settings) == secret
    request = Request({"type": "http", "headers": [(b"cookie", (
        "__Host-superapp_session=" + secret
    ).encode())]})
    assert request_session_secret(request, settings) == ""


@pytest.mark.asyncio
async def test_ordinary_runtime_rejects_canary_cookie_before_database() -> None:
    repository = Mock()
    with pytest.raises(AuthenticationFailed):
        await IdentityService(repository).authenticate_session("sbcanary1." + new_secret())
    repository.authenticate.assert_not_called()


@pytest.mark.parametrize("path", ["pilot/redeem", "pilot/login"])
def test_only_explicit_canary_exposes_pilot_proof(path: str) -> None:
    path = "/api/v1/auth/" + path
    assert not read_only_route("POST", path)
    assert read_only_route("POST", path, canary_auth=True)
    assert not read_only_route("GET", path, canary_auth=True)


@pytest.mark.parametrize("path", ["/api/v1/auth/email/start", "/api/v1/workspace/studio/notes"])
def test_canary_does_not_expand_other_commands(path: str) -> None:
    assert not read_only_route("POST", path, canary_auth=True)
