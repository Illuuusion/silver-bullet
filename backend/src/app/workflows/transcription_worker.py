"""Dedicated single-inference Temporal worker for local speech transcription."""

import asyncio

from temporalio.worker import Worker

from app.infrastructure.temporal import get_temporal_client
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.content_transcription import (
    CONTENT_TRANSCRIPTION_TASK_QUEUE,
    ContentTranscriptionWorkflow,
)
from app.workflows.content_transcription_activities import ContentTranscriptionActivities


async def run_worker() -> None:
    activities = ContentTranscriptionActivities()
    client = await get_temporal_client()
    worker = Worker(
        client,
        task_queue=CONTENT_TRANSCRIPTION_TASK_QUEUE,
        workflows=[ContentTranscriptionWorkflow],
        activities=[
            AnalysisStatusActivities().record_analysis_execution,
            activities.transcribe_stored_content,
        ],
        max_concurrent_activities=1,
    )
    await worker.run()


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
