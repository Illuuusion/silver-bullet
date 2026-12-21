"""PostgreSQL contract tests for durable Level-1 media observations."""

import asyncio
from collections.abc import AsyncIterator, Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from os import environ
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, delete, func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings
from app.content.audio_measurements import (
    AudioTechnicalMeasurementV1,
    MeasureStoredAudioTechnicalMetadata,
    unavailable_audio,
)
from app.content.media_analysis_artifacts import (
    AudioAnalysisInput,
    MediaAnalysisIdentityConflictError,
    MediaAnalysisSourceChangedError,
    MediaAnalysisValidationError,
    PersistLevelOneMediaAnalyses,
    VideoAnalysisInput,
    VisualOcrAnalysisInput,
)
from app.content.media_measurements import (
    MeasureStoredVideoTechnicalMetadata,
    StoredMediaAssetMetadata,
    VideoCutMeasurementV1,
    VideoTechnicalMeasurementV1,
)
from app.content.models import (
    ContentAudioAnalysis,
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
    ContentTranscript,
    ContentVideoAnalysis,
    ContentVideoCut,
    ContentVisualOcrAnalysis,
    ContentVisualOcrFrame,
)
from app.content.visual_ocr import (
    MAX_FRAME_TEXT_BYTES,
    MAX_FRAME_TEXT_CHARS,
    MAX_FRAMES,
    MAX_TOTAL_TEXT_BYTES,
    MAX_TOTAL_TEXT_CHARS,
    ObserveStoredVideoText,
    OcrFrameObservationV1,
    VisualOcrResultV1,
)
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.media_analysis_artifacts import (
    SqlAlchemyMediaAnalysisReadRepository,
)
from app.infrastructure.persistence.media_analysis_uow import SqlAlchemyMediaAnalysisUnitOfWork
from app.social.models import SocialAccount, SocialPlatform
from app.workflows.audio_measurement import AudioMeasurementWorkflowInput
from app.workflows.audio_measurement_activities import MeasureStoredAudioActivities
from app.workflows.media_measurement import MediaMeasurementWorkflowInput
from app.workflows.media_measurement_activities import MeasureStoredVideoTechnicalActivities
from app.workflows.visual_ocr import VisualOcrWorkflowInput
from app.workflows.visual_ocr_activities import VisualOcrActivities

SOURCE_SHA = "a" * 64
OTHER_SHA = "b" * 64


def writer() -> PersistLevelOneMediaAnalyses:
    return PersistLevelOneMediaAnalyses(SqlAlchemyMediaAnalysisUnitOfWork())


@pytest_asyncio.fixture
async def stored_video_asset() -> AsyncIterator[tuple[UUID, UUID]]:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 for real PostgreSQL tests")
    creator_id, account_id, item_id, asset_id = uuid4(), uuid4(), uuid4(), uuid4()
    now = datetime(2026, 9, 26, tzinfo=UTC)
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Level one test"))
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
                storage_key="opaque/level-one-source",
                media_kind=ContentMediaKind.VIDEO,
                content_type="video/mp4",
                byte_size=100,
                sha256=SOURCE_SHA,
            )
        )
        await session.commit()
    try:
        yield asset_id, item_id
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.commit()
        await engine.dispose()


def video_input(
    asset_id: UUID, *, version: int = 2, config: str = "scene-0.30", no_video: bool = False
) -> VideoAnalysisInput:
    return VideoAnalysisInput(
        source_sha256=SOURCE_SHA,
        measurement_version=version,
        config_version=config,
        technical=VideoTechnicalMeasurementV1(
            schema_version=1,
            asset_id=asset_id,
            duration_seconds="10.125",
            width=None if no_video else 1080,
            height=None if no_video else 1920,
            frame_rate=None if no_video else "30000/1001",
            has_video_stream=not no_video,
            has_audio_stream=True,
        ),
        cuts=VideoCutMeasurementV1(
            schema_version=1,
            asset_id=asset_id,
            cut_count=0 if no_video else 2,
            cuts_per_minute=None if no_video else "11.85185185185185185185185185",
            cut_timestamps_seconds=("3.125", "7.500") if version >= 3 and not no_video else (),
        ),
    )


