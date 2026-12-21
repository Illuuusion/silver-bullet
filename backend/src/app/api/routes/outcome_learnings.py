"""Development creator-scoped inspection for reusable outcome learnings."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from app.api.dependencies import (
    get_development_creator_id,
    get_list_creator_outcome_learnings,
)
from app.planning.content_brief_outcome_learnings import (
    MAX_OUTCOME_LEARNINGS_PAGE_SIZE,
    ContentBriefOutcomeLearning,
    ListCreatorOutcomeLearnings,
)

router = APIRouter(prefix="/api/v1/creator/outcome-learnings", tags=["outcome-learnings"])


class CreatorOutcomeLearningResponse(BaseModel):
    id: UUID
    content_brief_id: UUID
    outcome_snapshot_id: UUID
    what_worked: str
    what_to_change: str
    created_at: datetime


@router.get("", response_model=list[CreatorOutcomeLearningResponse])
async def list_creator_outcome_learnings(
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        ListCreatorOutcomeLearnings,
        Depends(get_list_creator_outcome_learnings),
    ],
    limit: Annotated[int, Query(ge=1, le=MAX_OUTCOME_LEARNINGS_PAGE_SIZE)] = 25,
) -> list[CreatorOutcomeLearningResponse]:
    learnings = await service.execute(creator_id, limit)
    return [_response(learning) for learning in learnings]


def _response(learning: ContentBriefOutcomeLearning) -> CreatorOutcomeLearningResponse:
    return CreatorOutcomeLearningResponse(
        id=learning.id,
        content_brief_id=learning.content_brief_id,
        outcome_snapshot_id=learning.outcome_snapshot_id,
        what_worked=learning.what_worked,
        what_to_change=learning.what_to_change,
        created_at=learning.created_at,
    )
