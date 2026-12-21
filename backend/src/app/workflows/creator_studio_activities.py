"""Studio I/O and composition. Resource work never runs inside a DB transaction."""

import asyncio
from collections.abc import Awaitable
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from temporalio import activity
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError
from temporalio.worker import Worker

from app.config import get_settings
from app.content.transcripts import (
    GeneratedTranscriptInput,
    RegisterGeneratedTranscript,
    TranscriptSegmentV1,
)
from app.creator_studio.contracts import StudioConflict, StudioModel, StudioUnavailable
from app.infrastructure.object_storage import S3ObjectStorage
from app.infrastructure.ollama_studio import INTERPRET_PROMPT_VERSION, MODEL, OllamaStudio
from app.infrastructure.persistence.content_transcript_uow import (
    SqlAlchemyContentTranscriptUnitOfWork,
)
from app.infrastructure.persistence.creator_studio import CreatorStudio
from app.infrastructure.persistence.studio_models import StudioJob
from app.infrastructure.studio_media import (
    inspect_local_video,
    materialize_studio_source,
)
from app.infrastructure.studio_resource import studio_resource
from app.infrastructure.studio_speech import CONFIG_VERSION, MODEL_ID, MODEL_SHA256, StudioSpeech
from app.infrastructure.temporal import get_temporal_client
from app.infrastructure.whisper_cpp import FfmpegAudioExtractor, SpeechTimingContractError
from app.workflows.creator_studio import STUDIO_QUEUE, CreatorStudioWorkflow, StudioInput


async def _keep_alive() -> None:
    while True:
        activity.heartbeat()  # No note, prompt, output or source data in history.
        await asyncio.sleep(5)


