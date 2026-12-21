"""A producer contract failure is terminal for its identity, never account authorization."""

from dataclasses import replace
from decimal import Decimal
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError

from app.content.analysis_retry import AnalysisFailure, RetryFacts, RetryOutcome, retry_eligibility
from app.content.speech_transcription import TranscribeStoredMedia
from app.infrastructure.temporal import (
    ContentTranscriptionLaunchStatus,
    TemporalContentTranscriptionLauncher,
)
from app.infrastructure.whisper_cpp import SpeechTimingContractError
from app.workflows.analysis_status import classify_analysis_failure
from app.workflows.content_transcription import (
    ContentTranscriptionWorkflowInput,
    content_transcription_workflow_id,
)
from app.workflows.content_transcription_activities import ContentTranscriptionActivities


@pytest.mark.asyncio
async def test_timing_failure_retains_only_safe_diagnostics_at_temporal_boundary() -> None:
    service = AsyncMock(spec=TranscribeStoredMedia)
    error = SpeechTimingContractError(3, Decimal("8.960"), Decimal("11.740"), Decimal("9.820625"))
    service.execute.side_effect = error
    with pytest.raises(ApplicationError) as failure:
        await ContentTranscriptionActivities(service).transcribe_stored_content(
            ContentTranscriptionWorkflowInput(asset_id=uuid4())
        )
    assert failure.value.type == "SpeechTimingContractError"
    assert failure.value.non_retryable
    assert failure.value.details == (error.safe_diagnostics(),)
    assert classify_analysis_failure(failure.value) == AnalysisFailure.INVALID
    assert retry_eligibility(RetryFacts(permanent=True)) == RetryOutcome.NOT_RETRYABLE
    service.execute.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("generation", [0, 1])
async def test_terminal_stt_identity_is_acknowledged_without_reinference(generation: int) -> None:
    client = AsyncMock()
    handle = AsyncMock()

    def get_handle(*args: object, **kwargs: object) -> AsyncMock:
        return handle

    client.get_workflow_handle = get_handle
    handle.describe.return_value.status = WorkflowExecutionStatus.FAILED
    client.start_workflow.side_effect = WorkflowAlreadyStartedError("fixture", "fixture")
    data = ContentTranscriptionWorkflowInput(asset_id=uuid4(), generation=generation)
    launcher = TemporalContentTranscriptionLauncher(cast(Client, client))
    for _ in range(3):
        assert (
            await launcher.start(data)
        ).status == ContentTranscriptionLaunchStatus.ALREADY_FINISHED
    assert all(
        call.kwargs["id_reuse_policy"] == WorkflowIDReusePolicy.REJECT_DUPLICATE
        for call in client.start_workflow.call_args_list
    )
    assert content_transcription_workflow_id(data) != content_transcription_workflow_id(
        replace(data, stt_version=2)
    )
    assert content_transcription_workflow_id(data) != content_transcription_workflow_id(
        replace(data, config_version="future-preprocessing")
    )
