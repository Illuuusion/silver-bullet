"""Creator Decision V1 product boundary."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict

from app.api.creator_auth import AccountId, CreatorId
from app.decision.outcome import DispositionStatus
from app.decision.presentation import CreatorDecisionViewV1, CurrentDecisionResponseV1
from app.infrastructure.persistence.creator_decision_views import (
    CandidateContentResponseV1,
    CreatorDecisionConflict,
    CreatorDecisionNotFound,
    GetCreatorDecisionView,
)

router = APIRouter(prefix="/api/v1/decisions", tags=["decisions"])


def get_view_service() -> GetCreatorDecisionView:
    return GetCreatorDecisionView()


Service = Annotated[GetCreatorDecisionView, Depends(get_view_service)]
TrialNumber = Annotated[int, Path(ge=1, le=10)]


class LinkContentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content_item_id: UUID


@router.get("/current", response_model=CurrentDecisionResponseV1)
async def current_decision(
    creator_id: CreatorId,
    account_id: AccountId,
    service: Service,
) -> CurrentDecisionResponseV1:
    return await service.current(creator_id, account_id, await service.database_now())


@router.get("/{decision_id}", response_model=CreatorDecisionViewV1)
async def decision_detail(
    decision_id: UUID,
    creator_id: CreatorId,
    account_id: AccountId,
    service: Service,
) -> CreatorDecisionViewV1:
    try:
        return await service.detail(
            decision_id, creator_id, account_id, await service.database_now()
        )
    except CreatorDecisionNotFound as error:
        raise HTTPException(status_code=404, detail="Decision not found") from error


async def _dispose(
    decision_id: UUID,
    creator_id: UUID,
    account_id: UUID,
    service: GetCreatorDecisionView,
    status: DispositionStatus,
) -> CreatorDecisionViewV1:
    try:
        return await service.dispose(
            decision_id, creator_id, account_id, status, await service.database_now()
        )
    except CreatorDecisionNotFound as error:
        raise HTTPException(status_code=404, detail="Decision not found") from error
    except CreatorDecisionConflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/{decision_id}/accept", response_model=CreatorDecisionViewV1)
async def accept_decision(
    decision_id: UUID,
    creator_id: CreatorId,
    account_id: AccountId,
    service: Service,
) -> CreatorDecisionViewV1:
    return await _dispose(decision_id, creator_id, account_id, service, DispositionStatus.ACCEPTED)


@router.post("/{decision_id}/reject", response_model=CreatorDecisionViewV1)
async def reject_decision(
    decision_id: UUID,
    creator_id: CreatorId,
    account_id: AccountId,
    service: Service,
) -> CreatorDecisionViewV1:
    return await _dispose(decision_id, creator_id, account_id, service, DispositionStatus.REJECTED)


@router.get(
    "/{decision_id}/trials/{trial_number}/candidate-content",
    response_model=CandidateContentResponseV1,
)
async def candidate_content(
    decision_id: UUID,
    trial_number: TrialNumber,
    creator_id: CreatorId,
    account_id: AccountId,
    service: Service,
    limit: Annotated[int, Query(ge=1, le=50)] = 50,
    offset: Annotated[int, Query(ge=0, le=10000)] = 0,
) -> CandidateContentResponseV1:
    try:
        return await service.candidates(
            decision_id,
            trial_number,
            creator_id,
            account_id,
            await service.database_now(),
            limit=limit,
            offset=offset,
        )
    except CreatorDecisionNotFound as error:
        raise HTTPException(404, "Decision not found") from error
    except CreatorDecisionConflict as error:
        raise HTTPException(409, str(error)) from error


@router.post(
    "/{decision_id}/trials/{trial_number}/link-content", response_model=CreatorDecisionViewV1
)
async def link_content(
    decision_id: UUID,
    trial_number: TrialNumber,
    body: LinkContentRequest,
    creator_id: CreatorId,
    account_id: AccountId,
    service: Service,
) -> CreatorDecisionViewV1:
    try:
        return await service.link_content(
            decision_id,
            trial_number,
            body.content_item_id,
            creator_id,
            account_id,
            await service.database_now(),
        )
    except CreatorDecisionNotFound as error:
        raise HTTPException(404, "Decision not found") from error
    except CreatorDecisionConflict as error:
        raise HTTPException(409, str(error)) from error


@router.post("/{decision_id}/abandon", response_model=CreatorDecisionViewV1)
async def abandon_experiment(
    decision_id: UUID,
    creator_id: CreatorId,
    account_id: AccountId,
    service: Service,
) -> CreatorDecisionViewV1:
    try:
        return await service.abandon(
            decision_id, creator_id, account_id, await service.database_now()
        )
    except CreatorDecisionNotFound as error:
        raise HTTPException(404, "Decision not found") from error
    except CreatorDecisionConflict as error:
        raise HTTPException(409, str(error)) from error
