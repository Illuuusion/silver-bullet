from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from typing import cast
from uuid import UUID

import pytest
from temporalio.exceptions import ApplicationError

from app.content.media_analysis_artifacts import PersistLevelOneMediaAnalyses, VideoAnalysisInput
from app.content.media_measurements import (
    MaterializedStoredObject,
    MeasureStoredVideoTechnicalMetadata,
    StoredMediaAssetMetadata,
    VideoCutMeasurementV1,
    VideoMeasurementIntegrityError,
    VideoMeasurementTransientError,
    VideoTechnicalMeasurementV1,
)
from app.infrastructure.temporal import MediaMeasurementLaunchStatus
from app.infrastructure.video_probe import parse_video_technical_measurement
from app.workflows.media_measurement import (
    MediaMeasurementWorkflowInput,
    MediaMeasurementWorkflowResult,
    media_measurement_workflow_id,
)
from app.workflows.media_measurement_activities import MeasureStoredVideoTechnicalActivities

ASSET_ID = UUID("a5e923f5-079e-4846-9f60-9cda84e30c51")
CONTENT_ID = UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f")


class Inspector:
    async def inspect(self, asset_id: UUID) -> StoredMediaAssetMetadata | None:
        return _asset() if asset_id == ASSET_ID else None


class Storage:
    async def download_to_file(
        self, storage_key: str, destination: Path, *, max_bytes: int
    ) -> MaterializedStoredObject:
        assert storage_key == "opaque/source" and max_bytes == 100
        payload = b"stored-video"
        destination.write_bytes(payload)
        return MaterializedStoredObject(byte_size=len(payload), sha256=sha256(payload).hexdigest())


class Probe:
    async def inspect(self, local_path: Path, *, asset_id: UUID) -> VideoTechnicalMeasurementV1:
        assert local_path.read_bytes() == b"stored-video"
        return VideoTechnicalMeasurementV1(
            schema_version=1,
            asset_id=asset_id,
            duration_seconds="1.000",
            width=320,
            height=240,
            frame_rate="30000/1001",
            has_video_stream=True,
            has_audio_stream=False,
        )


class CutDetector:
    async def detect(
        self,
        local_path: Path,
        *,
        asset_id: UUID,
        duration_seconds: str | None,
        has_video_stream: bool,
    ) -> VideoCutMeasurementV1:
        assert local_path.read_bytes() == b"stored-video"
        assert duration_seconds == "1.000" and has_video_stream
        return VideoCutMeasurementV1(
            schema_version=1,
            asset_id=asset_id,
            cut_count=2,
            cuts_per_minute="120",
            cut_timestamps_seconds=("0.25", "0.75"),
        )


def test_media_measurement_workflow_id_is_stable_and_versioned() -> None:
    first = MediaMeasurementWorkflowInput(content_media_asset_id=ASSET_ID, measurement_version=1)
    second = MediaMeasurementWorkflowInput(content_media_asset_id=ASSET_ID, measurement_version=2)
    assert media_measurement_workflow_id(first) == f"media-measurement:{ASSET_ID}:v1"
    assert media_measurement_workflow_id(first) != media_measurement_workflow_id(second)


def test_media_measurement_launch_status_is_typed_and_explicit() -> None:
    assert MediaMeasurementLaunchStatus.STARTED == "started"
    assert MediaMeasurementLaunchStatus.ALREADY_RUNNING == "already_running"
    assert MediaMeasurementLaunchStatus.ALREADY_COMPLETED == "already_completed"


@pytest.mark.asyncio
async def test_activity_returns_only_safe_versioned_measurement() -> None:
    service = MeasureStoredVideoTechnicalMetadata(
        Inspector(), Storage(), Probe(), CutDetector(), max_bytes=100
    )

    class Writer:
        async def video(self, data: VideoAnalysisInput) -> None:
            assert data.source_sha256 == _asset().sha256
            assert data.measurement_version == 3

    activities = MeasureStoredVideoTechnicalActivities(
        service, cast(PersistLevelOneMediaAnalyses, Writer())
    )
    result = await activities.measure_stored_video_technical(
        MediaMeasurementWorkflowInput(content_media_asset_id=ASSET_ID, measurement_version=3)
    )
    assert asdict(result) == {
        "asset_id": ASSET_ID,
        "content_item_id": CONTENT_ID,
        "measurement_version": 3,
        "technical_measurement": {
            "schema_version": 1,
            "asset_id": ASSET_ID,
            "duration_seconds": "1.000",
            "width": 320,
            "height": 240,
            "frame_rate": "30000/1001",
            "has_video_stream": True,
            "has_audio_stream": False,
        },
        "cut_measurement": {
            "schema_version": 1,
            "asset_id": ASSET_ID,
            "cut_count": 2,
            "cuts_per_minute": "120",
            "cut_timestamps_seconds": ("0.25", "0.75"),
        },
    }


