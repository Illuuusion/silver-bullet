"""Minimal creator preferences, scoped exclusively by an authenticated principal."""

import unicodedata

from app.identity.application import IdentityService
from app.identity.contracts import AuthenticationFailed, IdentityUnitOfWork, Onboarding, UserStatus
from app.identity.security import aware_now


class CompleteOnboarding:
    def __init__(self, uow: IdentityUnitOfWork) -> None:
        self.uow = uow

    async def execute(self, session_secret: str, display_name: str, language: str) -> Onboarding:
        name = display_name.strip()
        if (
            not 1 <= len(name) <= 100
            or language not in ("ru", "en")
            or any(unicodedata.category(char).startswith("C") for char in name)
        ):
            raise ValueError("Invalid onboarding preferences")
        async with self.uow:
            service = IdentityService(self.uow.identities)
            principal = await service.authenticate_session(session_secret)
            user = await self.uow.identities.get_user(principal.principal.user.id, lock=True)
            if user is None or user.status != UserStatus.ACTIVE:
                raise AuthenticationFailed
            result = await self.uow.identities.save_onboarding(
                principal.principal.user.id, name, language, aware_now()
            )
            await self.uow.commit()
            return result
