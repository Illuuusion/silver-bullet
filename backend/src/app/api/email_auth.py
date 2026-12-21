"""Composition and separate anonymous binding cookie; no JavaScript-readable secret."""

from functools import lru_cache
from typing import Annotated, cast

from fastapi import Depends, HTTPException, Response
from redis.asyncio import Redis

from app.config import Settings, get_settings
from app.identity.email import EmailAuthentication, EmailPolicy
from app.infrastructure.auth_rate_limit import RedisAuthRateLimiter, RedisRateClient
from app.infrastructure.email import CapturingEmailSender, SESEmailSender
from app.infrastructure.email_dispatch import SignInMailDispatcher, TransactionalSignInMailQueue
from app.infrastructure.persistence.identity import SqlAlchemyIdentityUnitOfWork
from app.infrastructure.token_vault import PostgresEncryptedTokenVault


def binding_cookie_name(settings: Settings) -> str:
    return (
        "superapp_binding_dev" if settings.session_dev_cookie_enabled else "__Host-superapp_binding"
    )


def set_binding_cookie(response: Response, binding: str, settings: Settings) -> None:
    response.set_cookie(
        binding_cookie_name(settings),
        binding,
        max_age=settings.auth_challenge_ttl_seconds,
        httponly=True,
        secure=not settings.session_dev_cookie_enabled,
        samesite="lax",
        path="/",
    )


def clear_binding_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        binding_cookie_name(settings),
        httponly=True,
        secure=not settings.session_dev_cookie_enabled,
        samesite="lax",
        path="/",
    )


@lru_cache
def capture_sender() -> CapturingEmailSender:
    return CapturingEmailSender()


@lru_cache
def redis_auth_client() -> Redis:
    return Redis.from_url(  # pyright: ignore[reportUnknownMemberType]
        get_settings().redis_url,
        socket_connect_timeout=2,
        socket_timeout=2,
    )


@lru_cache
def rate_limiter() -> RedisAuthRateLimiter:
    return RedisAuthRateLimiter(cast(RedisRateClient, redis_auth_client()))


async def close_email_auth_resources() -> None:
    if redis_auth_client.cache_info().currsize:
        await redis_auth_client().aclose()
        redis_auth_client.cache_clear()
        rate_limiter.cache_clear()
    if capture_sender.cache_info().currsize:
        capture_sender().messages.clear()
        capture_sender.cache_clear()


def email_sender(settings: Settings) -> CapturingEmailSender | SESEmailSender:
    if settings.mail_adapter == "ses":
        assert settings.email_sender_address and settings.ses_region
        return SESEmailSender(settings.email_sender_address, settings.ses_region)
    return capture_sender()


def email_policy(settings: Settings) -> EmailPolicy:
    return EmailPolicy(
        frozenset(settings.pilot_email_allowlist),
        settings.web_origin or "",
        settings.auth_challenge_ttl_seconds,
        settings.auth_email_start_limit,
        settings.auth_source_start_limit,
        settings.auth_complete_limit,
        settings.auth_rate_window_seconds,
    )


def email_vault(settings: Settings) -> PostgresEncryptedTokenVault:
    if settings.token_vault_master_key is None:
        raise RuntimeError("Email dispatch requires the configured runtime vault key")
    return PostgresEncryptedTokenVault(settings.token_vault_master_key.get_secret_value())


def email_dispatcher(settings: Settings) -> SignInMailDispatcher:
    return SignInMailDispatcher(
        email_sender(settings), email_vault(settings), email_policy(settings)
    )


def get_email_auth(settings: Annotated[Settings, Depends(get_settings)]) -> EmailAuthentication:
    if settings.legal_onboarding_enabled:
        raise HTTPException(404, "Instagram sign-in required")
    uow = SqlAlchemyIdentityUnitOfWork()
    return EmailAuthentication(
        uow,
        TransactionalSignInMailQueue(
            uow, email_vault(settings) if settings.pilot_email_allowlist else None
        ),
        rate_limiter(),
        email_policy(settings),
    )


EmailAuthDependency = Annotated[EmailAuthentication, Depends(get_email_auth)]
