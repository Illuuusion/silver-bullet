"""Cookie-only, CSRF-protected independent recommendation endpoints."""

from collections.abc import Awaitable
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.session_auth import SessionCreator, SessionMutation
from app.config import Settings, get_settings
from app.identity.contracts import AuthenticatedCreator
from app.infrastructure.database import get_session
from app.infrastructure.fixture_recommendations import FixtureGenerator
from app.infrastructure.persistence.recommendations import RecommendationRepository
from app.recommendations.application import GenerateRecommendation
from app.recommendations.contracts import (
    Conflict,
    Forbidden,
    Generate,
    Goals,
    GoalVersion,
    InvalidOutput,
    NotFound,
    Recommendation,
    Unauthorized,
)


def require_fixture_access(settings: Annotated[Settings, Depends(get_settings)]) -> None:
    # This capability never selects a provider and cannot enable production access.
    if settings.environment != "development" or not settings.recommendation_fixture_enabled:
        raise HTTPException(404, "Recommendation unavailable")


router = APIRouter(
    prefix="/api/v1/recommendations",
    tags=["recommendations"],
    dependencies=[Depends(require_fixture_access)],
)


async def http_result[T](result: Awaitable[T]) -> T:
    try:
        return await result
    except Unauthorized:
        raise HTTPException(401, "UNAUTHORIZED") from None
    except Forbidden:
        raise HTTPException(403, "FORBIDDEN") from None
    except NotFound:
        raise HTTPException(404, "Recommendation context not found") from None
    except Conflict as error:
        raise HTTPException(409, error.code.value) from None
    except InvalidOutput as error:
        raise HTTPException(502, error.code.value) from None


def get_repository() -> RecommendationRepository:
    return RecommendationRepository()


async def recommendation_mutation(
    principal: SessionMutation,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AuthenticatedCreator:
    # Authentication performed only reads. Release its request-scoped transaction
    # before any provider call; repository revalidates the captured principal.
    await session.rollback()
    return principal


RecommendationMutation = Annotated[AuthenticatedCreator, Depends(recommendation_mutation)]


Repository = Annotated[RecommendationRepository, Depends(get_repository)]


@router.get("/goals", response_model=GoalVersion | None)
async def goals(principal: SessionCreator, repository: Repository) -> GoalVersion | None:
    return await http_result(repository.for_principal(principal).goals(principal.creator.id))


@router.post("/goals", response_model=GoalVersion)
async def save_goals(
    body: Goals, principal: RecommendationMutation, repository: Repository
) -> GoalVersion:
    return await http_result(
        repository.for_principal(principal).save_goals(principal.creator.id, body)
    )


@router.post("/generate", response_model=Recommendation)
async def generate(
    body: Generate, principal: RecommendationMutation, repository: Repository
) -> Recommendation:
    return await http_result(
        GenerateRecommendation(repository.for_principal(principal), FixtureGenerator()).execute(
            principal.creator.id, body
        )
    )


@router.get("/history", response_model=tuple[Recommendation, ...])
async def history(principal: SessionCreator, repository: Repository) -> tuple[Recommendation, ...]:
    return await http_result(repository.for_principal(principal).list(principal.creator.id))


@router.get("/{identifier}", response_model=Recommendation)
async def detail(
    identifier: UUID, principal: SessionCreator, repository: Repository
) -> Recommendation:
    return await http_result(
        repository.for_principal(principal).get(principal.creator.id, identifier)
    )