def audio_input(asset_id: UUID, *, no_audio: bool = False, version: int = 1) -> AudioAnalysisInput:
    measured = (
        unavailable_audio(asset_id)
        if no_audio
        else AudioTechnicalMeasurementV1(
            schema_version=1,
            asset_id=asset_id,
            audio_duration_seconds="1.12345678901234567890123456789",
            rms_dbfs="-12.3",
            peak_dbfs="0.0",
            silence_fraction="0.0",
            active_audio_fraction="1.0",
        )
    )
    return AudioAnalysisInput(
        source_sha256=SOURCE_SHA,
        measurement_version=version,
        config_version="v1-silence-50db-0.25s",
        measured=measured,
    )


def ocr_input(
    asset_id: UUID,
    item_id: UUID,
    *,
    no_video: bool = False,
    sampling: int = 1,
    ocr_version: int = 1,
) -> VisualOcrAnalysisInput:
    frames = (
        ()
        if no_video
        else (
            OcrFrameObservationV1(ordinal=0, timestamp_seconds="0.100", recognized_text=""),
            OcrFrameObservationV1(
                ordinal=1, timestamp_seconds="8.100", recognized_text="Hello\nWorld"
            ),
        )
    )
    return VisualOcrAnalysisInput(
        source_sha256=SOURCE_SHA,
        result=VisualOcrResultV1(
            schema_version=1,
            status="no_video" if no_video else "observed",
            asset_id=asset_id,
            content_item_id=item_id,
            frame_sampling_version=sampling,
            ocr_version=ocr_version,
            ocr_runtime_id="tesseract-5.5.3-eng",
            ocr_config_version="v1-psm3-max1920",
            language="eng",
            frames=frames,
        ),
    )


