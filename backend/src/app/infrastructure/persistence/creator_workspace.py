"""Bounded read-only account projection. No provider or Temporal calls."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import Boolean, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.analysis_retry import RetryOutcome
from app.creators.workspace import (
    CreatorWorkspace,
    WorkspaceAnalysis,
    WorkspaceContent,
    WorkspaceImport,
    WorkspaceResults,
    workspace_state,
)
from app.decision.decision import DecisionStatus
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.analysis_retry import eligibility, source_token
from app.infrastructure.persistence.content_representations import (
    CURRENT_REPRESENTATION_INPUT_PARAMETERS,
    CURRENT_REPRESENTATION_INPUTS_SQL,
)
from app.infrastructure.persistence.creator_decision_views import GetCreatorDecisionView
from app.infrastructure.persistence.decision_refresh import DECISION_PREPARING_SQL
from app.infrastructure.publication_urls import safe_reel_permalink
from app.social.application.browser_connections import BrowserConnectionStatus, ConnectionActor
from app.social.import_models import RecentContentImport
from app.social.models import SocialAccount


# Bounded recent canonical content is the denominator, independent of ImportRun.created
# and queued_for_analysis. LATERAL subqueries cannot multiply item counts.
def content_status_query(*, single: bool = False):
    recent_filter = "AND id = :content" if single else ""
    current_inputs = CURRENT_REPRESENTATION_INPUTS_SQL.replace(
        "WHERE c.id = ANY(:ids)", "WHERE c.id IN (SELECT id FROM recent)"
    )
    return text(
        """
WITH recent AS (
    SELECT id, kind, left(caption, 280) AS caption, published_at, permalink
    FROM content_items WHERE social_account_id = :account
    """
        + recent_filter
        + """
    ORDER BY published_at DESC NULLS LAST, id DESC LIMIT 50
), current_inputs AS (
"""
        + current_inputs
        + """
)
SELECT c.id AS content_id, c.kind, c.caption, c.published_at, c.permalink,
       a.id AS asset_id, a.source_revision, a.sha256, r.completed_at,
       coalesce(w.active, false) AS active,
       coalesce(w.permanent, false) AS permanent,
       coalesce(w.recoverable, false) AS recoverable,
       coalesce(w.generation, 0) AS generation,
       coalesce(w.retry_stages, '[]'::jsonb) AS retry_stages,
       CASE WHEN r.completed_at IS NOT NULL THEN 'completed'
            WHEN w.failed THEN 'failed'
            WHEN w.running THEN 'running'
            WHEN w.pending THEN 'queued'
            ELSE 'waiting' END AS analysis_state,
       CASE WHEN r.completed_at IS NOT NULL THEN NULL
            WHEN w.acquisition_failed THEN 'acquisition'
            WHEN w.failed THEN 'analysis' ELSE NULL END AS failure_category
