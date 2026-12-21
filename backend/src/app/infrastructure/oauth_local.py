"""Non-production implementations for local development and tests only.

Production OAuth state belongs in Redis with its native TTL. Production token storage
must use a managed secret store or KMS-backed envelope encryption.
"""

from datetime import datetime
from uuid import uuid4

from app.social.application.connection_dtos import OAuthState


class InMemoryOAuthStateStore:
    def __init__(self) -> None:
        self._states: dict[str, OAuthState] = {}

    async def create(self, state: OAuthState) -> None:
        self._states[state.value] = state

    async def consume(self, value: str, *, now: datetime) -> OAuthState | None:
        state = self._states.pop(value, None)
        if state is None or state.expires_at <= now:
            return None
        return state


class InMemoryTokenVault:
    """Development-only process-memory vault; secrets disappear on process restart."""

    def __init__(self) -> None:
        self._secrets: dict[str, str] = {}

    async def store(self, secret: str) -> str:
        reference = f"local-secret-{uuid4()}"
        self._secrets[reference] = secret
        return reference

    async def replace(self, reference: str, secret: str) -> str:
        if reference not in self._secrets:
            return await self.store(secret)
        self._secrets[reference] = secret
        return reference

    async def retrieve(self, reference: str) -> str | None:
        return self._secrets.get(reference)

    async def delete(self, reference: str) -> None:
        self._secrets.pop(reference, None)

    @property
    def is_empty(self) -> bool:
        return not self._secrets