def _computed_asset(asset_id: UUID, item_id: UUID) -> StoredMediaAssetMetadata:
    return StoredMediaAssetMetadata(
        asset_id=asset_id,
        content_item_id=item_id,
        acquisition_state="stored",
        media_kind="video",
        storage_key="opaque/level-one-source",
        content_type="video/mp4",
        byte_size=100,
        sha256=SOURCE_SHA,
        duration_seconds=None,
    )


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("no_video", [False, True])
async def test_video_activity_commits_computed_artifact(
    stored_video_asset: tuple[UUID, UUID],
    no_video: bool,
) -> None:
    asset_id, item_id = stored_video_asset
    computed = video_input(asset_id, version=3, no_video=no_video)

    class Service:
        calls = 0

        async def execute(self, _asset_id: UUID):
            self.calls += 1
            return _computed_asset(asset_id, item_id), computed.technical, computed.cuts

    service = Service()
    activities = MeasureStoredVideoTechnicalActivities(
        cast(MeasureStoredVideoTechnicalMetadata, service)
    )
    data = MediaMeasurementWorkflowInput(content_media_asset_id=asset_id)
    await activities.measure_stored_video_technical(data)
    await activities.measure_stored_video_technical(data)
    saved = await SqlAlchemyMediaAnalysisReadRepository().video(
        asset_id, SOURCE_SHA, 1, 3, "scene-0.30"
    )
    assert saved is not None and saved.status == ("no_video" if no_video else "observed")
    assert saved.cut_timestamps_seconds == (
        () if no_video else (Decimal("3.125"), Decimal("7.500"))
    )
    assert service.calls == 2


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("no_audio", [False, True])
async def test_audio_activity_commits_computed_artifact(
    stored_video_asset: tuple[UUID, UUID],
    no_audio: bool,
) -> None:
    asset_id, item_id = stored_video_asset
    computed = audio_input(asset_id, no_audio=no_audio)

    class Service:
        async def execute(self, _asset_id: UUID):
            return _computed_asset(asset_id, item_id), computed.measured

    activities = MeasureStoredAudioActivities(cast(MeasureStoredAudioTechnicalMetadata, Service()))
    await activities.measure_stored_audio_technical(
        AudioMeasurementWorkflowInput(
            content_media_asset_id=asset_id,
        )
    )
    saved = await SqlAlchemyMediaAnalysisReadRepository().audio(
        asset_id, SOURCE_SHA, 1, 1, "first-audio-samples-silence-50db-0.25s"
    )
    assert saved is not None and saved.status == ("no_audio" if no_audio else "observed")


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("no_video", [False, True])
async def test_ocr_activity_commits_computed_artifact(
    stored_video_asset: tuple[UUID, UUID],
    no_video: bool,
) -> None:
    asset_id, item_id = stored_video_asset
    computed = ocr_input(asset_id, item_id, no_video=no_video)

    class Service:
        async def execute(self, _asset_id: UUID) -> VisualOcrResultV1:
            return replace(computed.result, source_sha256=SOURCE_SHA)

    activities = VisualOcrActivities(cast(ObserveStoredVideoText, Service()))
    await activities.observe_stored_video_text(VisualOcrWorkflowInput(asset_id=asset_id))
    saved = await SqlAlchemyMediaAnalysisReadRepository().ocr(
        asset_id, SOURCE_SHA, 1, 1, 1, "tesseract-5.5.3-eng", "v1-psm3-max1920", "eng"
    )
    assert saved is not None and saved.status == ("no_video" if no_video else "observed")
    assert tuple(frame.requested_timestamp_seconds for frame in saved.frames) == tuple(
        Decimal(frame.timestamp_seconds) for frame in computed.result.frames
    )


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("texts", "accepted"),
    [
        pytest.param(("",) * MAX_FRAMES, True, id="maximum-frame-count"),
        pytest.param(("",) * (MAX_FRAMES + 1), False, id="over-frame-count"),
        pytest.param(("x" * MAX_FRAME_TEXT_CHARS,), True, id="exact-frame-chars"),
        pytest.param(("x" * (MAX_FRAME_TEXT_CHARS + 1),), False, id="over-frame-chars"),
        pytest.param(("é" * (MAX_FRAME_TEXT_BYTES // 2),), True, id="exact-frame-bytes"),
        pytest.param(("€" * 1334,), False, id="multibyte-over-frame-bytes"),
        pytest.param(("x" * 1000,) * MAX_FRAMES, True, id="exact-total-chars"),
        pytest.param(
            ("x" * 1000,) * (MAX_FRAMES - 1) + ("x" * 1001,),
            False,
            id="over-total-chars",
        ),
        pytest.param(("é" * 1000,) * 16, True, id="exact-total-bytes"),
        pytest.param(("é" * 1000,) * 16 + ("é",), False, id="multibyte-over-total-bytes"),
        pytest.param(("",), True, id="blank-text"),
        pytest.param(("Hello\nWorld",), True, id="ordinary-text"),
        pytest.param(("x" * 32001,), False, id="reviewer-adversarial-payload"),
    ],
)
async def test_ocr_bounds_at_persistence_boundary(
    stored_video_asset: tuple[UUID, UUID], texts: tuple[str, ...], accepted: bool
) -> None:
    asset_id, item_id = stored_video_asset
    assert MAX_TOTAL_TEXT_CHARS == 30000
    assert MAX_TOTAL_TEXT_BYTES == 32000
    frames = tuple(
        OcrFrameObservationV1(
            ordinal=index, timestamp_seconds=str(index + 1), recognized_text=value
        )
        for index, value in enumerate(texts)
    )
    data = ocr_input(asset_id, item_id)
    data = replace(data, result=replace(data.result, frames=frames))
    if accepted:
        saved = await writer().ocr(data)
        assert tuple(frame.recognized_text for frame in saved.frames) == texts
    else:
        with pytest.raises(MediaAnalysisValidationError):
            await writer().ocr(data)
    async with SessionLocal() as session:
        parent_count = await session.scalar(
            select(func.count())
            .select_from(ContentVisualOcrAnalysis)
            .where(ContentVisualOcrAnalysis.media_asset_id == asset_id)
        )
        child_count = await session.scalar(
            select(func.count())
            .select_from(ContentVisualOcrFrame)
            .join(
                ContentVisualOcrAnalysis,
                ContentVisualOcrFrame.ocr_analysis_id == ContentVisualOcrAnalysis.id,
            )
            .where(ContentVisualOcrAnalysis.media_asset_id == asset_id)
        )
    assert parent_count == int(accepted)
    assert child_count == (len(texts) if accepted else 0)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_video_identity_versions_source_and_concurrency(
    stored_video_asset: tuple[UUID, UUID],
) -> None:
    asset_id, _ = stored_video_asset
    first = await writer().video(video_input(asset_id))
    again = await writer().video(video_input(asset_id))
    newer = await writer().video(video_input(asset_id, version=3))
    other_config = await writer().video(video_input(asset_id, config="scene-0.35"))
    absent = await writer().video(video_input(asset_id, version=4, no_video=True))
    assert again == first
    assert len({first.id, newer.id, other_config.id, absent.id}) == 4
    assert first.status == "observed" and first.frame_rate == "30000/1001"
    assert first.cut_timestamps_seconds == ()
    assert newer.cut_timestamps_seconds == (Decimal("3.125"), Decimal("7.500"))
    assert first.duration_seconds == Decimal("10.125")
    assert absent.status == "no_video" and absent.duration_seconds == Decimal("10.125")
    assert absent.has_audio_stream
    assert (
        await SqlAlchemyMediaAnalysisReadRepository().video(
            asset_id, SOURCE_SHA, 1, 2, "scene-0.30"
        )
        == first
    )
    with pytest.raises(MediaAnalysisIdentityConflictError):
        await writer().video(
            replace(video_input(asset_id), cuts=replace(video_input(asset_id).cuts, cut_count=3))
        )
    with pytest.raises(MediaAnalysisValidationError, match="require video measurement version 3"):
        await writer().video(
            replace(
                video_input(asset_id),
                cuts=replace(video_input(asset_id).cuts, cut_timestamps_seconds=("3.125",)),
            )
        )
    with pytest.raises(MediaAnalysisSourceChangedError):
        await writer().video(replace(video_input(asset_id, version=5), source_sha256=OTHER_SHA))
    concurrent = await asyncio.gather(
        *(writer().video(video_input(asset_id, version=6)) for _ in range(4))
    )
    assert len({row.id for row in concurrent}) == 1
    async with SessionLocal() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(ContentVideoAnalysis)
            .where(ContentVideoAnalysis.media_asset_id == asset_id)
        )
    assert count == 5
    async with SessionLocal() as session:
        cut_count = await session.scalar(select(func.count()).select_from(ContentVideoCut))
    assert cut_count == 4
    async with SessionLocal() as session:
        await session.execute(
            update(ContentMediaAsset)
            .where(ContentMediaAsset.id == asset_id)
            .values(sha256=OTHER_SHA)
        )
        await session.commit()
    with pytest.raises(MediaAnalysisSourceChangedError):
        await writer().video(video_input(asset_id, version=7))
    # Historic exact-byte artifact remains addressable despite a later asset metadata change.
    assert (
        await SqlAlchemyMediaAnalysisReadRepository().video(
            asset_id, SOURCE_SHA, 1, 2, "scene-0.30"
        )
        == first
    )


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "timestamps",
    [("1",), ("3", "3"), ("-1", "2"), ("2", "11"), ("NaN", "4")],
)
async def test_video_cut_timestamp_contract_rejects_invalid_sequences(
    stored_video_asset: tuple[UUID, UUID],
    timestamps: tuple[str, ...],
) -> None:
    asset_id, _ = stored_video_asset
    data = video_input(asset_id, version=3)
    with pytest.raises(MediaAnalysisValidationError):
        await writer().video(
            replace(
                data,
                cuts=replace(
                    data.cuts,
                    cut_timestamps_seconds=timestamps,
                ),
            )
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_audio_observed_absent_zero_precision_and_stale_source(
    stored_video_asset: tuple[UUID, UUID],
) -> None:
    asset_id, _ = stored_video_asset
    observed = await writer().audio(audio_input(asset_id))
    assert observed.status == "observed"
    assert observed.audio_duration_seconds == Decimal("1.12345678901234567890123456789")
    assert observed.peak_dbfs == Decimal("0.0")
    assert observed.silence_fraction == Decimal("0.0")
    assert await writer().audio(audio_input(asset_id)) == observed
    absent = await writer().audio(audio_input(asset_id, no_audio=True, version=2))
    assert absent.status == "no_audio" and absent.audio_duration_seconds is None
    assert absent.silence_fraction is None
    silent = await writer().audio(
        replace(
            audio_input(asset_id, version=3),
            measured=replace(
                audio_input(asset_id).measured,
                rms_dbfs=None,
                peak_dbfs=None,
                silence_fraction="1.0",
                active_audio_fraction="0.0",
            ),
        )
    )
    assert silent.status == "observed" and silent.rms_dbfs is None
    assert silent.active_audio_fraction == Decimal(0)
    concurrent = await asyncio.gather(
        *(writer().audio(audio_input(asset_id, version=4)) for _ in range(3))
    )
    assert len({row.id for row in concurrent}) == 1
    assert (
        await SqlAlchemyMediaAnalysisReadRepository().audio(
            asset_id, SOURCE_SHA, 1, 1, "v1-silence-50db-0.25s"
        )
        == observed
    )
    with pytest.raises(MediaAnalysisValidationError):
        await writer().audio(
            replace(
                audio_input(asset_id, version=5),
                measured=replace(
                    audio_input(asset_id).measured,
                    audio_duration_seconds=None,
                ),
            )
        )
    with pytest.raises(MediaAnalysisSourceChangedError):
        await writer().audio(replace(audio_input(asset_id, version=6), source_sha256=OTHER_SHA))


@pytest.mark.integration
@pytest.mark.asyncio
async def test_ocr_frames_blank_absence_identity_and_concurrency(
    stored_video_asset: tuple[UUID, UUID],
) -> None:
    asset_id, item_id = stored_video_asset
    first = await writer().ocr(ocr_input(asset_id, item_id))
    assert first.status == "observed"
    assert [frame.ordinal for frame in first.frames] == [0, 1]
    assert [frame.requested_timestamp_seconds for frame in first.frames] == [
        Decimal("0.100"),
        Decimal("8.100"),
    ]
    assert [frame.recognized_text for frame in first.frames] == ["", "Hello\nWorld"]
    assert await writer().ocr(ocr_input(asset_id, item_id)) == first
    changed_sampling = await writer().ocr(ocr_input(asset_id, item_id, sampling=2))
    changed_ocr = await writer().ocr(ocr_input(asset_id, item_id, ocr_version=2))
    no_video = await writer().ocr(ocr_input(asset_id, item_id, no_video=True, sampling=3))
    assert len({first.id, changed_sampling.id, changed_ocr.id, no_video.id}) == 4
    assert no_video.status == "no_video" and no_video.frames == ()
    assert (
        await SqlAlchemyMediaAnalysisReadRepository().ocr(
            asset_id, SOURCE_SHA, 1, 1, 1, "tesseract-5.5.3-eng", "v1-psm3-max1920", "eng"
        )
        == first
    )
    with pytest.raises(MediaAnalysisIdentityConflictError):
        altered = replace(
            ocr_input(asset_id, item_id).result,
            frames=(
                OcrFrameObservationV1(
                    ordinal=0, timestamp_seconds="0.100", recognized_text="changed"
                ),
                OcrFrameObservationV1(
                    ordinal=1, timestamp_seconds="8.100", recognized_text="Hello\nWorld"
                ),
            ),
        )
        await writer().ocr(replace(ocr_input(asset_id, item_id), result=altered))
    concurrent = await asyncio.gather(
        *(writer().ocr(ocr_input(asset_id, item_id, sampling=4)) for _ in range(3))
    )
    assert len({row.id for row in concurrent}) == 1
    async with SessionLocal() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ContentVisualOcrAnalysis)
                .where(ContentVisualOcrAnalysis.media_asset_id == asset_id)
            )
            == 5
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ContentVisualOcrFrame)
                .where(ContentVisualOcrFrame.ocr_analysis_id == first.id)
            )
            == 2
        )
    with pytest.raises(MediaAnalysisSourceChangedError):
        await writer().ocr(
            replace(ocr_input(asset_id, item_id, sampling=5), source_sha256=OTHER_SHA)
        )
    with pytest.raises(MediaAnalysisSourceChangedError):
        await writer().ocr(
            replace(
                ocr_input(asset_id, item_id, sampling=5),
                result=replace(
                    ocr_input(asset_id, item_id, sampling=5).result,
                    content_item_id=uuid4(),
                ),
            )
        )


