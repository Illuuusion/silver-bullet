from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.workflows.audio_measurement import audio_measurement_workflow_id
from app.workflows.content_transcription import content_transcription_workflow_id
from app.workflows.media_measurement import media_measurement_workflow_id
from app.workflows.media_outbox import (
    MEDIA_AUDIO_MEASUREMENT_REQUESTED,
    MEDIA_OCR_REQUESTED,
    MEDIA_TRANSCRIPTION_REQUESTED,
    MEDIA_VIDEO_MEASUREMENT_REQUESTED,
    enqueue_video_analyses,
)
from app.workflows.outbox import _workflow_input  # pyright: ignore[reportPrivateUsage]
from app.workflows.visual_ocr import visual_ocr_workflow_id


def test_analysis_intents_capture_exact_current_workflow_identities() -> None:
    asset_id = uuid4()
    session = MagicMock()
    enqueue_video_analyses(session, asset_id)
    events = [call.args[0] for call in session.add.call_args_list]
    assert len(events) == 4
    assert all(isinstance(event, OutboxEvent) for event in events)
    ids: dict[str, Callable[[Any], str]] = {
        MEDIA_VIDEO_MEASUREMENT_REQUESTED: media_measurement_workflow_id,
        MEDIA_TRANSCRIPTION_REQUESTED: content_transcription_workflow_id,
        MEDIA_AUDIO_MEASUREMENT_REQUESTED: audio_measurement_workflow_id,
        MEDIA_OCR_REQUESTED: visual_ocr_workflow_id,
    }
    for event in events:
        assert event.aggregate_id == asset_id
        assert event.payload["asset_id"] == str(asset_id)
        assert event.deduplication_key == ids[event.event_type](
            _workflow_input(event.event_type, event.payload)
        )
        assert "source_url" not in event.payload


def test_dispatch_reconstructs_committed_identities_after_runtime_defaults_change() -> None:
    asset_id = uuid4()
    payloads = {
        MEDIA_VIDEO_MEASUREMENT_REQUESTED: {"measurement_version": 91},
        MEDIA_TRANSCRIPTION_REQUESTED: {
            "stt_version": 92,
            "model_id": "committed-model",
            "config_version": "committed-config",
        },
        MEDIA_AUDIO_MEASUREMENT_REQUESTED: {"measurement_version": 93},
        MEDIA_OCR_REQUESTED: {
            "frame_sampling_version": 94,
            "ocr_version": 95,
            "ocr_runtime_id": "committed-runtime",
            "ocr_config_version": "committed-config",
        },
    }
    for event_type, identity in payloads.items():
        workflow_input = _workflow_input(event_type, {"asset_id": str(asset_id), **identity})
        for key, value in identity.items():
            assert getattr(workflow_input, key) == value
