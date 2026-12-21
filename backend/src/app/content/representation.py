"""V1 mechanical assembly of durable Level-1 observations."""

import json
from decimal import Decimal
from hashlib import sha256
from uuid import UUID

from app.content.models import (
    ContentAudioAnalysis,
    ContentTranscript,
    ContentTranscriptSegment,
    ContentVideoAnalysis,
    ContentVideoCut,
    ContentVisualOcrAnalysis,
    ContentVisualOcrFrame,
)

REPRESENTATION_VERSION = 1
SCHEMA_VERSION = 1
# The Level-1 transcript ceiling is 100,000 characters, and OCR is limited to
# 32,000 UTF-8 bytes. Bound the assembled copy and timeline overhead as well.
MAX_EVIDENCE_BYTES = 2_000_000


class RepresentationInputsNotReadyError(ValueError):
    pass


class RepresentationProvenanceError(ValueError):
    pass


def input_sha256(
    asset_id: UUID,
    source_sha256: str,
    video_id: UUID,
    transcript_id: UUID | None,
    audio_id: UUID | None,
    ocr_id: UUID | None,
) -> str:
    """SHA-256 of compact, ordered JSON array of V1 identity scalars."""
    identity = [
        1,
        str(asset_id),
        source_sha256,
        str(video_id),
        str(transcript_id) if transcript_id else None,
        str(audio_id) if audio_id else None,
        str(ocr_id) if ocr_id else None,
    ]
    return sha256(
        json.dumps(identity, separators=(",", ":"), ensure_ascii=True).encode()
    ).hexdigest()


def _decimal(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def build_evidence(
    video: ContentVideoAnalysis,
    cuts: tuple[ContentVideoCut, ...],
    transcript: ContentTranscript | None,
    segments: tuple[ContentTranscriptSegment, ...],
    audio: ContentAudioAnalysis | None,
    ocr: ContentVisualOcrAnalysis | None,
    frames: tuple[ContentVisualOcrFrame, ...],
) -> dict[str, object]:
    duration = video.duration_seconds
    if video.status != "observed" or duration is None or duration <= 0:
        raise RepresentationInputsNotReadyError("observed video with measured duration is required")
    if video.measurement_version < 3 or video.cut_count != len(cuts):
        raise RepresentationInputsNotReadyError("timestamp-bearing video analysis is required")
    timeline: list[dict[str, object]] = []
    last_cut = Decimal("-1")
    for cut in cuts:
        if not last_cut < cut.timestamp_seconds <= duration:
            raise RepresentationProvenanceError(
                "cut timestamp outside measured duration or unordered"
            )
        last_cut = cut.timestamp_seconds
        timeline.append(
            {
                "kind": "cut",
                "timestamp_seconds": _decimal(cut.timestamp_seconds),
                "ordinal": cut.ordinal,
                "id": str(cut.id),
                "video_analysis_id": str(video.id),
            }
        )
    previous_end = Decimal(0)
    for segment in segments:
        if (
            not segment.start_seconds.is_finite()
            or not segment.end_seconds.is_finite()
            or not previous_end <= segment.start_seconds <= segment.end_seconds <= duration
        ):
            raise RepresentationProvenanceError("transcript segment outside measured duration")
        previous_end = segment.end_seconds
        timeline.append(
            {
                "kind": "transcript_segment",
                "timestamp_seconds": _decimal(segment.start_seconds),
                "end_seconds": _decimal(segment.end_seconds),
                "ordinal": segment.ordinal,
                "id": str(segment.id),
                "transcript_id": str(transcript.id) if transcript else None,
                "text": segment.text,
            }
        )
    for frame in frames:
        if not Decimal(0) <= frame.requested_timestamp_seconds <= duration:
            raise RepresentationProvenanceError("OCR requested timestamp outside measured duration")
        timeline.append(
            {
                "kind": "ocr_frame",
                "timestamp_seconds": _decimal(frame.requested_timestamp_seconds),
                "timestamp_semantics": "requested_sampling_position",
                "ordinal": frame.ordinal,
                "id": str(frame.id),
                "ocr_analysis_id": str(ocr.id) if ocr else None,
                "recognized_text": frame.recognized_text,
            }
        )
    # Equal positions: cut, transcript segment, OCR frame; then source ordinal and UUID.
    rank = {"cut": 0, "transcript_segment": 1, "ocr_frame": 2}
    timeline.sort(
        key=lambda event: (
            Decimal(str(event["timestamp_seconds"])),
            rank[str(event["kind"])],
            int(str(event["ordinal"])),
            str(event["id"]),
        )
    )
    evidence: dict[str, object] = {
        "duration_seconds": _decimal(duration),
        "duration_source": "video_analysis_measured",
        "video": {
            "status": video.status,
            "width": video.width,
            "height": video.height,
            "frame_rate": video.frame_rate,
            "has_audio_stream": video.has_audio_stream,
            "cut_count": video.cut_count,
            "cut_semantics": "showinfo_pts_time_gt_scene_0.30",
        },
        "transcript": (
            {"status": "not_available"}
            if transcript is None
            else {
                "status": "no_speech"
                if transcript.origin == "stt" and transcript.text == ""
                else "observed",
                "id": str(transcript.id),
                "origin": transcript.origin,
                "language": transcript.language,
                "text": transcript.text,
                "text_sha256": transcript.sha256,
                "stt_version": transcript.stt_version,
                "model_id": transcript.model_id,
                "config_version": transcript.config_version,
            }
        ),
        "audio": (
            {"status": "not_available"}
            if audio is None
            else {
                "status": audio.status,
                "id": str(audio.id),
                "audio_duration_seconds": _decimal(audio.audio_duration_seconds),
                "rms_dbfs": _decimal(audio.rms_dbfs),
                "peak_dbfs": _decimal(audio.peak_dbfs),
                "silence_fraction": _decimal(audio.silence_fraction),
                "active_audio_fraction": _decimal(audio.active_audio_fraction),
            }
        ),
        "ocr": (
            {"status": "not_available"}
            if ocr is None
            else {
                "status": ocr.status,
                "id": str(ocr.id),
                "language": ocr.language,
                "timestamp_semantics": "requested_sampling_position",
            }
        ),
        "timeline": timeline,
    }
    if (
        len(json.dumps(evidence, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        > MAX_EVIDENCE_BYTES
    ):
        raise RepresentationInputsNotReadyError("representation evidence exceeds V1 bound")
    return evidence