@dataclass(frozen=True)
class MigrationDatabase:
    url: str
    sessions: async_sessionmaker[AsyncSession]
    engine: AsyncEngine


@pytest_asyncio.fixture
async def isolated_migration_db() -> AsyncIterator[MigrationDatabase]:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 for real PostgreSQL tests")
    name = f"stage85a_{uuid4().hex}"
    url = (
        make_url(get_settings().database_url)
        .set(database=name)
        .render_as_string(hide_password=False)
    )
    admin_url = make_url(get_settings().database_url).set(
        drivername="postgresql+psycopg", database="postgres"
    )
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        admin.dispose()
    db_engine = create_async_engine(url)
    database = MigrationDatabase(
        url, async_sessionmaker(db_engine, expire_on_commit=False), db_engine
    )
    try:
        with migration_url(url):
            command.upgrade(alembic_config(), "head")
        yield database
    finally:
        await db_engine.dispose()
        admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            with admin.connect() as connection:
                connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        finally:
            admin.dispose()


def alembic_config() -> Config:
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    return config


@contextmanager
def migration_url(url: str) -> Generator[None]:
    previous = environ.get("APP_DATABASE_URL")
    environ["APP_DATABASE_URL"] = url
    get_settings.cache_clear()
    try:
        yield
    finally:
        if previous is None:
            environ.pop("APP_DATABASE_URL", None)
        else:
            environ["APP_DATABASE_URL"] = previous
        get_settings.cache_clear()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_0027_upgrade_preserves_existing_level_one_rows(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0026_level_one_media_analyses")
    creator_id, account_id, item_id, asset_id = (uuid4() for _ in range(4))
    async with db.sessions() as session:
        from historical_content_fixture import insert_historical_content

        await insert_historical_content(
            session, creator_id=creator_id, account_id=account_id,
            item_id=item_id, fetched_at=datetime.now(UTC),
        )
        await session.execute(
            text(
                "INSERT INTO content_media_assets "
                "(id, content_item_id, acquisition_state, storage_key, media_kind, "
                "content_type, byte_size, sha256) "
                "VALUES (:id, :item_id, 'stored', :storage_key, 'video', 'video/mp4', 1, :sha)"
            ),
            {
                "id": asset_id,
                "item_id": item_id,
                "storage_key": "opaque/pre-0027",
                "sha": SOURCE_SHA,
            },
        )
        session.add(
            ContentVideoAnalysis(
                media_asset_id=asset_id,
                source_sha256=SOURCE_SHA,
                schema_version=1,
                measurement_version=2,
                config_version="scene-0.30",
                status="observed",
                duration_seconds=Decimal(10),
                width=320,
                height=240,
                frame_rate="25/1",
                has_video_stream=True,
                has_audio_stream=False,
                cut_count=2,
                cuts_per_minute=Decimal(12),
            )
        )
        session.add(
            ContentAudioAnalysis(
                media_asset_id=asset_id,
                source_sha256=SOURCE_SHA,
                schema_version=1,
                measurement_version=1,
                config_version="v1",
                status="no_audio",
            )
        )
        session.add(
            ContentVisualOcrAnalysis(
                media_asset_id=asset_id,
                source_sha256=SOURCE_SHA,
                schema_version=1,
                frame_sampling_version=1,
                ocr_version=1,
                ocr_runtime_id="fixture",
                ocr_config_version="v1",
                language="eng",
                status="no_video",
            )
        )
        await session.commit()
    with migration_url(db.url):
        command.upgrade(alembic_config(), "head")
    async with db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(ContentVideoAnalysis)) == 1
        assert await session.scalar(select(func.count()).select_from(ContentAudioAnalysis)) == 1
        assert await session.scalar(select(func.count()).select_from(ContentVisualOcrAnalysis)) == 1
        assert await session.scalar(select(func.count()).select_from(ContentVideoCut)) == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_migration_round_trip_preserves_transcript_and_guards_artifacts(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    now = datetime(2026, 9, 26, tzinfo=UTC)
    creator_id, account_id, item_id, asset_id, transcript_id = (uuid4() for _ in range(5))
    async with db.sessions() as session:
        session.add(Creator(id=creator_id, display_name="Migration fixture"))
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
                storage_key="opaque/migration",
                media_kind=ContentMediaKind.VIDEO,
                content_type="video/mp4",
                byte_size=1,
                sha256=SOURCE_SHA,
            )
        )
        session.add(
            ContentTranscript(
                id=transcript_id,
                media_asset_id=asset_id,
                language="en",
                text="unchanged",
                sha256=OTHER_SHA,
            )
        )
        await session.commit()
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0025_transcript_stt_foundation")
    async with db.sessions() as session:
        assert (
            await session.scalar(
                text("SELECT text FROM content_transcripts WHERE id = :id"), {"id": transcript_id}
            )
            == "unchanged"
        )
        assert await session.scalar(text("SELECT to_regclass('content_video_analyses')")) is None
    with migration_url(db.url):
        command.upgrade(alembic_config(), "0027")
    async with db.sessions() as session:
        frame_constraints = set(
            await session.scalars(
                text(
                    "SELECT conname FROM pg_constraint "
                    "WHERE conrelid = 'content_visual_ocr_frames'::regclass"
                )
            )
        )
        assert "ck_content_visual_ocr_frames_ocr_frame_text_chars" in frame_constraints
        assert "ck_content_visual_ocr_frames_ocr_frame_text_bytes" in frame_constraints
        assert (
            await session.scalar(
                text("SELECT text FROM content_transcripts WHERE id = :id"), {"id": transcript_id}
            )
            == "unchanged"
        )
        historic_video = ContentVideoAnalysis(
            media_asset_id=asset_id,
            source_sha256=SOURCE_SHA,
            schema_version=1,
            measurement_version=2,
            config_version="v2",
            status="no_video",
            has_video_stream=False,
            has_audio_stream=False,
            cut_count=0,
        )
        session.add(historic_video)
        await session.commit()
        current_revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
    with migration_url(db.url), pytest.raises(RuntimeError, match="cannot downgrade"):
        command.downgrade(alembic_config(), "0025_transcript_stt_foundation")
    async with db.sessions() as session:
        assert (
            await session.scalar(text("SELECT version_num FROM alembic_version"))
            == current_revision
        )
        assert await session.scalar(select(func.count()).select_from(ContentAudioAnalysis)) == 0
    async with db.sessions() as session:
        session.add(
            ContentVideoCut(
                video_analysis_id=historic_video.id,
                ordinal=0,
                timestamp_seconds=Decimal("0.5"),
            )
        )
        await session.commit()
    with migration_url(db.url), pytest.raises(RuntimeError, match="cut timestamps exist"):
        command.downgrade(alembic_config(), "0026_level_one_media_analyses")
