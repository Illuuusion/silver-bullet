"""Security provisioning only in the per-test synthetic migration database."""

from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from test_media_analysis_artifacts_integration import MigrationDatabase


async def install(db: MigrationDatabase, owner: UUID) -> tuple[AsyncEngine, str, str]:
    suffix = uuid4().hex
    reader, revoker = f"view_{suffix}", f"revoke_{suffix}"
    ddl = (
        (Path(__file__).parents[2] / "tools/pilot/read-only/session-revocation.sql")
        .read_text()
        .replace("__OWNER_UUID__", str(owner))
        .replace("sb_view_copy", reader)
        .replace("sb_session_revoker", revoker)
    )
    async with db.engine.begin() as conn:
        await conn.execute(text(f"CREATE ROLE {reader} LOGIN PASSWORD 'synthetic-only'"))
        await conn.execute(text(f"REVOKE ALL ON DATABASE {make_url(db.url).database} FROM PUBLIC"))
        await conn.execute(
            text(f"GRANT CONNECT ON DATABASE {make_url(db.url).database} TO {reader}")
        )
        await conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {reader}"))
        await conn.execute(text("REVOKE ALL ON SCHEMA public FROM PUBLIC"))
        await conn.execute(
            text(
                "GRANT SELECT ON analysis_executions,content_audio_analyses,content_briefs,"
                "content_items,"
                "content_media_assets,content_representations,content_transcripts,content_video_analyses,"
                "content_visual_ocr_analyses,creators,decision_dispositions,decision_execution_deviations,"
                "decision_executions,decision_outcome_evaluations,decision_refreshes,decisions,"
                "metric_snapshots,outbox_events,pilot_access,recent_content_imports,reel_profiles,"
                "social_accounts,social_connections,studio_jobs,studio_notes,studio_script_revisions,"
                f"user_sessions,users,workspace_account_preferences TO {reader}"
            )
        )
        raw = await conn.get_raw_connection()
        driver = raw.driver_connection
        assert driver is not None
        await driver.execute(ddl)
    engine = create_async_engine(
        make_url(db.url).set(username=reader, password="synthetic-only"), hide_parameters=True
    )
    return engine, reader, revoker


async def uninstall(db: MigrationDatabase, engine: AsyncEngine, reader: str, revoker: str) -> None:
    await engine.dispose()
    async with db.engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA sb_session_control CASCADE"))
        for role in (reader, revoker):
            await conn.execute(text(f"DROP OWNED BY {role}"))
            await conn.execute(text(f"DROP ROLE {role}"))
