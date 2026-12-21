"""Redis implementation for short-lived, single-use OAuth authorization state."""

import json
import math
from datetime import datetime
from typing import cast
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.social.application.connection_dtos import OAuthState
from app.social.application.errors import OAuthStateStoreUnavailableError


class RedisOAuthStateStore:
    """Stores no tokens; GETDEL makes callback state consumption atomic."""

    def __init__(
        self, client: Redis, *, key_prefix: str = "creator-strategist:oauth-state:"
    ) -> None:
        self._client = client
        self._key_prefix = key_prefix

    async def create(self, state: OAuthState) -> None:
        ttl_seconds = math.ceil(
            (state.expires_at - datetime.now(state.expires_at.tzinfo)).total_seconds()
        )
        if ttl_seconds <= 0:
            raise ValueError("OAuth state must expire in the future")
        payload = json.dumps(
            {
                "provider": state.provider,
                "creator_id": str(state.creator_id),
                "redirect_uri": state.redirect_uri,
                "expires_at": state.expires_at.isoformat(),
                "user_id": str(state.user_id) if state.user_id else None,
                "session_id": str(state.session_id) if state.session_id else None,
                "purpose": state.purpose,
                "connection_id": str(state.connection_id) if state.connection_id else None,
                "authorization_generation": state.authorization_generation,
                "browser_binding_digest": state.browser_binding_digest,
            },
            separators=(",", ":"),
        )
        try:
            await self._client.set(self._key(state.value), payload, ex=ttl_seconds)
        except RedisError as error:
            raise OAuthStateStoreUnavailableError("OAuth state storage is unavailable") from error

    async def consume(self, value: str, *, now: datetime) -> OAuthState | None:
        try:
            payload = await self._client.getdel(self._key(value))
        except RedisError as error:
            raise OAuthStateStoreUnavailableError("OAuth state storage is unavailable") from error
        if payload is None:
            return None
        try:
            decoded_value = json.loads(payload)
            if not isinstance(decoded_value, dict):
                return None
            decoded = cast(dict[str, object], decoded_value)
            state = OAuthState(
                value=value,
                provider=_required_string(decoded, "provider"),
                creator_id=_uuid(decoded, "creator_id"),
                redirect_uri=_required_string(decoded, "redirect_uri"),
                expires_at=datetime.fromisoformat(_required_string(decoded, "expires_at")),
                user_id=_optional_uuid(decoded, "user_id"),
                session_id=_optional_uuid(decoded, "session_id"),
                purpose=_required_string(decoded, "purpose"),
                connection_id=_optional_uuid(decoded, "connection_id"),
                authorization_generation=_generation(decoded),
                browser_binding_digest=(
                    _required_string(decoded, "browser_binding_digest")
                    if decoded.get("browser_binding_digest") is not None
                    else None
                ),
            )
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if state.expires_at.tzinfo is None or state.expires_at <= now:
            return None
        return state

    async def close(self) -> None:
        await self._client.aclose()

    def _key(self, value: str) -> str:
        return f"{self._key_prefix}{value}"


def _required_string(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise ValueError(f"Missing {key}")
    return value


def _uuid(payload: dict[str, object], key: str) -> UUID:
    return UUID(_required_string(payload, key))


def _optional_uuid(payload: dict[str, object], key: str) -> UUID | None:
    return _uuid(payload, key) if payload.get(key) is not None else None


def _generation(payload: dict[str, object]) -> int:
    value = payload.get("authorization_generation")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("Invalid generation")
    return value