@pytest.mark.asyncio
async def test_integrity_mismatch_is_permanent_and_cleans_temp_file(tmp_path: Path) -> None:
    class MismatchedStorage(Storage):
        async def download_to_file(
            self, storage_key: str, destination: Path, *, max_bytes: int
        ) -> MaterializedStoredObject:
            destination.write_bytes(b"wrong")
            return MaterializedStoredObject(byte_size=5, sha256="b" * 64)

    service = MeasureStoredVideoTechnicalMetadata(
        Inspector(), MismatchedStorage(), Probe(), CutDetector(), max_bytes=100
    )
    with pytest.raises(VideoMeasurementIntegrityError):
        await service.execute(ASSET_ID)
    assert not list(tmp_path.iterdir())


def test_ffprobe_parser_policies_are_deterministic() -> None:
    measured = parse_video_technical_measurement(
        {
            "format": {"duration": "2.500"},
            "streams": [
                {
                    "codec_type": "video",
                    "width": 320,
                    "height": 240,
                    "avg_frame_rate": "0/0",
                    "r_frame_rate": "30000/1001",
                    "duration": "3",
                },
                {"codec_type": "audio"},
            ],
        },
        asset_id=ASSET_ID,
    )
    assert measured.duration_seconds == "2.500"
    assert measured.frame_rate == "30000/1001"
    assert measured.has_video_stream and measured.has_audio_stream


def test_ffprobe_parser_handles_invalid_dimensions_duration_and_no_audio() -> None:
    measured = parse_video_technical_measurement(
        {
            "format": {"duration": "NaN"},
            "streams": [
                {
                    "codec_type": "video",
                    "width": 0,
                    "height": -1,
                    "avg_frame_rate": "0/0",
                    "r_frame_rate": "bad",
                    "duration": "-1",
                },
            ],
        },
        asset_id=ASSET_ID,
    )
    assert (measured.duration_seconds, measured.width, measured.height, measured.frame_rate) == (
        None,
        None,
        None,
        None,
    )
    assert measured.has_video_stream and not measured.has_audio_stream


@pytest.mark.asyncio
async def test_wrong_media_kind_is_non_retryable() -> None:
    class ImageInspector(Inspector):
        async def inspect(self, asset_id: UUID) -> StoredMediaAssetMetadata | None:
            return replace(_asset(), media_kind="image")

    service = MeasureStoredVideoTechnicalMetadata(
        ImageInspector(), Storage(), Probe(), CutDetector(), max_bytes=100
    )
    with pytest.raises(ApplicationError) as caught:
        await MeasureStoredVideoTechnicalActivities(service).measure_stored_video_technical(
            MediaMeasurementWorkflowInput(content_media_asset_id=ASSET_ID)
        )
    assert caught.value.type == "MediaMeasurementWrongMediaKindError"
    assert caught.value.non_retryable


@pytest.mark.asyncio
async def test_transient_storage_failure_remains_retryable() -> None:
    class FailingStorage:
        async def download_to_file(
            self, storage_key: str, destination: Path, *, max_bytes: int
        ) -> MaterializedStoredObject:
            _ = storage_key, destination, max_bytes
            raise VideoMeasurementTransientError("temporary storage failure")

    service = MeasureStoredVideoTechnicalMetadata(
        Inspector(), FailingStorage(), Probe(), CutDetector(), max_bytes=100
    )
    with pytest.raises(VideoMeasurementTransientError):
        await MeasureStoredVideoTechnicalActivities(service).measure_stored_video_technical(
            MediaMeasurementWorkflowInput(content_media_asset_id=ASSET_ID)
        )


@pytest.mark.asyncio
async def test_previous_measurement_version_is_non_retryable() -> None:
    service = MeasureStoredVideoTechnicalMetadata(
        Inspector(), Storage(), Probe(), CutDetector(), max_bytes=100
    )
    with pytest.raises(ApplicationError) as caught:
        await MeasureStoredVideoTechnicalActivities(service).measure_stored_video_technical(
            MediaMeasurementWorkflowInput(content_media_asset_id=ASSET_ID, measurement_version=1)
        )
    assert caught.value.type == "MediaMeasurementUnsupportedMeasurementVersionError"
    assert caught.value.non_retryable


def _asset() -> StoredMediaAssetMetadata:
    payload = b"stored-video"
    return StoredMediaAssetMetadata(
        asset_id=ASSET_ID,
        content_item_id=CONTENT_ID,
        acquisition_state="stored",
        media_kind="video",
        storage_key="opaque/source",
        content_type="video/mp4",
        byte_size=len(payload),
        sha256=sha256(payload).hexdigest(),
        duration_seconds="9.000",
    )


def test_workflow_result_serializes_schema_separately_from_algorithm_version() -> None:
    result = MediaMeasurementWorkflowResult(
        asset_id=ASSET_ID,
        content_item_id=CONTENT_ID,
        measurement_version=7,
        technical_measurement=VideoTechnicalMeasurementV1(
            schema_version=1,
            asset_id=ASSET_ID,
            duration_seconds=None,
            width=None,
            height=None,
            frame_rate=None,
            has_video_stream=False,
            has_audio_stream=False,
        ),
        cut_measurement=VideoCutMeasurementV1(
            schema_version=1,
            asset_id=ASSET_ID,
            cut_count=0,
            cuts_per_minute=None,
        ),
    )
    assert result.measurement_version == 7 and result.technical_measurement.schema_version == 1
