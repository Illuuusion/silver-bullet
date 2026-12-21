"""Narrow durable intents for canonical media acquisition and Level-1 work."""

import logging
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.content.analysis_retry import AnalysisRecoveryContext
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.workflows.audio_measurement import (
    AudioMeasurementWorkflowInput,
    audio_measurement_workflow_id,
)
from app.workflows.content_transcription import (
    ContentTranscriptionWorkflowInput,
    content_transcription_workflow_id,
)
from app.workflows.media_measurement import (
    MediaMeasurementWorkflowInput,
    media_measurement_workflow_id,
)
from app.workflows.visual_ocr import VisualOcrWorkflowInput, visual_ocr_workflow_id

MEDIA_ACQUISITION_REQUESTED = "media.acquisition.requested"
MEDIA_VIDEO_MEASUREMENT_REQUESTED = "media.video_measurement.requested"
MEDIA_TRANSCRIPTION_REQUESTED = "media.transcription.requested"
MEDIA_AUDIO_MEASUREMENT_REQUESTED = "media.audio_measurement.requested"
MEDIA_OCR_REQUESTED = "media.ocr.requested"
MEDIA_EVENT_TYPES = (
    MEDIA_ACQUISITION_REQUESTED,
    MEDIA_VIDEO_MEASUREMENT_REQUESTED,
    MEDIA_TRANSCRIPTION_REQUESTED,
    MEDIA_AUDIO_MEASUREMENT_REQUESTED,
    MEDIA_OCR_REQUESTED,
)
logger = logging.getLogger(__name__)


def enqueue_acquisition(session: AsyncSession, asset_id: UUID, source_revision: int) -> None:
    session.add(
        OutboxEvent(
            event_type=MEDIA_ACQUISITION_REQUESTED,
            aggregate_id=asset_id,
            payload={"asset_id": str(asset_id), "source_revision": source_revision},
            deduplication_key=f"media-acquisition:{asset_id}:r{source_revision}",
        )
    )


async def ensure_acquisition_intent(
    session: AsyncSession, asset_id: UUID, source_revision: int
) -> None:
    """Repair absent work for a referenced source without changing its revision."""
    deduplication_key = f"media-acquisition:{asset_id}:r{source_revision}"
    existing = await session.scalar(
        select(OutboxEvent)
        .where(
            OutboxEvent.event_type == MEDIA_ACQUISITION_REQUESTED,
            OutboxEvent.deduplication_key == deduplication_key,
        )
        .limit(1)
    )
    if existing is None:
        enqueue_acquisition(session, asset_id, source_revision)
    elif existing.dispatched_at is not None:
        logger.warning(
            "dispatched media acquisition intent still has referenced asset",
            extra={"asset_id": str(asset_id), "source_revision": source_revision},
        )
    elif existing.last_error is not None and existing.last_error.startswith("permanent:"):
        logger.warning(
            "parked media acquisition intent still has referenced asset",
            extra={"asset_id": str(asset_id), "source_revision": source_revision},
        )


def video_analysis_requests(asset_id: UUID) -> tuple[tuple[str, str, dict[str, object]], ...]:
    """Canonical current producer identities for acquisition and bounded recovery."""
    video = MediaMeasurementWorkflowInput(content_media_asset_id=asset_id)
    transcript = ContentTranscriptionWorkflowInput(asset_id=asset_id)
    audio = AudioMeasurementWorkflowInput(content_media_asset_id=asset_id)
    ocr = VisualOcrWorkflowInput(asset_id=asset_id)
    return (
        (
            MEDIA_VIDEO_MEASUREMENT_REQUESTED,
            media_measurement_workflow_id(video),
            {"measurement_version": video.measurement_version},
        ),
        (
            MEDIA_TRANSCRIPTION_REQUESTED,
            content_transcription_workflow_id(transcript),
            {
                "stt_version": transcript.stt_version,
                "model_id": transcript.model_id,
                "config_version": transcript.config_version,
            },
        ),
        (
            MEDIA_AUDIO_MEASUREMENT_REQUESTED,
            audio_measurement_workflow_id(audio),
            {"measurement_version": audio.measurement_version},
        ),
        (
            MEDIA_OCR_REQUESTED,
            visual_ocr_workflow_id(ocr),
            {
                "frame_sampling_version": ocr.frame_sampling_version,
                "ocr_version": ocr.ocr_version,
                "ocr_runtime_id": ocr.ocr_runtime_id,
                "ocr_config_version": ocr.ocr_config_version,
            },
        ),
    )


def enqueue_video_analyses(session: AsyncSession, asset_id: UUID) -> None:
    """All four intents share the caller's STORED transition transaction."""
    for event_type, workflow_id, identity in video_analysis_requests(asset_id):
        session.add(
            OutboxEvent(
                event_type=event_type,
                aggregate_id=asset_id,
                payload={"asset_id": str(asset_id), **identity},
                deduplication_key=workflow_id,
            )
        )


async def ensure_recovery_video_analyses(
    session: AsyncSession, recovery: AnalysisRecoveryContext
) -> None:
    """Pin all four recovery handoffs in the STORED transaction, including redelivery."""
    if recovery.source_sha256 is None:
        raise ValueError("Stored recovery needs a source hash")
    for event_type, workflow_id, identity in video_analysis_requests(recovery.asset_id):
        key = f"{workflow_id}:retry{recovery.generation}"
        # Caller holds the source row/slot lock. Include acknowledged intents, so
        # activity redelivery cannot recreate already dispatched producer work.
        if (
            await session.scalar(
                select(OutboxEvent.id)
                .where(OutboxEvent.event_type == event_type, OutboxEvent.deduplication_key == key)
                .limit(1)
            )
            is not None
        ):
            continue
        session.add(
            OutboxEvent(
                event_type=event_type,
                aggregate_id=recovery.asset_id,
                payload={
                    "asset_id": str(recovery.asset_id),
                    **identity,
                    "generation": recovery.generation,
                    "source_revision": recovery.source_revision,
                    "source_sha256": recovery.source_sha256,
                },
                deduplication_key=key,
            )
        )
