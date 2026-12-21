"""Dedicated single-activity local OCR worker."""

import asyncio

from temporalio.client import Client
from temporalio.worker import Worker

from app.infrastructure.temporal import get_temporal_client
from app.workflows.analysis_status_activities import AnalysisStatusActivities
from app.workflows.visual_ocr import CONTENT_VISION_TASK_QUEUE, VisualOcrWorkflow
from app.workflows.visual_ocr_activities import VisualOcrActivities


def build_worker(client: Client, task_queue: str = CONTENT_VISION_TASK_QUEUE) -> Worker:
    activities = VisualOcrActivities()
    return Worker(
        client,
        task_queue=task_queue,
        workflows=[VisualOcrWorkflow],
        activities=[
            AnalysisStatusActivities().record_analysis_execution,
            activities.observe_stored_video_text,
        ],
        max_concurrent_activities=1,
    )


async def run_worker() -> None:
    client = await get_temporal_client()
    await build_worker(client).run()


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
