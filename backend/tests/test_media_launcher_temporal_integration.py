from os import environ
from uuid import uuid4

import pytest
from temporalio import activity
from temporalio.client import Client, WorkflowFailureError
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker

from app.config import get_settings
from app.content.audio_measurements import AudioTechnicalMeasurementV1
from app.infrastructure.temporal import MediaWorkflowLaunchStatus, TemporalAudioMeasurementLauncher
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.audio_measurement import (
    MEASURE_STORED_AUDIO_ACTIVITY,
    AudioMeasurementWorkflow,
    AudioMeasurementWorkflowInput,
    AudioMeasurementWorkflowResult,
)


@pytest.mark.integration
@pytest.mark.temporal_integration
@pytest.mark.asyncio
async def test_audio_launcher_running_completed_and_failed_reuse() -> None:
    if environ.get("RUN_TEMPORAL_INTEGRATION") != "1":
        pytest.skip("set RUN_TEMPORAL_INTEGRATION=1 for local Temporal")
    settings = get_settings()
    client = await Client.connect(settings.temporal_target, namespace=settings.temporal_namespace)
    queue = f"stage-8-6-audio-launcher-{uuid4()}"
    launcher = TemporalAudioMeasurementLauncher(client, queue)
    succeed = True

    @activity.defn(name=MEASURE_STORED_AUDIO_ACTIVITY)
    async def measure(data: AudioMeasurementWorkflowInput) -> AudioMeasurementWorkflowResult:
        if not succeed:
            raise ApplicationError(
                "controlled failure",
                type="AudioMeasurementUnsupportedVersionError",
                non_retryable=True,
            )
        return AudioMeasurementWorkflowResult(
            asset_id=data.content_media_asset_id,
            content_item_id=uuid4(),
            measurement_version=data.measurement_version,
            audio_measurement=AudioTechnicalMeasurementV1(
                schema_version=1,
                asset_id=data.content_media_asset_id,
                audio_duration_seconds=None,
                rms_dbfs=None,
                peak_dbfs=None,
                silence_fraction=None,
                active_audio_fraction=None,
            ),
        )

    completed = AudioMeasurementWorkflowInput(content_media_asset_id=uuid4())
    failed = AudioMeasurementWorkflowInput(content_media_asset_id=uuid4())
    first = await launcher.start(completed)
    assert first.status == MediaWorkflowLaunchStatus.STARTED
    assert (await launcher.start(completed)).status == MediaWorkflowLaunchStatus.ALREADY_RUNNING
    async with Worker(
        client,
        task_queue=queue,
        workflows=[AudioMeasurementWorkflow],
        activities=[AnalysisStatusActivities().record_analysis_execution, measure],
    ):
        await client.get_workflow_handle(first.workflow_id).result()
        assert (
            await launcher.start(completed)
        ).status == MediaWorkflowLaunchStatus.ALREADY_COMPLETED
        succeed = False
        failed_first = await launcher.start(failed)
        with pytest.raises(WorkflowFailureError):
            await client.get_workflow_handle(failed_first.workflow_id).result()
        succeed = True
        retried = await launcher.start(failed)
        assert retried.status == MediaWorkflowLaunchStatus.STARTED
        await client.get_workflow_handle(retried.workflow_id).result()