class StudioActivities:
    def __init__(
        self, repository: CreatorStudio | None = None, model: StudioModel | None = None
    ) -> None:
        self.repository = repository or CreatorStudio()
        self.model = model

    async def media(
        self, job: StudioJob, source: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
        settings = get_settings()
        identity = source["identity"]
        asset = identity["asset"]
        storage = S3ObjectStorage(
            endpoint_url=settings.s3_endpoint_url,
            access_key=settings.s3_access_key,
            secret_key=settings.s3_secret_key,
            bucket=settings.s3_bucket,
        )
        started = monotonic()
        speech_provenance: dict[str, Any] = {
            "model": MODEL_ID,
            "model_sha256": MODEL_SHA256,
            "config": CONFIG_VERSION,
            "language_mode": "auto",
            "error": None,
        }
        stt_state = (
            "completed"
            if identity["transcript_id"]
            else "disabled"
            if not settings.creator_studio_speech_model_path
            else "unavailable"
        )
        async with materialize_studio_source(
            storage, {**asset, "storage_key": source["storage_key"]}
        ) as local_path:
            if not identity["transcript_id"] and settings.creator_studio_speech_model_path:
                try:
                    from app.infrastructure.video_probe import FfprobeVideoProbe

                    probe = await FfprobeVideoProbe().inspect(
                        local_path, asset_id=UUID(asset["id"])
                    )
                    if not probe.duration_seconds or not 0 < float(probe.duration_seconds) <= 180:
                        raise StudioUnavailable("unsupported_video")
                    if probe.has_audio_stream:
                        audio = local_path.parent / "speech.wav"
                        await FfmpegAudioExtractor().extract(local_path, audio)
                        transcriber = StudioSpeech(
                            settings.stt_executable, Path(settings.creator_studio_speech_model_path)
                        )
                        speech_provenance["executable_sha256"] = transcriber.executable_sha256
                        result = await transcriber.transcribe(audio, local_path.parent / "speech")
                        speech_provenance["language"] = result.language
                        await RegisterGeneratedTranscript(
                            SqlAlchemyContentTranscriptUnitOfWork()
                        ).execute(
                            GeneratedTranscriptInput(
                                asset_id=UUID(asset["id"]),
                                stt_version=1,
                                model_id=MODEL_ID,
                                config_version=CONFIG_VERSION,
                                source_revision=asset["revision"],
                                media_source_sha256=asset["sha256"],
                                input_duration_seconds=result.input_duration_seconds,
                                language=result.language,
                                text=result.full_text,
                                segments=tuple(
                                    TranscriptSegmentV1(
                                        ordinal=index,
                                        start_seconds=segment.start_seconds,
                                        end_seconds=segment.end_seconds,
                                        text=segment.text,
                                    )
                                    for index, segment in enumerate(result.segments)
                                ),
                            )
                        )
                    source = await self.repository.profile_input(job)
                    stt_state = "completed" if source["identity"]["transcript_id"] else "no_audio"
                except Exception as error:
                    stt_state = "failed_or_unavailable"
                    speech_provenance["error"] = type(error).__name__
                    if isinstance(error, SpeechTimingContractError):
                        speech_provenance["timing_error"] = {
                            "segment": error.ordinal,
                            "start_seconds": str(error.raw_start_seconds),
                            "end_seconds": str(error.raw_end_seconds),
                            "input_seconds": str(error.input_duration_seconds),
                        }
            observations, frames = await inspect_local_video(local_path, UUID(asset["id"]))
            observations["transcription_state"] = stt_state
            observations["transcription_producer"] = speech_provenance
            observations["media_elapsed_seconds"] = round(monotonic() - started, 3)
            return source, observations, frames

    async def inference[T](self, job_id: UUID, inference: Awaitable[T]) -> T:
        task = asyncio.ensure_future(inference)
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=1)
                if not await self.repository.active(job_id):
                    task.cancel()
                    raise StudioUnavailable("canceled")
            return await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @activity.defn(name="execute_studio_job")
    async def execute(self, data: StudioInput) -> str:
        settings = get_settings()
        stage = "source_context_invalid"
        heartbeat = asyncio.create_task(_keep_alive()) if activity.in_activity() else None
        try:
            job = await self.repository.load_job(data.job_id)
            if job is None:
                return "done"
            if (job.kind == "script" and not settings.creator_studio_enabled) or (
                job.kind == "profile" and not settings.creator_processing_enabled
            ):
                raise StudioUnavailable("capability_disabled")
            model = self.model or OllamaStudio(
                settings.creator_studio_ollama_url, settings.creator_studio_timeout_seconds
            )
            if isinstance(model, OllamaStudio):

                async def stage_changed(value: str) -> None:
                    await self.repository.record_timings(job.id, {"stage": value})

                model.on_stage = stage_changed
            source: dict[str, Any] = {}
            identity: dict[str, Any] = {}
            asset: dict[str, Any] | None = None
            # A waiting job releases the resource while canonical acquisition proceeds.
            if job.kind == "profile":
                source = await self.repository.profile_input(job)
                identity = source["identity"]
                asset = identity["asset"]
                if asset and asset["state"] == "referenced" and not source.get("media_unavailable"):
                    return "waiting_for_media"
            resource_started = monotonic()
            await self.repository.record_timings(job.id, {"stage": "resource_wait"})
            async with studio_resource(), asyncio.timeout(600):
                await self.repository.record_timings(
                    job.id, {"resource_wait_seconds": round(monotonic() - resource_started, 3)}
                )
                if not await self.repository.active(job.id):
                    return "done"
                if job.kind == "script":
                    await self.repository.record_timings(job.id, {"stage": "context_preparation"})
                    started = monotonic()
                    script, digest = await self.inference(job.id, model.script(job.request))
                    await self.repository.record_timings(
                        job.id,
                        {
                            "ai_edit_seconds"
                            if job.request.get("previous")
                            else "ai_generation_seconds": round(monotonic() - started, 3),
                            **(model.last_metrics if isinstance(model, OllamaStudio) else {}),
                        },
                    )
                    await self.repository.record_timings(job.id, {"stage": "saving"})
                    saving_started = monotonic()
                    await self.repository.complete_script(job, script, digest)
                    await self.repository.record_timings(
                        job.id, {"saving_seconds": monotonic() - saving_started}
                    )
                    return "done"
                observations: dict[str, object] = {}
                frames: list[str] = []
                if asset and asset["state"] == "stored":
                    source, observations, frames = await self.media(job, source)
                    identity = source["identity"]
                started = monotonic()
                interpretation, digest = await self.inference(
                    job.id,
                    model.interpret(
                        {
                            "language": identity.get("language", "ru"),
                            "source": identity,
                            "observations": observations,
                        },
                        frames,
                    ),
                )
                await self.repository.record_timings(
                    job.id,
                    {
                        "ai_interpretation_seconds": round(monotonic() - started, 3),
                        "media_seconds": observations.get("media_elapsed_seconds"),
                        **(model.last_metrics if isinstance(model, OllamaStudio) else {}),
                    },
                )
                if not frames:
                    interpretation = interpretation.model_copy(
                        update={
                            "visual_description": None,
                            "filming_style": None,
                            "editing_characteristics": None,
                        }
                    )
                readiness = (
                    "metadata_only"
                    if not frames
                    else "completed"
                    if (
                        observations.get("ocr_complete")
                        and (identity["transcript_id"] or observations.get("has_audio") is False)
                    )
                    else "partial"
                )
                profile: dict[str, Any] = {
                    "schema": "reel-profile-v1",
                    "readiness": readiness,
                    "source": identity,
                    "observations": observations,
                    "ai_hypotheses": interpretation.model_dump(mode="json"),
                    "missing": [
                        name
                        for name, present in {
                            "video_frames": frames,
                            "transcript": identity["transcript_id"]
                            or observations.get("has_audio") is False,
                            "ocr": observations.get("ocr_complete"),
                        }.items()
                        if not present
                    ],
                    "statistical_facts": identity.get("statistical_facts", []),
                    "limitations": [
                        "Sparse sampled frames; no causal or performance conclusions",
                        "OCR languages: rus+eng; empty sampled text does not prove no video titles",
                    ],
                    "provenance": {
                        "provider": "ollama",
                        "model": MODEL,
                        "digest": digest,
                        "prompt": INTERPRET_PROMPT_VERSION,
                        "pipeline": "studio-local-v2-rus-eng",
                        "created_at": datetime.now(UTC).isoformat(),
                    },
                    "evidence_references": [
                        identity["content_id"],
                        *([asset["id"]] if asset else []),
                        *([identity["transcript_id"]] if identity["transcript_id"] else []),
                    ],
                }
                stage = "profile_schema_invalid"
                await self.repository.complete_profile(job, source, profile, readiness)
                return "done"
        except StudioUnavailable as error:
            await self.repository.fail(data.job_id, str(error))
            return "failed"
        except StudioConflict as error:
            await self.repository.fail(data.job_id, str(error))
            return "failed"
        except ValidationError:
            await self.repository.fail(data.job_id, "profile_schema_invalid")
            return "failed"
        except ValueError:
            await self.repository.fail(data.job_id, stage)
            return "failed"
        except SQLAlchemyError:
            # DB failures may contain SQL parameters (including private prose).
            # Only a sanitized failure may cross the Temporal activity boundary.
            try:
                await self.repository.fail(data.job_id, "persistence_failed")
            except SQLAlchemyError:
                raise ApplicationError("persistence_failed", type="persistence_failed") from None
            return "failed"
        except TimeoutError:
            await self.repository.fail(data.job_id, "model_timeout")
            return "failed"
        except Exception as error:
            # Preserve a diagnostic exception class, never arbitrary exception text
            # in durable history. Known model/source/DB failures are handled above.
            raise ApplicationError("studio_activity_failed", type=type(error).__name__) from None
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)

    @activity.defn(name="fail_studio_job")
    async def fail(self, data: StudioInput) -> None:
        await self.repository.fail(data.job_id, "worker_failed_or_media_timeout")


class StudioLauncher:
    def __init__(self, client: Client, task_queue: str = STUDIO_QUEUE) -> None:
        self.client = client
        self.task_queue = task_queue

    async def start(self, data: StudioInput) -> str:
        identity = f"studio:{data.job_id}"
        try:
            handle = await self.client.start_workflow(
                CreatorStudioWorkflow.run,
                data,
                id=identity,
                task_queue=self.task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            )
            return handle.id
        except WorkflowAlreadyStartedError:
            return identity  # Includes a completed run after outbox acknowledgement loss.


async def run_worker() -> None:
    settings = get_settings()
    if not (settings.creator_studio_enabled or settings.creator_processing_enabled):
        raise ValueError("Local Studio profile is disabled")
    activities = StudioActivities()
    worker = Worker(
        await get_temporal_client(),
        task_queue=STUDIO_QUEUE,
        workflows=[CreatorStudioWorkflow],
        activities=[activities.execute, activities.fail],
        max_concurrent_activities=1,
    )
    await worker.run()


if __name__ == "__main__":
    asyncio.run(run_worker())
