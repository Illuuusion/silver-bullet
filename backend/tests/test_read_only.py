"""Independent capabilities, default-deny routes and fail-closed execution."""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.api.read_only import read_only_route
from app.config import Settings


def profile(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "environment": "real-user-pilot",
        "database_url": "postgresql+asyncpg://synthetic:synthetic@localhost/copy",
        "real_user_pilot_enabled": True,
        "real_user_pilot_rate_key": "x" * 43,
        "read_only_enabled": True,
        "creator_studio_owner_id": uuid4(),
        "web_origin": "https://localhost:18573",
        "llm_provider": "disabled",
        "development_auth_enabled": False,
    }
    return Settings(**{**values, **overrides})  # type: ignore[arg-type]


def test_read_only_needs_no_processing_or_provider_secrets() -> None:
    settings = profile()
    assert not settings.creator_studio_enabled and not settings.creator_processing_enabled
    assert settings.token_vault_master_key is None


@pytest.mark.parametrize(
    "override",
    [
        {"creator_studio_enabled": True},
        {"creator_processing_enabled": True},
        {"real_user_pilot_ingress_enabled": True},
        {"real_user_pilot_role": "worker"},
        {"instagram_integration_mode": "real"},
        {"web_origin": "https://public.example"},
        {"creator_studio_owner_id": None},
        {"instagram_app_secret": "secret"},
    ],
)
def test_incompatible_profile_is_rejected(override: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        profile(**override)


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/auth/pilot/login",
        "/api/v1/auth/pilot/redeem",
        "/api/v1/auth/instagram/complete",
        "/api/v1/social-connections/instagram/start",
        "/api/v1/workspace/studio/notes",
        "/api/v1/workspace/studio/analyze",
        f"/api/v1/workspace/studio/notes/{uuid4()}/generate",
        f"/api/v1/social-accounts/instagram/{uuid4()}/import",
        f"/api/v1/workspace/accounts/{uuid4()}/select",
    ],
)
def test_commands_are_not_read_only_routes(path: str) -> None:
    assert not read_only_route("POST", path)


@pytest.mark.parametrize(
    "path",
    [
        f"/api/v1/workspace/accounts/{uuid4()}/avatar/refresh",
        f"/api/v1/workspace/content/{uuid4()}/video",
        "/api/v1/social-connections/instagram/status",
        "/api/v1/auth/instagram/callback",
        "/docs",
        "/openapi.json",
        "/api/v1/workspace/studio/history/unknown",
    ],
)
def test_unsafe_or_unknown_get_is_closed(path: str) -> None:
    assert not read_only_route("GET", path)


@pytest.mark.parametrize("resource", ["accounts", "content"])
def test_only_exact_image_get_is_open(resource: str) -> None:
    suffix = "avatar" if resource == "accounts" else "thumbnail"
    path = f"/api/v1/workspace/{resource}/{uuid4()}/{suffix}"
    assert read_only_route("GET", path)
    for method in ("POST", "PUT", "PATCH", "DELETE", "HEAD"):
        assert not read_only_route(method, path)
    assert not read_only_route("GET", path + "/refresh")
