"""Real PostgreSQL proof for exact, immutable Level-2 assembly."""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from os import environ
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select

from app.content.models import (
    ContentAudioAnalysis,
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
    ContentRepresentation,
    ContentTranscript,
    ContentTranscriptSegment,
    ContentVideoAnalysis,
    ContentVideoCut,
    ContentVisualOcrAnalysis,
    ContentVisualOcrFrame,
)
from app.content.representation import (
    RepresentationInputsNotReadyError,
    RepresentationProvenanceError,
)
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.content_representations import (
    BuildContentRepresentation,
    RepresentationInputIds,
    SqlAlchemyContentRepresentationReadRepository,
)
from app.social.models import SocialAccount, SocialPlatform

SHA = "a" * 64


@pytest_asyncio.fixture
async def level_one() -> AsyncIterator[tuple[UUID, RepresentationInputIds]]:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 for real PostgreSQL tests")
    creator_id, account_id, item_id, asset_id = (uuid4() for _ in range(4))
    now = datetime.now(UTC)
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Representation test"))
        await session.flush()
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        session.add(
            ContentItem(
                id=item_id,
                social_account_id=account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(item_id),
                kind=ContentKind.SHORT_VIDEO,
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        session.add(
            ContentMediaAsset(
                id=asset_id,
                content_item_id=item_id,
                acquisition_state=ContentMediaAcquisitionState.STORED,
                storage_key="representation-test",
                media_kind=ContentMediaKind.VIDEO,
                content_type="video/mp4",
                byte_size=1,
                sha256=SHA,
            )
        )
        await session.flush()
        video = ContentVideoAnalysis(
            media_asset_id=asset_id,
            source_sha256=SHA,
            schema_version=1,
            measurement_version=3,
            config_version="scene-0.30",
            status="observed",
            duration_seconds=Decimal("4.000"),
            width=800,
            height=240,
            frame_rate="25/1",
            has_video_stream=True,
            has_audio_stream=True,
            cut_count=1,
            cuts_per_minute=Decimal(15),
        )
        audio = ContentAudioAnalysis(
            media_asset_id=asset_id,
            source_sha256=SHA,
            schema_version=1,
            measurement_version=1,
            config_version="first-audio-samples-silence-50db-0.25s",
            status="observed",
            audio_duration_seconds=Decimal(4),
            rms_dbfs=Decimal(-12),
            peak_dbfs=Decimal(-3),
            silence_fraction=Decimal("0.2"),
            active_audio_fraction=Decimal("0.8"),
        )
        ocr = ContentVisualOcrAnalysis(
            media_asset_id=asset_id,
            source_sha256=SHA,
            schema_version=1,
            frame_sampling_version=1,
            ocr_version=1,
            ocr_runtime_id="tesseract-5.5.3-eng",
            ocr_config_version="v1-psm3-max1920",
            language="eng",
            status="observed",
        )
        transcript = ContentTranscript(
            media_asset_id=asset_id,
            origin="stt",
            language="en",
            text="Hello world",
            sha256="b" * 64,
            stt_version=1,
            model_id="test",
            config_version="test",
        )
        session.add_all((video, audio, ocr, transcript))
        await session.flush()
        session.add_all(
            (
                ContentVideoCut(
                    video_analysis_id=video.id, ordinal=0, timestamp_seconds=Decimal("2.000")
                ),
                ContentTranscriptSegment(
                    transcript_id=transcript.id,
                    ordinal=0,
                    start_seconds=Decimal("0.100"),
                    end_seconds=Decimal("1.000"),
                    text="Hello world",
                ),
                ContentVisualOcrFrame(
                    ocr_analysis_id=ocr.id,
                    ordinal=0,
                    requested_timestamp_seconds=Decimal("0.100"),
                    recognized_text="HELLO",
                ),
            )
        )
        await session.commit()
        ids = RepresentationInputIds(
            video_analysis_id=video.id,
            transcript_id=transcript.id,
            audio_analysis_id=audio.id,
            ocr_analysis_id=ocr.id,
        )
    yield asset_id, ids
    async with SessionLocal() as session:
        await session.execute(delete(Creator).where(Creator.id == creator_id))
        await session.commit()
    await engine.dispose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_exact_build_timeline_fresh_read_and_concurrency(
    level_one: tuple[UUID, RepresentationInputIds],
) -> None:
    asset_id, ids = level_one
    builder = BuildContentRepresentation()
    first, second = await asyncio.gather(builder.execute(asset_id), builder.execute(asset_id))
    assert first.id == second.id
    assert first.representation_version == first.schema_version == 1
    assert first.source_sha256 == SHA
    assert (
        first.video_analysis_id,
        first.transcript_id,
        first.audio_analysis_id,
        first.ocr_analysis_id,
    ) == (ids.video_analysis_id, ids.transcript_id, ids.audio_analysis_id, ids.ocr_analysis_id)
    assert first.duration_seconds == Decimal("4.000")
    evidence = cast(dict[str, Any], first.evidence)
    assert [event["kind"] for event in evidence["timeline"]] == [
        "transcript_segment",
        "ocr_frame",
        "cut",
    ]
    assert evidence["timeline"][0]["text"] == "Hello world"
    assert evidence["timeline"][1]["timestamp_semantics"] == "requested_sampling_position"
    assert evidence["audio"]["rms_dbfs"] == "-12"
    assert (await builder.execute(asset_id)).id == first.id
    reread = await SqlAlchemyContentRepresentationReadRepository().get_exact(asset_id, SHA, ids)
    assert reread is not None and reread.id == first.id and reread.evidence == first.evidence
    async with SessionLocal() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ContentRepresentation)
                .where(ContentRepresentation.media_asset_id == asset_id)
            )
            == 1
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_new_transcript_coexists_and_absence_is_distinct(
    level_one: tuple[UUID, RepresentationInputIds],
) -> None:
    asset_id, ids = level_one
    builder = BuildContentRepresentation()
    old = await builder.execute(asset_id)
    async with SessionLocal() as session:
        manual = ContentTranscript(
            media_asset_id=asset_id,
            origin="manual",
            language="en",
            text="Manual words",
            sha256="c" * 64,
        )
        session.add(manual)
        await session.commit()
        manual_id = manual.id
    newer = await builder.execute(asset_id)
    assert newer.id != old.id and newer.transcript_id == manual_id
    assert cast(dict[str, Any], newer.evidence)["transcript"]["text"] == "Manual words"
    old_read = await SqlAlchemyContentRepresentationReadRepository().get(old.id)
    assert old_read is not None and old_read.transcript_id == ids.transcript_id
    without = await builder.execute(
        asset_id, inputs=RepresentationInputIds(video_analysis_id=ids.video_analysis_id)
    )
    absent = cast(dict[str, Any], without.evidence)
    assert absent["transcript"]["status"] == "not_available"
    assert absent["audio"]["status"] == "not_available"
    assert absent["ocr"]["status"] == "not_available"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_provenance_and_required_video(
    level_one: tuple[UUID, RepresentationInputIds],
) -> None:
    asset_id, ids = level_one
    builder = BuildContentRepresentation()
    with pytest.raises(RepresentationInputsNotReadyError):
        await builder.execute(asset_id, inputs=RepresentationInputIds(video_analysis_id=uuid4()))
    async with SessionLocal() as session:
        video = await session.get(ContentVideoAnalysis, ids.video_analysis_id)
        assert video is not None
        mismatch = ContentVideoAnalysis(
            media_asset_id=asset_id,
            source_sha256="d" * 64,
            schema_version=1,
            measurement_version=4,
            config_version="scene-0.30",
            status="observed",
            duration_seconds=Decimal(4),
            width=800,
            height=240,
            frame_rate="25/1",
            has_video_stream=True,
            has_audio_stream=True,
            cut_count=0,
        )
        session.add(mismatch)
        await session.commit()
        mismatch_id = mismatch.id
    with pytest.raises(RepresentationProvenanceError, match="video"):
        await builder.execute(
            asset_id, inputs=RepresentationInputIds(video_analysis_id=mismatch_id)
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_audio_ocr_and_transcript_provenance(
    level_one: tuple[UUID, RepresentationInputIds],
) -> None:
    asset_id, ids = level_one
    async with SessionLocal() as session:
        original = await session.get(ContentMediaAsset, asset_id)
        assert original is not None
        other_asset = ContentMediaAsset(
            content_item_id=original.content_item_id,
            acquisition_state=ContentMediaAcquisitionState.STORED,
            storage_key="representation-other",
            media_kind=ContentMediaKind.VIDEO,
            content_type="video/mp4",
            byte_size=1,
            sha256="e" * 64,
        )
        bad_audio = ContentAudioAnalysis(
            media_asset_id=asset_id,
            source_sha256="d" * 64,
            schema_version=1,
            measurement_version=2,
            config_version="bad",
            status="no_audio",
            audio_duration_seconds=None,
            rms_dbfs=None,
            peak_dbfs=None,
            silence_fraction=None,
            active_audio_fraction=None,
        )
        bad_ocr = ContentVisualOcrAnalysis(
            media_asset_id=asset_id,
            source_sha256="d" * 64,
            schema_version=1,
            frame_sampling_version=2,
            ocr_version=1,
            ocr_runtime_id="bad",
            ocr_config_version="bad",
            language="eng",
            status="no_video",
        )
        session.add_all((other_asset, bad_audio, bad_ocr))
        await session.flush()
        foreign_transcript = ContentTranscript(
            media_asset_id=other_asset.id,
            origin="manual",
            language="en",
            text="Other asset",
            sha256="f" * 64,
        )
        session.add(foreign_transcript)
        await session.commit()
        audio_id, ocr_id, transcript_id = bad_audio.id, bad_ocr.id, foreign_transcript.id
    builder = BuildContentRepresentation()
    with pytest.raises(RepresentationProvenanceError, match="audio"):
        await builder.execute(
            asset_id,
            inputs=RepresentationInputIds(
                video_analysis_id=ids.video_analysis_id, audio_analysis_id=audio_id
            ),
        )
    with pytest.raises(RepresentationProvenanceError, match="OCR"):
        await builder.execute(
            asset_id,
            inputs=RepresentationInputIds(
                video_analysis_id=ids.video_analysis_id, ocr_analysis_id=ocr_id
            ),
        )
    with pytest.raises(RepresentationProvenanceError, match="transcript"):
        await builder.execute(
            asset_id,
            inputs=RepresentationInputIds(
                video_analysis_id=ids.video_analysis_id, transcript_id=transcript_id
            ),
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_version_coexistence_and_successful_absence(
    level_one: tuple[UUID, RepresentationInputIds],
) -> None:
    asset_id, ids = level_one
    builder = BuildContentRepresentation()
    old = await builder.execute(asset_id)
    async with SessionLocal() as session:
        newer_video = ContentVideoAnalysis(
            media_asset_id=asset_id,
            source_sha256=SHA,
            schema_version=1,
            measurement_version=4,
            config_version="scene-0.30",
            status="observed",
            duration_seconds=Decimal(4),
            width=800,
            height=240,
            frame_rate="25/1",
            has_video_stream=True,
            has_audio_stream=False,
            cut_count=0,
        )
        no_audio = ContentAudioAnalysis(
            media_asset_id=asset_id,
            source_sha256=SHA,
            schema_version=1,
            measurement_version=2,
            config_version="absence-test",
            status="no_audio",
            audio_duration_seconds=None,
            rms_dbfs=None,
            peak_dbfs=None,
            silence_fraction=None,
            active_audio_fraction=None,
        )
        no_video_ocr = ContentVisualOcrAnalysis(
            media_asset_id=asset_id,
            source_sha256=SHA,
            schema_version=1,
            frame_sampling_version=2,
            ocr_version=1,
            ocr_runtime_id="absence-test",
            ocr_config_version="absence-test",
            language="eng",
            status="no_video",
        )
        session.add_all((newer_video, no_audio, no_video_ocr))
        await session.commit()
        new_ids = RepresentationInputIds(
            video_analysis_id=newer_video.id,
            transcript_id=ids.transcript_id,
            audio_analysis_id=no_audio.id,
            ocr_analysis_id=no_video_ocr.id,
        )
    newer = await builder.execute(asset_id, inputs=new_ids)
    assert newer.id != old.id
    evidence = cast(dict[str, Any], newer.evidence)
    assert evidence["audio"]["status"] == "no_audio"
    assert evidence["ocr"]["status"] == "no_video"
    assert [event["kind"] for event in evidence["timeline"]] == ["transcript_segment"]
    assert (await builder.execute(asset_id)).id == old.id


@pytest.mark.integration
@pytest.mark.asyncio
async def test_generated_selection_and_empty_success(
    level_one: tuple[UUID, RepresentationInputIds],
) -> None:
    asset_id, ids = level_one
    builder = BuildContentRepresentation()
    async with SessionLocal() as session:
        newer = ContentTranscript(
            media_asset_id=asset_id,
            origin="stt",
            language="en",
            text="New generated text",
            sha256="1" * 64,
            stt_version=2,
            model_id="test",
            config_version="test",
        )
        empty = ContentTranscript(
            media_asset_id=asset_id,
            origin="stt",
            language=None,
            text="",
            sha256="2" * 64,
            stt_version=3,
            model_id="test",
            config_version="test",
        )
        session.add_all((newer, empty))
        await session.commit()
        newer_id, empty_id = newer.id, empty.id
    selected = await builder.execute(asset_id)
    assert selected.transcript_id == newer_id
    no_speech = await builder.execute(
        asset_id,
        inputs=RepresentationInputIds(
            video_analysis_id=ids.video_analysis_id, transcript_id=empty_id
        ),
    )
    assert cast(dict[str, Any], no_speech.evidence)["transcript"]["status"] == "no_speech"
    no_speech_evidence = cast(dict[str, Any], no_speech.evidence)
    assert no_speech_evidence["timeline"] == [] or all(
        event["kind"] != "transcript_segment" for event in no_speech_evidence["timeline"]
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_multiple_languages_require_explicit_transcript(
    level_one: tuple[UUID, RepresentationInputIds],
) -> None:
    asset_id, ids = level_one
    async with SessionLocal() as session:
        spanish = ContentTranscript(
            media_asset_id=asset_id,
            origin="manual",
            language="es",
            text="Hola",
            sha256="3" * 64,
        )
        session.add(spanish)
        await session.commit()
        spanish_id = spanish.id
    builder = BuildContentRepresentation()
    with pytest.raises(RepresentationInputsNotReadyError, match="multiple transcript languages"):
        await builder.execute(asset_id)
    explicit = await builder.execute(
        asset_id,
        inputs=RepresentationInputIds(
            video_analysis_id=ids.video_analysis_id, transcript_id=spanish_id
        ),
    )
    assert explicit.transcript_id == spanish_id


@pytest.mark.integration
@pytest.mark.asyncio
async def test_equal_timestamp_order_is_stable(
    level_one: tuple[UUID, RepresentationInputIds],
) -> None:
    asset_id, ids = level_one
    async with SessionLocal() as session:
        segment = await session.scalar(
            select(ContentTranscriptSegment).where(
                ContentTranscriptSegment.transcript_id == ids.transcript_id
            )
        )
        frame = await session.scalar(
            select(ContentVisualOcrFrame).where(
                ContentVisualOcrFrame.ocr_analysis_id == ids.ocr_analysis_id
            )
        )
        assert segment is not None and frame is not None
        segment.start_seconds = Decimal("2.000")
        segment.end_seconds = Decimal("3.000")
        frame.requested_timestamp_seconds = Decimal("2.000")
        await session.commit()
    representation = await BuildContentRepresentation().execute(asset_id)
    timeline = cast(dict[str, Any], representation.evidence)["timeline"]
    assert [event["kind"] for event in timeline] == [
        "cut",
        "transcript_segment",
        "ocr_frame",
    ]
    assert [event["timestamp_seconds"] for event in timeline] == ["2.000"] * 3


@pytest.mark.integration
@pytest.mark.asyncio
async def test_malformed_oversized_transcript_cannot_expand_jsonb_without_bound(
    level_one: tuple[UUID, RepresentationInputIds],
) -> None:
    asset_id, ids = level_one
    async with SessionLocal() as session:
        oversized = ContentTranscript(
            media_asset_id=asset_id,
            origin="manual",
            language="en",
            text="x" * 2_000_001,
            sha256="4" * 64,
        )
        session.add(oversized)
        await session.commit()
        oversized_id = oversized.id
    with pytest.raises(RepresentationInputsNotReadyError, match="evidence exceeds V1 bound"):
        await BuildContentRepresentation().execute(
            asset_id,
            inputs=RepresentationInputIds(
                video_analysis_id=ids.video_analysis_id, transcript_id=oversized_id
            ),
        )
