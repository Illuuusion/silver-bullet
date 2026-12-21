"""Real PostgreSQL proof of Stage 9 authority and bounded transcript-history work."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import event, select, text
from sqlalchemy.engine import Connection

from app.content.models import (
    ContentMediaAsset,
    ContentTranscript,
    ContentVideoAnalysis,
    ContentVideoCut,
)
from app.infrastructure.persistence.content_representations import (
    ContentRepresentationInputSelector,
    prepare_representation_inputs,
)
from app.infrastructure.persistence.representation_assembly import ensure_representation_assembly
from app.infrastructure.persistence.representation_transcripts import (
    select_representation_transcript,
    transcript_language_query,
    transcript_winner_query,
)
from app.infrastructure.persistence.transcript_evidence_selection import (
    selected_transcript_predicate,
)
from test_creator_workspace_integration import mock_mode as mock_mode
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
)
from test_media_analysis_artifacts_integration import isolated_migration_db as isolated_migration_db
from test_representation_assembly_integration import (
    dispatcher,
    intents,
    reader,
    ready,
    representations,
    source,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("missing", ["video", "duration", "zero", "cuts", "version", "source"])
async def test_canonical_missing_prerequisites_are_not_ready(
    isolated_migration_db: MigrationDatabase,
    missing: str,
) -> None:
    db = isolated_migration_db
    _, _, asset_id, _ = await source(db)
    async with db.sessions.begin() as session:
        if missing != "video":
            session.add(
                ContentVideoAnalysis(
                    media_asset_id=asset_id,
                    source_sha256="b" * 64 if missing == "source" else "a" * 64,
                    schema_version=1,
                    measurement_version=2 if missing == "version" else 3,
                    config_version="scene-0.30",
                    status="observed",
                    has_video_stream=True,
                    has_audio_stream=False,
                    cut_count=1 if missing == "cuts" else 0,
                    duration_seconds=None
                    if missing == "duration"
                    else Decimal(0 if missing == "zero" else 4),
                )
            )
            await session.flush()
        asset = await session.get(ContentMediaAsset, asset_id, with_for_update=True)
        plan = await prepare_representation_inputs(session, asset_id, asset)
        assert plan.status == "NOT_READY" and plan.error is not None
        assert (await ensure_representation_assembly(session, asset_id)).status == "NOT_READY"
    assert not await intents(db) and not await representations(db)


async def test_canonical_invalid_cut_parks_without_losing_artifact_transaction(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    actor, _, asset_id, _ = await source(db)
    async with db.sessions.begin() as session:
        video = ContentVideoAnalysis(
            media_asset_id=asset_id,
            source_sha256="a" * 64,
            schema_version=1,
            measurement_version=3,
            config_version="scene-0.30",
            status="observed",
            duration_seconds=Decimal(4),
            has_video_stream=True,
            has_audio_stream=False,
            cut_count=1,
        )
        session.add(video)
        await session.flush()
        session.add(
            ContentVideoCut(video_analysis_id=video.id, ordinal=0, timestamp_seconds=Decimal(5))
        )
        await session.flush()
        asset = await session.get(ContentMediaAsset, asset_id, with_for_update=True)
        plan = await prepare_representation_inputs(session, asset_id, asset)
        assert plan.status == "INVALID" and plan.inputs is not None
        assert (await ensure_representation_assembly(session, asset_id)).status == "QUEUED"
    assert not await dispatcher(db).dispatch_once()
    assert (await reader(db).execute(actor)).analysis.failed_count == 1
    assert not await representations(db)


async def old_winner(db: MigrationDatabase, asset_id: UUID) -> UUID | None:
    async with db.sessions() as session:
        return await session.scalar(
            select(ContentTranscript.id)
            .where(
                ContentTranscript.media_asset_id == asset_id,
                selected_transcript_predicate(),
            )
            .order_by(ContentTranscript.created_at.desc(), ContentTranscript.id.desc())
            .limit(1)
        )


async def test_exact_transcript_precedence_ties_empty_and_language_ambiguity(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    _, _, asset_id, _ = await source(db)
    now = datetime.now(UTC)

    async def add(
        origin: str,
        language: str | None,
        body: str,
        version: int | None,
        model: str | None,
        config: str | None,
        created: datetime,
    ) -> UUID:
        async with db.sessions.begin() as session:
            row = ContentTranscript(
                media_asset_id=asset_id,
                origin=origin,
                language=language,
                text=body,
                sha256=uuid4().hex * 2,
                stt_version=version,
                model_id=model,
                config_version=config,
                created_at=created,
            )
            session.add(row)
            await session.flush()
            return row.id

    async def assert_winner(expected: UUID) -> None:
        async with db.sessions() as session:
            assert await select_representation_transcript(session, asset_id) == expected
        assert await old_winner(db, asset_id) == expected

    empty = await add("stt", None, "", 9, "z", "z", now)
    async with db.sessions() as session:
        assert await select_representation_transcript(session, asset_id) == empty
    low = await add("stt", "en", "low", 1, "z", "z", now + timedelta(days=1))
    await assert_winner(low)  # successful text outranks newer empty STT
    high = await add("stt", "en", "high", 2, "a", "a", now - timedelta(days=1))
    await assert_winner(high)  # producer version outranks creation time
    model = await add("stt", "en", "model", 2, "b", "a", now - timedelta(days=2))
    await assert_winner(model)
    config = await add("stt", "en", "config", 2, "b", "b", now - timedelta(days=3))
    await assert_winner(config)
    manual = await add("manual", "en", "manual", None, None, None, now - timedelta(days=4))
    await assert_winner(manual)  # manual precedence is independent of creation time
    tie = await add("manual", "en", "tie", None, None, None, now - timedelta(days=4))
    await assert_winner(max(manual, tie))
    latest = await add("manual", "en", "latest", None, None, None, now)
    await assert_winner(latest)
    await add("stt", "es", "hola", 3, "a", "a", now)
    await ready(db, asset_id)
    async with db.sessions.begin() as session:
        asset = await session.get(ContentMediaAsset, asset_id, with_for_update=True)
        assert (await prepare_representation_inputs(session, asset_id, asset)).status == "NOT_READY"


async def test_30000_transcripts_use_bounded_index_probes_and_one_body(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    _, _, asset_id, _ = await source(db)
    await ready(db, asset_id)
    async with db.sessions.begin() as session:
        await session.execute(
            text("""
            INSERT INTO content_transcripts
              (id, media_asset_id, origin, language, text, sha256, stt_version, model_id,
               config_version, created_at)
            SELECT gen_random_uuid(), :asset,
                   CASE WHEN kind = 'empty' THEN 'stt' ELSE kind END,
                   CASE WHEN kind = 'empty' THEN NULL ELSE 'en' END,
                   CASE WHEN kind = 'empty' THEN '' ELSE repeat('body ', 1000) END,
                   md5(kind || g::text) || md5(kind || g::text),
                   CASE WHEN kind = 'manual' THEN NULL ELSE g END,
                   CASE WHEN kind = 'manual' THEN NULL ELSE 'history' END,
                   CASE WHEN kind = 'manual' THEN NULL ELSE kind END,
                   TIMESTAMPTZ '2026-01-01' + g * interval '1 second'
            FROM generate_series(1,10000) g CROSS JOIN
                 (VALUES ('manual'), ('stt'), ('empty')) kinds(kind)
        """),
            {"asset": asset_id},
        )
    # VACUUM outside a transaction provides realistic index-only visibility.
    async with db.engine.connect() as connection:
        connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
        await connection.execute(text("VACUUM ANALYZE content_transcripts"))
    expected = await old_winner(db, asset_id)
    queries: list[str] = []

    def captured(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _many: object,
    ) -> None:
        if "content_transcripts" in statement:
            queries.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", captured)
    try:
        async with db.sessions.begin() as session:
            ids = await ContentRepresentationInputSelector().select(session, asset_id)
            assert ids.transcript_id == expected
            assert not any(
                isinstance(row, ContentTranscript) for row in session.identity_map.values()
            )
            queries.clear()
            asset = await session.get(ContentMediaAsset, asset_id, with_for_update=True)
            plan = await prepare_representation_inputs(session, asset_id, asset)
            assert plan.status == "READY" and plan.inputs is not None
            assert plan.inputs.transcript_id == expected
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", captured)
    body_queries = [q for q in queries if "content_transcripts.text" in q.split("FROM", 1)[0]]
    assert len(body_queries) == 1
    assert all("LIMIT" in q for q in queries if q not in body_queries)
    report: dict[str, Any] = {}
    async with db.sessions() as session:
        shapes = {
            "manual_language": transcript_language_query(asset_id, "manual"),
            "manual_second_language": transcript_language_query(asset_id, "manual", after="en"),
            "stt_language": transcript_language_query(asset_id, "stt"),
            "stt_second_language": transcript_language_query(asset_id, "stt", after="en"),
            "manual_winner": transcript_winner_query(asset_id, "manual", "en"),
            "stt_winner": transcript_winner_query(asset_id, "stt", "en"),
            "empty_winner": transcript_winner_query(asset_id, "empty"),
        }
        for label, query in shapes.items():
            compiled = str(
                query.compile(db.engine.sync_engine, compile_kwargs={"literal_binds": True})
            )
            result = await session.scalar(
                text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + compiled)
            )
            tree = result[0]["Plan"]
            scan = tree["Plans"][0]
            assert tree["Node Type"] == "Limit" and tree["Actual Rows"] <= 1
            assert "Index" in scan["Node Type"] and scan["Actual Rows"] <= 1
            assert scan.get("Rows Removed by Filter", 0) == 0
            assert scan["Index Name"].startswith("representation_transcript_")
            report[label] = tree
    Path("/private/tmp/stage16d-transcript-plans.json").write_text(
        json.dumps(
            {
                "history_rows": 30000,
                "selector_body_rows": 0,
                "preparation_body_rows": 1,
                "plans": report,
            },
            indent=2,
        )
    )


async def test_transcript_index_migration_roundtrip_preserves_data(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    _, _, asset_id, _ = await source(db)
    async with db.sessions.begin() as session:
        row = ContentTranscript(
            media_asset_id=asset_id, language="en", text="preserved", sha256="c" * 64
        )
        session.add(row)
        await session.flush()
        transcript_id = row.id

    # Exercise this index-only revision, rather than downgrading unrelated newer
    # lifecycle history created by the canonical source fixture.
    def roundtrip(connection: Connection) -> None:
        revision = ScriptDirectory.from_config(alembic_config()).get_revision(
            "0046_representation_transcript_selection"
        )
        assert revision is not None
        with Operations.context(MigrationContext.configure(connection)):
            revision.module.downgrade()
            assert (
                connection.scalar(
                    text("""
                SELECT count(*) FROM pg_indexes WHERE schemaname = 'public'
                  AND indexname LIKE 'representation_transcript_%'
            """)
                )
                == 0
            )
            revision.module.upgrade()
            assert (
                connection.scalar(
                    text("""
                SELECT count(*) FROM pg_indexes WHERE schemaname = 'public'
                  AND indexname LIKE 'representation_transcript_%'
            """)
                )
                == 3
            )

    async with db.engine.begin() as connection:
        await connection.run_sync(roundtrip)
    async with db.sessions() as session:
        assert (
            await session.scalar(
                select(ContentTranscript.text).where(ContentTranscript.id == transcript_id)
            )
            == "preserved"
        )
