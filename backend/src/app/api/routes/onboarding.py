"""Cookie-only onboarding. The client cannot choose an identity or Creator."""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.api.session_auth import (
    IdentityServiceDependency,
    SessionCreator,
    SessionMutation,
    session_cookie_name,
)
from app.config import Settings, get_settings
from app.identity.contracts import AuthenticationFailed
from app.identity.onboarding import CompleteOnboarding
from app.infrastructure.persistence.identity import SqlAlchemyIdentityUnitOfWork

router = APIRouter(prefix="/api/v1/onboarding", tags=["onboarding"])


class OnboardingProjection(BaseModel):
    display_name: str
    preferred_language: str
    onboarding_completed_at: datetime | None


class OnboardingInput(BaseModel):
    display_name: str = Field(min_length=1, max_length=100)
    preferred_language: Literal["ru", "en"]


def get_onboarding_command() -> CompleteOnboarding:
    return CompleteOnboarding(SqlAlchemyIdentityUnitOfWork())


@router.get("", response_model=OnboardingProjection)
async def read_onboarding(principal: SessionCreator, service: IdentityServiceDependency):
    result = await service.repository.get_onboarding(principal.principal.user.id)
    return OnboardingProjection(**vars(result))


@router.post("", response_model=OnboardingProjection)
async def write_onboarding(
    body: OnboardingInput,
    request: Request,
    principal: SessionMutation,
    settings: Annotated[Settings, Depends(get_settings)],
    command: Annotated[CompleteOnboarding, Depends(get_onboarding_command)],
):
    try:
        result = await command.execute(
            request.cookies[session_cookie_name(settings)],
            body.display_name,
            body.preferred_language,
        )
    except ValueError:
        raise HTTPException(422, "Invalid onboarding preferences") from None
    except AuthenticationFailed:
        raise HTTPException(401, "Authentication required") from None
    return OnboardingProjection(**vars(result))
