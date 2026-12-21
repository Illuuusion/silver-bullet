"""Real Temporal/PostgreSQL redelivery parks identical invalid STT attempts."""

import asyncio
from decimal import Decimal
from os import environ
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from temporalio.client import Client, WorkflowFailureError
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.worker import Worker

from app.content.speech_transcription import TranscribeStoredMedia
from app.infrastructure.persistence.analysis_execution import AnalysisExecution
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.infrastructure.temporal import TemporalContentTranscriptionLauncher
from app.infrastructure.whisper_cpp import SpeechTimingContractError
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.content_transcription import (
    ContentTranscriptionWorkflow,
    ContentTranscriptionWorkflowInput,
    content_transcription_workflow_id,
)
from app.workflows.content_transcription_activities import ContentTranscriptionActivities
from app.workflows.media_outbox import MEDIA_TRANSCRIPTION_REQUESTED
from app.workflows.outbox import ContentPageSyncOutboxDispatcher
from test_creator_workspace_integration import mock_mode as mock_mode
from test_creator_workspace_integration import reader
from test_media_analysis_artifacts_integration import MigrationDatabase
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_representation_assembly_integration import NoProviderWork, source

pytestmark = [pytest.mark.integration, pytest.mark.temporal_integration, pytest.mark.asyncio]


async def test_invalid_stt_one_attempt_and_lost_ack_redelivery(
    isolated_migration_db: MigrationDatabase,
) -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("requires local Temporal")
    db = isolated_migration_db
    actor, _, asset_id, _ = await source(db)
    data = ContentTranscriptionWorkflowInput(asset_id=asset_id)
    service = AsyncMock(spec=TranscribeStoredMedia)
    service.execute.side_effect = SpeechTimingContractError(
        3, Decimal("8.960"), Decimal("11.740"), Decimal("9.820625")
    )
    client = await Client.connect("localhost:7233")
    queue = f"partial-stt-{uuid4()}"
    launcher = TemporalContentTranscriptionLauncher(client, queue)
    dispatcher = ContentPageSyncOutboxDispatcher(
        NoProviderWork(),
        media_launchers={MEDIA_TRANSCRIPTION_REQUESTED: launcher},
        session_factory=db.sessions,
    )
    async with db.sessions.begin() as session:
        event = OutboxEvent(
            event_type=MEDIA_TRANSCRIPTION_REQUESTED,
            aggregate_id=asset_id,
            deduplication_key=content_transcription_workflow_id(data),
            payload={
                "asset_id": str(asset_id),
                "stt_version": data.stt_version,
                "model_id": data.model_id,
                "config_version": data.config_version,
            },
        )
        session.add(event)
        await session.flush()
        event_id = event.id
    async with Worker(
        client,
        task_queue=queue,
        workflows=[ContentTranscriptionWorkflow],
        activities=[
            AnalysisStatusActivities(db.sessions).record_analysis_execution,
            ContentTranscriptionActivities(
                cast(TranscribeStoredMedia, service)
            ).transcribe_stored_content,
        ],
    ):
        assert await dispatcher.dispatch_once()
        handle = client.get_workflow_handle(content_transcription_workflow_id(data))
        with pytest.raises(WorkflowFailureError) as failure:
            await asyncio.wait_for(handle.result(), 20)
        assert isinstance(failure.value.cause, ActivityError)
        contract_failure = failure.value.cause.cause
        assert isinstance(contract_failure, ApplicationError)
        assert contract_failure.details == (service.execute.side_effect.safe_diagnostics(),)
        for _ in range(3):
            async with db.sessions.begin() as session:
                row = await session.get(OutboxEvent, event_id)
                assert row is not None
                row.dispatched_at = None  # Simulate a lost dispatch acknowledgement.
            assert await dispatcher.dispatch_once()
        service.execute.assert_awaited_once()
        async with db.sessions() as session:
            marker = await session.scalar(
                select(AnalysisExecution).where(AnalysisExecution.asset_id == asset_id)
            )
            assert marker is not None and marker.failure_category == "invalid"
            assert marker.state == "failed"
        workspace = await reader(db).execute(actor)
        item = next(item for item in workspace.content if item.analysis_state == "failed")
        assert item.failure_category == "analysis" and not item.retry_available
        assert workspace.connection.state == "connected"
        assert not item.representation_available
        history = str((await handle.fetch_history()).to_json())
        assert "SpeechTimingContractError" in history
