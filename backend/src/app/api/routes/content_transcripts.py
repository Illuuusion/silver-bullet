from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.api.dependencies import (
    get_content_transcript_evidence,
    get_development_creator_id,
    get_list_content_transcript_evidence,
    get_list_content_transcripts,
    get_register_content_transcript,
)
from app.content.transcripts import (
    ContentTranscriptNotFoundError,
    ContentTranscriptValidationError,
    GetContentTranscriptEvidence,
    ListContentTranscriptEvidence,
    ListContentTranscripts,
    RegisterContentTranscript,
    RegisterContentTranscriptInput,
)

router = APIRouter(prefix="/api/v1/content", tags=["content-transcripts"])


class TranscriptRequest(BaseModel):
    language: str = Field(min_length=1, max_length=32)
    text: str = Field(min_length=1, max_length=100000)
    sha256: str = Field(pattern="^[0-9a-fA-F]{64}$")


class TranscriptResponse(BaseModel):
    id: UUID
    media_asset_id: UUID
    language: str | None
    text: str
    sha256: str
    created_at: datetime
    origin: str = "manual"
    stt_version: int | None = None
    model_id: str | None = None
    config_version: str | None = None


class TranscriptEvidenceResponse(BaseModel):
    transcript_id: UUID
    media_asset_id: UUID
    language: str | None
    sha256: str
    character_count: int
    non_whitespace_character_count: int
    line_count: int
    whitespace_delimited_token_count: int


@router.get(
    "/{content_item_id}/transcript-evidence", response_model=list[TranscriptEvidenceResponse]
)
async def list_content_transcript_evidence(
    content_item_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[
        ListContentTranscriptEvidence,
        Depends(get_list_content_transcript_evidence),
    ],
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> list[TranscriptEvidenceResponse]:
    try:
        return [
            TranscriptEvidenceResponse(**item.__dict__)
            for item in await service.execute(creator_id, content_item_id, limit)
        ]
    except ContentTranscriptNotFoundError as error:
        raise HTTPException(status_code=404, detail="Content item not found") from error


@router.get(
    "/{content_item_id}/media-assets/{media_asset_id}/transcripts/{transcript_id}/evidence",
    response_model=TranscriptEvidenceResponse,
)
async def get_transcript_evidence(
    content_item_id: UUID,
    media_asset_id: UUID,
    transcript_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[GetContentTranscriptEvidence, Depends(get_content_transcript_evidence)],
) -> TranscriptEvidenceResponse:
    try:
        return TranscriptEvidenceResponse(
            **(
                await service.execute(creator_id, content_item_id, media_asset_id, transcript_id)
            ).__dict__
        )
    except ContentTranscriptNotFoundError as error:
        raise HTTPException(status_code=404, detail="Transcript not found") from error


@router.post(
    "/{content_item_id}/media-assets/{media_asset_id}/transcripts",
    response_model=TranscriptResponse,
    status_code=status.HTTP_201_CREATED,
)
async def register(
    content_item_id: UUID,
    media_asset_id: UUID,
    request: TranscriptRequest,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[RegisterContentTranscript, Depends(get_register_content_transcript)],
) -> TranscriptResponse:
    try:
        item = await service.execute(
            RegisterContentTranscriptInput(
                creator_id,
                content_item_id,
                media_asset_id,
                request.language,
                request.text,
                request.sha256,
            )
        )
        return TranscriptResponse(**item.__dict__)
    except ContentTranscriptNotFoundError as error:
        raise HTTPException(status_code=404, detail="Media asset not found") from error
    except ContentTranscriptValidationError as error:
        raise HTTPException(status_code=422, detail="Invalid transcript") from error


@router.get(
    "/{content_item_id}/media-assets/{media_asset_id}/transcripts",
    response_model=list[TranscriptResponse],
)
async def list_transcripts(
    content_item_id: UUID,
    media_asset_id: UUID,
    creator_id: Annotated[UUID, Depends(get_development_creator_id)],
    service: Annotated[ListContentTranscripts, Depends(get_list_content_transcripts)],
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
) -> list[TranscriptResponse]:
    try:
        return [
            TranscriptResponse(**item.__dict__)
            for item in await service.execute(creator_id, content_item_id, media_asset_id, limit)
        ]
    except ContentTranscriptNotFoundError as error:
        raise HTTPException(status_code=404, detail="Media asset not found") from error
