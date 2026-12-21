"""Temporary fixed development fixture; no email or social authentication identity."""

from uuid import UUID

from app.identity.application import IdentityService
from app.identity.contracts import (
    AuthenticationFailed,
    IdentityUnitOfWork,
    IssuedSession,
    User,
    UserStatus,
)
from app.identity.security import aware_now

DEV_USER_ID = UUID("d0000000-0000-4000-8000-000000000015")


class DevelopmentLogin:
    def __init__(self, uow: IdentityUnitOfWork) -> None:
        self.uow = uow

    async def execute(self, previous_session: str = "") -> IssuedSession:
        async with self.uow:
            repository = self.uow.identities
            # Reuse the repository's transaction advisory lock, including the first
            # request when no User row exists yet. This key is never browser input.
            await repository.lock_email("development-auth-fixture-v1")
            service = IdentityService(repository)
            user = await repository.get_user(DEV_USER_ID)
            if user is None:
                now = aware_now()
                await repository.create_user(User(DEV_USER_ID, UserStatus.ACTIVE, now, now))
                await service.create_owned_creator(DEV_USER_ID, "Development user")
            try:
                previous = await service.authenticate_session(previous_session)
            except AuthenticationFailed:
                previous = None
            if previous is not None:
                await service.revoke_current_session(previous)
            issued = await service.issue_session(DEV_USER_ID)
            await self.uow.commit()
            return issued