FROM recent c
LEFT JOIN current_inputs i ON i.id = c.id
LEFT JOIN LATERAL (
    SELECT id, source_revision, sha256, acquisition_state
    FROM content_media_assets WHERE content_item_id = c.id AND media_kind = 'video'
    ORDER BY created_at DESC, id DESC LIMIT 1
) a ON true
LEFT JOIN LATERAL (
    SELECT max(coalesce(available_at, created_at)) AS completed_at
    FROM content_representations
    WHERE media_asset_id = a.id AND source_sha256 = a.sha256
      AND schema_version = 1 AND representation_version = 1
      AND video_analysis_id = i.video_id
      AND transcript_id IS NOT DISTINCT FROM coalesce(i.manual_id, i.stt_id, i.empty_id)
      AND audio_analysis_id IS NOT DISTINCT FROM i.audio_id
      AND ocr_analysis_id IS NOT DISTINCT FROM i.ocr_id
      AND i.manual_second IS NULL AND i.stt_second IS NULL
      AND (i.manual_language IS NULL OR i.stt_language IS NULL
           OR i.manual_language = i.stt_language)
      AND a.acquisition_state = 'stored'
      AND coalesce(available_at, created_at) <= clock_timestamp()
) r ON true
LEFT JOIN LATERAL (
    WITH executions AS (
        SELECT DISTINCT ON (stage) stage, state, failure_category, generation
        FROM analysis_executions
        WHERE asset_id = a.id AND source_revision = a.source_revision
        ORDER BY stage, generation DESC, started_at DESC, execution_key DESC
    ), intents AS (
        SELECT DISTINCT ON (event_type) event_type, dispatched_at, last_error,
               coalesce((payload->>'generation')::int, 0) AS generation
        FROM outbox_events WHERE aggregate_id = a.id AND event_type LIKE 'media.%'
          AND (payload->>'source_revision' IS NULL
               OR payload->>'source_revision' = a.source_revision::text)
          AND (payload->>'source_sha256' IS NULL OR payload->>'source_sha256' = a.sha256)
        ORDER BY event_type, coalesce((payload->>'generation')::int, 0) DESC,
                 created_at DESC, id DESC
    ), stages AS (
        SELECT s.stage, CASE WHEN coalesce(q.generation,0) > coalesce(e.generation,0)
                     THEN NULL ELSE e.state END AS state,
               e.failure_category, q.last_error,
               greatest(coalesce(e.generation, 0), coalesce(q.generation, 0)) AS generation,
               e.state = 'running' AND coalesce(e.generation,0) >= coalesce(q.generation,0)
              AS running,
               q.last_error LIKE 'permanent:%' AS parked,
               q.last_error IS DISTINCT FROM 'permanent:invalid_prerequisites'
                 AND coalesce(q.last_error, '') NOT LIKE 'permanent:%'
                 AND (q.dispatched_at IS NULL AND q.event_type IS NOT NULL
                      OR q.generation > 0 AND q.generation > coalesce(e.generation, -1)) AS pending,
               CASE s.stage
               WHEN 'acquisition' THEN a.acquisition_state = 'stored'
               WHEN 'video' THEN EXISTS (SELECT 1 FROM content_video_analyses v
                 WHERE v.media_asset_id = a.id AND v.source_sha256 = a.sha256
                 AND v.schema_version = 1 AND v.measurement_version = 3
                 AND v.config_version = 'scene-0.30')
               WHEN 'audio' THEN EXISTS (SELECT 1 FROM content_audio_analyses v
                 WHERE v.media_asset_id = a.id AND v.source_sha256 = a.sha256
                 AND v.schema_version = 1 AND v.measurement_version = 1
                 AND v.config_version = 'first-audio-samples-silence-50db-0.25s')
               WHEN 'transcript' THEN EXISTS (SELECT 1 FROM content_transcripts v
                 WHERE v.media_asset_id = a.id AND v.origin = 'stt'
                 AND v.stt_version = 1 AND v.model_id = 'whisper.cpp-tiny.en'
                 AND v.config_version = 'v1-sns-cpu')
               WHEN 'ocr' THEN EXISTS (SELECT 1 FROM content_visual_ocr_analyses v
                 WHERE v.media_asset_id = a.id AND v.source_sha256 = a.sha256
                 AND v.schema_version = 1 AND v.frame_sampling_version IN (1, 2)
                 AND v.ocr_version = 1 AND v.ocr_runtime_id = 'tesseract-5.5.3-eng'
                 AND v.ocr_config_version = 'v1-psm3-max1920' AND v.language = 'eng')
               ELSE false END AS done
        FROM (VALUES ('acquisition','media.acquisition.requested'),
          ('video','media.video_measurement.requested'),
          ('audio','media.audio_measurement.requested'),
          ('transcript','media.transcription.requested'), ('ocr','media.ocr.requested'),
          ('assembly','media.representation_assembly.requested')) s(stage,event_type)
        LEFT JOIN executions e ON e.stage = s.stage
        LEFT JOIN intents q ON q.event_type = s.event_type
        WHERE (a.acquisition_state = 'stored' OR s.stage = 'acquisition')
    )
    SELECT bool_or(NOT done AND (running OR pending)) AS active,
           bool_or(NOT done AND running) AS running,
           bool_or(NOT done AND pending) AS pending,
           bool_or(NOT done AND (state = 'failed' OR parked)) AS failed,
           bool_or(NOT done AND (parked OR state = 'failed'
             AND coalesce(failure_category, 'unknown')
                 NOT IN ('transient','timeout','canceled','terminated')))
              AS permanent,
           bool_or(NOT done AND state = 'failed'
             AND failure_category IN ('transient','timeout','canceled','terminated'))
              AS recoverable,
           bool_or(NOT done AND stage = 'acquisition' AND (state = 'failed' OR parked))
              AS acquisition_failed,
           max(generation) AS generation,
           jsonb_agg(stage) FILTER (WHERE NOT done AND state = 'failed'
             AND failure_category IN ('transient','timeout','canceled','terminated'))
              AS retry_stages
    FROM stages
) w ON true
ORDER BY c.published_at DESC NULLS LAST, c.id DESC
"""
    ).bindparams(**CURRENT_REPRESENTATION_INPUT_PARAMETERS)


CONTENT_STATUS_SQL = content_status_query()


class GetCreatorWorkspace:
    def __init__(
        self,
        *,
        basic_scope: str,
        insights_scope: str,
        sessions: async_sessionmaker[AsyncSession] = SessionLocal,
    ) -> None:
        self._sessions = sessions
        self._basic_scope = basic_scope
        self._insights_scope = insights_scope
        self._decisions = GetCreatorDecisionView(sessions)

    async def execute_pilot(self, actor: ConnectionActor) -> CreatorWorkspace:
        async with self._sessions() as session:
            account = await session.scalar(
                select(SocialAccount.id)
                .where(
                    SocialAccount.creator_id == actor.creator_id,
                    SocialAccount.external_account_id.like("synthetic-pilot-%"),
                )
                .order_by(SocialAccount.id)
                .limit(1)
            )
        current = (
            await self._decisions.current(
                actor.creator_id, account, await self._decisions.database_now()
            )
            if account is not None
            else None
        )
        decision = current.decision if current else None
        if decision is not None and decision.canonical_status != DecisionStatus.GENERIC_IDEATION:
            decision = None
        return CreatorWorkspace(
            state="ready_for_results",
            next_action="view_results",
            connection=BrowserConnectionStatus(provider="instagram", social_account_id=account),
            results=WorkspaceResults(decision_available=decision is not None, decision=decision),
        )

    async def execute(self, actor: ConnectionActor) -> CreatorWorkspace:
        from app.infrastructure.persistence.browser_connections import (
            SqlAlchemyBrowserConnectionPersistence,
        )

        connections = SqlAlchemyBrowserConnectionPersistence(
            None,
            basic_scope=self._basic_scope,
            insights_scope=self._insights_scope,
            sessions=self._sessions,
        )
        connection = await connections.status(actor, "instagram")
        imported, analysis, results = WorkspaceImport(), WorkspaceAnalysis(), WorkspaceResults()
        content: tuple[WorkspaceContent, ...] = ()
        account = connection.social_account_id
        if account is not None:
            async with self._sessions() as session:
                run = await session.scalar(
                    select(RecentContentImport)
                    .where(
                        RecentContentImport.social_account_id == account,
                        RecentContentImport.creator_id == actor.creator_id,
                    )
                    .order_by(RecentContentImport.created_at.desc(), RecentContentImport.id)
                    .limit(1)
                )
                summary = (
                    (
                        await session.execute(
                            select(
                                func.max(RecentContentImport.completed_at).label("last_completed"),
                                text(DECISION_PREPARING_SQL)
                                .columns(decision_preparing=Boolean)
                                .scalar_subquery()
                                .label("decision_preparing"),
                            ).where(
                                RecentContentImport.social_account_id == account,
                                RecentContentImport.creator_id == actor.creator_id,
                                RecentContentImport.state == "completed",
                            ),
                            {"creator": actor.creator_id, "account": account},
                        )
                    )
                    .mappings()
                    .one()
                )
                if run is not None:
                    imported = WorkspaceImport.model_validate(
                        dict(
                            state=run.state,
                            error=run.error,
                            metrics_available=run.metrics_available,
                            recovery_available=run.state == "importing"
                            and (
                                run.updated_at < datetime.now(UTC) - timedelta(minutes=30)
                                or run.authorization_generation
                                != connection.authorization_generation
                            ),
                            discovered_count=run.discovered,
                            imported_count=run.imported,
                            skipped_count=run.skipped,
                            last_completed_at=summary.last_completed,
                        )
                    )
                rows = (
                    (await session.execute(CONTENT_STATUS_SQL, {"account": account}))
                    .mappings()
                    .all()
                )
            content = tuple(
                WorkspaceContent(
                    content_id=row.content_id,
                    source_token=source_token(row.asset_id, row.source_revision, row.sha256)
                    if row.asset_id
                    else None,
                    retry_available=eligibility(row) == RetryOutcome.STARTED,
                    caption=row.caption,
                    permalink=safe_reel_permalink(row.permalink),
                    published_at=row.published_at,
                    analysis_state=row.analysis_state,
                    failure_category=row.failure_category,
                    representation_available=row.completed_at is not None,
                )
                for row in rows
            )
            timestamps: list[datetime] = [row.completed_at for row in rows if row.completed_at]
            analysis = WorkspaceAnalysis(
                total_imported=len(content),
                queued_count=sum(item.analysis_state == "queued" for item in content),
                running_count=sum(item.analysis_state == "running" for item in content),
                completed_count=sum(item.analysis_state == "completed" for item in content),
                failed_count=sum(item.analysis_state == "failed" for item in content),
                waiting_count=sum(item.analysis_state == "waiting" for item in content),
                latest_completed_at=max(timestamps) if timestamps else None,
            )
            current = await self._decisions.current(
                actor.creator_id, account, await self._decisions.database_now()
            )
            results = WorkspaceResults(
                decision_available=current.decision is not None,
                decision=current.decision,
                representation_count=analysis.completed_count,
                decision_preparing=bool(summary.decision_preparing and analysis.completed_count),
            )
        state, action = workspace_state(connection, imported, analysis, results)
        return CreatorWorkspace(
            state=state,
            next_action=action,
            connection=connection,
            import_status=imported,
            analysis=analysis,
            results=results,
            content=content,
            poll_after_seconds=10
            if imported.state == "importing"
            or connection.state in {"requires_credential_upgrade", "upgrading", "upgrade_retry"}
            or (analysis.queued_count or analysis.running_count)
            or results.decision_preparing
            else None,
        )
