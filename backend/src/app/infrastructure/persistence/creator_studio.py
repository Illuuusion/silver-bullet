"""Short transactions for owned Studio commands, sealed inputs and immutable results."""

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import func, literal, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analytics.metric_horizons import MetricSnapshotObservation
from app.config import get_settings
from app.content.analysis_retry import RetryOutcome
from app.content.models import ContentItem, ContentMediaAsset, ContentTranscript, MetricSnapshot
from app.creator_studio.contracts import (
    Generate,
    ReelProfile,
    SaveNote,
    Script,
    StudioConflict,
    StudioUnavailable,
)
from app.creator_studio.evidence import REFERENCE_POLICY, validate_source_support
from app.creator_studio.history import decode_cursor, encode_cursor
from app.creator_studio.intent import validate_intent
from app.creator_studio.metrics_profile import metrics_profile
from app.creator_studio.personalization import POLICY, performance_context, relevance, selection_key
from app.creator_studio.quality import OPENING_POLICY
from app.creators.models import Creator
from app.identity.contracts import AuthenticatedCreator
from app.identity.models import User, UserSession
from app.infrastructure.database import SessionLocal
from app.infrastructure.ollama_studio import (
    GENERATION_OPTIONS,
    MODEL,
    PROMPT_SHA256,
    PROMPT_VERSION,
    SCHEMA_VERSION,
)
from app.infrastructure.persistence.account_center import AccountUnavailable, resolve_account
from app.infrastructure.persistence.analysis_execution import AnalysisExecution
from app.infrastructure.persistence.analysis_retry import SqlAlchemyAnalysisRetry, source_token
from app.infrastructure.persistence.media_source_fence import lock_current_media, lock_media_slot
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.infrastructure.persistence.studio_models import (
    ReelProfileRow,
    ScriptRevision,
    StudioJob,
    StudioNote,
)
from app.infrastructure.pilot_insights import METRICS, ReadPilotInsights
from app.social.application.catalog import CatalogPeriod, CatalogSort
from app.social.import_models import RecentContentImport
from app.social.models import SocialAccount, SocialConnection, SocialConnectionStatus
from app.workflows.media_outbox import ensure_acquisition_intent

STUDIO_REQUESTED = "studio.job.requested"
ACTIVE = ("queued", "processing")
RETRYABLE = frozenset(
    {
        "inference_unavailable",
        "invalid_model_output",
        "frames_unavailable",
        "response_budget",
        "worker_failed_or_media_timeout",
        "ollama_unavailable",
        "model_timeout",
        "model_response_incomplete",
        "model_json_invalid",
        "model_schema_invalid",
        "invalid_source_reference",
        "insufficient_evidence",
        "ollama_response_invalid",
        "model_language_mismatch",
        "voiceover_too_fast",
    }
)


def fingerprint(data: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def processing_token() -> str:
    settings = get_settings()
    return fingerprint(
        {
            "pipeline": "studio-local-v2-rus-eng",
            "stt_model": settings.stt_model_id,
            "stt_config": settings.stt_config_version,
            "stt_path": str(settings.stt_model_path) if settings.stt_model_path else None,
            "studio_speech_path": str(settings.creator_studio_speech_model_path),
            "studio_tessdata": str(settings.creator_studio_tessdata_dir),
        }
    )


def job_view(job: StudioJob) -> dict[str, Any]:
    return {
        "id": job.id,
        "social_account_id": job.social_account_id,
        "kind": job.kind,
        "target_id": job.target_id,
        "state": job.state,
        "stage": job.timings.get("stage") if job.state in ACTIVE else None,
        "error": job.error,
        "result_id": job.result_id,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
    }


def note_view(note: StudioNote) -> dict[str, Any]:
    return {
        "id": note.id,
        "social_account_id": note.social_account_id,
        "note": note.note,
        "language": note.language,
        "version": note.version,
        "created_at": note.created_at,
        "deleted_at": note.deleted_at,
    }


def finish_job(job: StudioJob, now: datetime | None) -> None:
    if now is None:
        raise StudioUnavailable("clock_unavailable")
    job.finished_at = now
    job.timings = {
        **job.timings,
        "total_seconds": (now - job.created_at).total_seconds(),
        "processing_seconds": (now - job.started_at).total_seconds() if job.started_at else None,
    }


class CreatorStudio:
    def __init__(self, sessions: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self.sessions = sessions

    async def authorize(
        self,
        session: AsyncSession,
        creator: UUID,
        user: UUID,
        session_id: UUID,
        *,
        lock: bool = True,
    ) -> None:
        # Locks are held only for the short authorization/commit transactions.
        settings = get_settings()
        if (
            not settings.creator_studio_multi_user_enabled
            and settings.creator_studio_owner_id != user
        ):
            raise StudioUnavailable("owner_not_authorized")
        owner_query = select(User).where(User.id == user)
        login_query = select(UserSession).where(
            UserSession.id == session_id, UserSession.user_id == user
        )
        creator_query = select(Creator).where(Creator.id == creator, Creator.owner_user_id == user)
        owner = await session.scalar(owner_query.with_for_update() if lock else owner_query)
        login = await session.scalar(login_query.with_for_update() if lock else login_query)
        owned = await session.scalar(creator_query.with_for_update() if lock else creator_query)
        now = await session.scalar(select(func.clock_timestamp()))
        if (
            owner is None
            or owner.status != "active"
            or owned is None
            or login is None
            or login.revoked_at is not None
            or (now is not None and login.authenticated_at > now)
            or now is None
            or login.expires_at <= now
        ):
            raise StudioUnavailable("session_expired")
        if settings.real_user_pilot_enabled and not await session.scalar(
            text(
                "SELECT user_id FROM pilot_access WHERE user_id=:user "
                "AND redeemed_at IS NOT NULL AND revoked_at IS NULL"
            ),
            {"user": user},
        ):
            raise StudioUnavailable("owner_not_authorized")

    async def _principal(
        self, session: AsyncSession, principal: AuthenticatedCreator, *, lock: bool = True
    ) -> UUID | None:
        await self.authorize(
            session,
            principal.creator.id,
            principal.principal.user.id,
            principal.principal.session.id,
            lock=lock,
        )
        try:
            return await resolve_account(session, principal, principal.social_account_id)
        except AccountUnavailable:
            raise StudioUnavailable("account_unavailable") from None

    async def _owned_scope(
        self, session: AsyncSession, principal: AuthenticatedCreator, account: UUID
    ) -> None:
        try:
            await resolve_account(session, principal, account)
        except AccountUnavailable:
            raise StudioUnavailable("account_unavailable") from None

    async def _content_scope(
        self, session: AsyncSession, account: UUID | None, content: UUID
    ) -> None:
        if not await session.scalar(
            select(ContentItem.id).where(
                ContentItem.id == content, ContentItem.social_account_id == account
            )
        ):
            raise StudioUnavailable("cross_account_source")

    async def _job_scope(self, session: AsyncSession, job: StudioJob) -> None:
        if job.social_account_id is not None and not await session.scalar(
            select(SocialAccount.id).where(
                SocialAccount.id == job.social_account_id,
                SocialAccount.creator_id == job.creator_id,
            )
        ):
            raise StudioUnavailable("account_unavailable")
        if "account_revision" in job.request and job.request[
            "account_revision"
        ] != await self._account_revision(session, job.social_account_id):
            raise StudioConflict("stale_account_revision")
        if job.kind == "profile":
            await self._content_scope(session, job.social_account_id, job.target_id)
        else:
            note = await self._note(
                session, job.creator_id, job.target_id, account=job.social_account_id
            )
            if note.version != job.request["command"]["version"]:
                raise StudioConflict("stale_note_revision")
            for source in job.request.get("sources", []):
                await self._content_scope(
                    session, job.social_account_id, UUID(source["content_id"])
                )

    async def _account_revision(
        self, session: AsyncSession, account: UUID | None
    ) -> dict[str, Any] | None:
        if account is None:
            return None
        connection = await session.scalar(
            select(SocialConnection).where(
                SocialConnection.social_account_id == account,
            )
        )
        return (
            {
                "connection_id": str(connection.id),
                "authorization_generation": connection.authorization_generation,
            }
            if connection
            else None
        )

    async def save_note(
        self, principal: AuthenticatedCreator, command: SaveNote, note_id: UUID | None = None
    ) -> dict[str, Any]:
        async with self.sessions.begin() as session:
            account = await self._principal(session, principal)
            if note_id:
                note = await self._note(session, principal.creator.id, note_id, account=account)
                if note.version != command.version:
                    raise StudioConflict("stale_note")
                note.note, note.language = command.note, command.language
                note.version += 1
            else:
                if command.version != 0:
                    raise StudioConflict("stale_note")
                note = StudioNote(
                    creator_id=principal.creator.id,
                    social_account_id=account,
                    note=command.note,
                    language=command.language,
                )
                session.add(note)
            await session.flush()
            return note_view(note)

    async def _note(
        self,
        session: AsyncSession,
        creator: UUID,
        note_id: UUID,
        *,
        include_deleted: bool = False,
        account: UUID | None = None,
        lock: bool = True,
    ) -> StudioNote:
        query = select(StudioNote).where(
            StudioNote.id == note_id,
            StudioNote.creator_id == creator,
            StudioNote.social_account_id == account,
        )
        note = await session.scalar(query.with_for_update() if lock else query)
        if note is None or (note.deleted_at is not None and not include_deleted):
            raise StudioUnavailable("note_unavailable")
        return note

    async def delete_note(
        self, principal: AuthenticatedCreator, note_id: UUID, *, restore: bool = False
    ) -> dict[str, Any]:
        async with self.sessions.begin() as session:
            account = await self._principal(session, principal)
            note = await self._note(
                session, principal.creator.id, note_id, include_deleted=True, account=account
            )
            if restore:
                if note.deleted_at is not None:
                    note.deleted_at = None
                    note.version += 1
            elif note.deleted_at is None:
                now = await session.scalar(select(func.clock_timestamp()))
                note.deleted_at = now
                note.version += 1
                jobs = await session.scalars(
                    select(StudioJob)
                    .where(
                        StudioJob.creator_id == principal.creator.id,
                        StudioJob.kind == "script",
                        StudioJob.target_id == note_id,
                        StudioJob.state.in_(ACTIVE),
                    )
                    .with_for_update()
                )
                for job in jobs:
                    job.state = "canceled"
                    assert now is not None
                    finish_job(job, now)
            return note_view(note)

    async def history(
        self,
        principal: AuthenticatedCreator,
        *,
        cursor: str | None = None,
        deleted_cursor: str | None = None,
        limit: int = 50,
        search: str = "",
    ) -> dict[str, Any]:
        if not 1 <= limit <= 50 or len(search) > 200:
            raise ValueError("Invalid history request")
        async with self.sessions.begin() as session:
            account = await self._principal(session, principal, lock=False)
            creator = principal.creator.id

            async def page(deleted: bool, after: str | None) -> tuple[list[StudioNote], str | None]:
                scope = fingerprint(
                    {
                        "creator": str(creator),
                        "account": str(account),
                        "deleted": deleted,
                        "search": search,
                    }
                )
                query = select(StudioNote).where(
                    StudioNote.creator_id == creator,
                    StudioNote.social_account_id == account,
                    StudioNote.deleted_at.is_not(None)
                    if deleted
                    else StudioNote.deleted_at.is_(None),
                )
                ordering = StudioNote.deleted_at if deleted else StudioNote.created_at
                if search:
                    query = query.where(StudioNote.note.icontains(search, autoescape=True))
                if after:
                    created, identity = decode_cursor(after, scope)
                    query = query.where(
                        tuple_(ordering, StudioNote.id)
                        < tuple_(literal(created), literal(identity))
                    )
                rows = list(
                    await session.scalars(
                        query.order_by(ordering.desc(), StudioNote.id.desc()).limit(limit + 1)
                    )
                )
                more = len(rows) > limit
                rows = rows[:limit]
                next_cursor = None
                if more:
                    stamp = rows[-1].deleted_at if deleted else rows[-1].created_at
                    assert stamp is not None
                    next_cursor = encode_cursor(stamp, rows[-1].id, scope)
                return rows, next_cursor

            notes, next_cursor = await page(False, cursor)
            deleted_notes, next_deleted_cursor = await page(True, deleted_cursor)
            jobs = await session.scalars(
                select(StudioJob)
                .where(
                    StudioJob.creator_id == creator,
                    StudioJob.social_account_id == account,
                    (StudioJob.kind != "script")
                    | StudioJob.target_id.in_(
                        select(StudioNote.id).where(
                            StudioNote.creator_id == creator,
                            StudioNote.social_account_id == account,
                            StudioNote.deleted_at.is_(None),
                        )
                    ),
                )
                .order_by(StudioJob.created_at.desc())
                .limit(100)
            )
            return {
                "notes": [note_view(note) for note in notes],
                "jobs": [job_view(job) for job in jobs],
                "deleted_notes": [note_view(note) for note in deleted_notes],
                "next_cursor": next_cursor,
                "next_deleted_cursor": next_deleted_cursor,
            }

    async def detail(self, principal: AuthenticatedCreator, note_id: UUID) -> dict[str, Any]:
        async with self.sessions.begin() as session:
            account = await self._principal(session, principal, lock=False)
            note = await self._note(
                session, principal.creator.id, note_id, account=account, lock=False
            )
            revisions = await session.scalars(
                select(ScriptRevision)
                .where(
                    ScriptRevision.note_id == note.id,
                    ScriptRevision.creator_id == principal.creator.id,
                )
                .order_by(ScriptRevision.version)
            )
            return {
                **note_view(note),
                "revisions": [
                    {
                        "id": row.id,
                        "version": row.version,
                        "parent_id": row.parent_id,
                        "script": row.script,
                        "provenance": row.provenance,
                        "created_at": row.created_at,
                        "original_note": row.context.get("note"),
                        "feedback": row.context.get("feedback"),
                        "personalization": row.context.get("personalization"),
                        "reference_sources": [
                            {
                                "content_id": source["content_id"],
                                "caption": source["profile"]["source"].get("caption", "")[:400],
                                "published_at": source["profile"]["source"].get("published_at"),
                                "readiness": source["profile"]["readiness"],
                                "performance": source.get("comparable_performance"),
                            }
                            for source in row.context.get("sources", [])
                            if source["content_id"] in row.script["reference_ids"]
                        ],
                    }
                    for row in revisions
                ],
            }

    async def source(
        self, session: AsyncSession, creator: UUID, content_id: UUID
    ) -> dict[str, Any]:
        content = await session.scalar(
            select(ContentItem)
            .join(SocialAccount)
            .where(
                ContentItem.id == content_id,
                SocialAccount.creator_id == creator,
                ContentItem.kind == "short_video",
            )
        )
        if content is None:
            raise StudioUnavailable("content_unavailable")
        asset = await session.scalar(
            select(ContentMediaAsset)
            .where(
                ContentMediaAsset.content_item_id == content.id,
                ContentMediaAsset.media_kind == "video",
            )
            .order_by(ContentMediaAsset.created_at.desc(), ContentMediaAsset.id.desc())
            .limit(1)
        )
        transcript = None
        transcript_id = None
        transcript_provenance = None
        if asset:
            row = await session.scalar(
                select(ContentTranscript)
                .where(
                    ContentTranscript.media_asset_id == asset.id,
                    # Legacy tiny.en can mislabel Russian speech as English.
                    (ContentTranscript.model_id.is_(None))
                    | (ContentTranscript.model_id != "whisper.cpp-tiny.en"),
                )
                .order_by(ContentTranscript.created_at.desc(), ContentTranscript.id.desc())
                .limit(1)
            )
            if row:
                transcript, transcript_id = row.text[:12000], str(row.id)
                transcript_provenance = {
                    "origin": row.origin,
                    "language": row.language,
                    "model": row.model_id,
                    "config": row.config_version,
                }
        metrics = await session.scalars(
            select(MetricSnapshot)
            .where(
                MetricSnapshot.content_item_id == content.id,
                MetricSnapshot.metric_name.in_(METRICS),
            )
            .distinct(MetricSnapshot.metric_name)
            .order_by(
                MetricSnapshot.metric_name,
                MetricSnapshot.observed_at.desc(),
                MetricSnapshot.id.desc(),
            )
        )
        facts = [
            {
                "id": str(metric.id),
                "name": metric.metric_name,
                "value": str(metric.metric_value),
                "observed_at": metric.observed_at.isoformat(),
                "horizon": "current_observation_not_comparable",
            }
            for metric in metrics
        ]
        language = await session.scalar(
            select(Creator.preferred_language).where(Creator.id == creator)
        )
        identity: dict[str, Any] = {
            "content_id": str(content.id),
            "caption": (content.caption or "")[:6000],
            "published_at": str(content.published_at),
            "transcript": transcript,
            "transcript_id": transcript_id,
            "transcript_provenance": transcript_provenance,
            "statistical_facts": facts,
            "language": language or "ru",
            "asset": (
                {
                    "id": str(asset.id),
                    "revision": asset.source_revision,
                    "sha256": asset.sha256,
                    "byte_size": asset.byte_size,
                    "state": asset.acquisition_state,
                }
                if asset
                else None
            ),
        }
        # Private storage key is used only by the worker, never returned to HTTP/model.
        return {
            "identity": identity,
            "token": fingerprint(
                {
                    key: value
                    for key, value in identity.items()
                    if key not in {"statistical_facts", "language"}
                }
            ),
            "storage_key": asset.storage_key if asset else None,
        }

    async def _enqueue(
        self,
        session: AsyncSession,
        principal: AuthenticatedCreator,
        kind: str,
        target: UUID,
        command_id: UUID,
        request: dict[str, Any],
        account: UUID | None,
    ) -> StudioJob:
        # Creator locks serialize one user's commands. Serialize shared admission too,
        # so concurrent owners cannot race past the global resource limit.
        if get_settings().creator_studio_multi_user_enabled:
            await session.execute(text("SELECT pg_advisory_xact_lock(58489, 1)"))
            if kind == "script" and await session.scalar(
                select(StudioJob.id)
                .where(
                    StudioJob.user_id == principal.principal.user.id,
                    StudioJob.kind == "script",
                    StudioJob.state.in_(ACTIVE),
                )
                .limit(1)
            ):
                raise StudioConflict("queue_full")
        count = await session.scalar(
            select(func.count())
            .select_from(StudioJob)
            .where(StudioJob.state.in_(ACTIVE), StudioJob.kind == kind)
        )
        if (count or 0) >= (50 if kind == "profile" else 5):
            raise StudioConflict("queue_full")
        job = StudioJob(
            creator_id=principal.creator.id,
            social_account_id=account,
            user_id=principal.principal.user.id,
            session_id=principal.principal.session.id,
            command_id=command_id,
            kind=kind,
            target_id=target,
            request=request,
        )
        session.add(job)
        await session.flush()
        session.add(
            OutboxEvent(
                event_type=STUDIO_REQUESTED,
                aggregate_id=job.id,
                payload={"job_id": str(job.id)},
                deduplication_key=f"studio:{job.id}",
            )
        )
        return job

    async def analyze_metrics(
        self, principal: AuthenticatedCreator, account: UUID, content_id: UUID
    ) -> dict[str, Any]:
        async with self.sessions.begin() as session:
            await self._principal(session, principal)
            await self._owned_scope(session, principal, account)
            await self._content_scope(session, account, content_id)
            # Serialize with import writes; this short transaction performs no I/O.
            await session.scalar(
                select(ContentItem).where(ContentItem.id == content_id).with_for_update()
            )
            source = await self.source(session, principal.creator.id, content_id)
            identity = source["identity"]
            signature = fingerprint(
                {"token": source["token"], "facts": identity["statistical_facts"]}
            )
            previous = await session.scalar(
                select(StudioJob)
                .where(
                    StudioJob.creator_id == principal.creator.id,
                    StudioJob.social_account_id == account,
                    StudioJob.kind == "profile",
                    StudioJob.target_id == content_id,
                    StudioJob.request["metrics_signature"].as_string() == signature,
                    StudioJob.state == "metadata_only",
                )
                .order_by(StudioJob.created_at.desc())
                .limit(1)
            )
            if previous:
                return job_view(previous)
            job = StudioJob(
                creator_id=principal.creator.id,
                social_account_id=account,
                user_id=principal.principal.user.id,
                session_id=principal.principal.session.id,
                command_id=uuid4(),
                kind="profile",
                target_id=content_id,
                state="metadata_only",
                request={"metrics_signature": signature},
            )
            session.add(job)
            await session.flush()
            row = ReelProfileRow(
                creator_id=principal.creator.id,
                content_id=content_id,
                job_id=job.id,
                source_token=source["token"],
                readiness="metadata_only",
                profile=metrics_profile(identity),
            )
            session.add(row)
            await session.flush()
            job.result_id = row.id
            finish_job(job, await session.scalar(select(func.clock_timestamp())))
            return job_view(job)

    async def analyze(
        self, principal: AuthenticatedCreator, account: UUID, content_ids: list[UUID]
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        async with self.sessions.begin() as session:
            await self.authorize(
                session,
                principal.creator.id,
                principal.principal.user.id,
                principal.principal.session.id,
            )
            await self._owned_scope(session, principal, account)
            for content_id in dict.fromkeys(content_ids):
                owned = await session.scalar(
                    select(ContentItem.id).where(
                        ContentItem.id == content_id, ContentItem.social_account_id == account
                    )
                )
                if owned is None:
                    raise StudioUnavailable("content_unavailable")
                source = await self.source(session, principal.creator.id, content_id)
                retry_started = False
                asset = source["identity"]["asset"]
                if asset and asset["state"] == "referenced":
                    recovery = await SqlAlchemyAnalysisRetry(self.sessions).in_session(
                        session,
                        principal.creator.id,
                        account,
                        content_id,
                        source_token(UUID(asset["id"]), asset["revision"], asset["sha256"]),
                    )
                    retry_started = recovery.outcome == RetryOutcome.STARTED
                existing = await session.scalar(
                    select(StudioJob)
                    .where(
                        StudioJob.creator_id == principal.creator.id,
                        StudioJob.kind == "profile",
                        StudioJob.target_id == content_id,
                    )
                    .order_by(StudioJob.created_at.desc())
                    .limit(1)
                )
                if existing and (
                    existing.state in ACTIVE
                    or (
                        not retry_started
                        and existing.request.get("processing_profile") == processing_token()
                        and existing.request.get("source_token") == source["token"]
                        and (
                            existing.state in {"completed", "partial", "metadata_only"}
                            or existing.state == "failed"
                            and existing.error not in RETRYABLE
                        )
                    )
                ):
                    results.append(job_view(existing))
                    continue
                job = await self._enqueue(
                    session,
                    principal,
                    "profile",
                    content_id,
                    uuid4(),
                    {"source_token": source["token"], "processing_profile": processing_token()},
                    account,
                )
                results.append(job_view(job))
        return results

    async def generate(
        self, principal: AuthenticatedCreator, note_id: UUID, command: Generate
    ) -> dict[str, Any]:
        preparation_started = monotonic()
        async with self.sessions.begin() as session:
            account = await self._principal(session, principal)
            note = await self._note(session, principal.creator.id, note_id, account=account)
            previous_job = await session.scalar(
                select(StudioJob).where(
                    StudioJob.creator_id == principal.creator.id,
                    StudioJob.command_id == command.command_id,
                )
            )
            command_data = command.model_dump(mode="json")
            if previous_job:
                if (
                    previous_job.target_id != note_id
                    or previous_job.request.get("command") != command_data
                ):
                    raise StudioConflict("command_conflict")
                return job_view(previous_job)
            if not note.note.strip():
                raise StudioConflict("empty_note")
            if note.version != command.version:
                raise StudioConflict("stale_note")
            if await session.scalar(
                select(StudioJob.id)
                .where(StudioJob.target_id == note_id, StudioJob.state.in_(ACTIVE))
                .limit(1)
            ):
                raise StudioConflict("already_processing")
            previous = await session.scalar(
                select(ScriptRevision)
                .where(ScriptRevision.note_id == note_id)
                .order_by(ScriptRevision.version.desc())
                .limit(1)
            )
            if (previous.id if previous else None) != command.parent_revision:
                raise StudioConflict("stale_revision")
            if bool(previous) != bool(command.feedback.strip()):
                raise StudioConflict("feedback_required")
            profiles = list(
                await session.scalars(
                    select(ReelProfileRow)
                    .join(ContentItem, ReelProfileRow.content_id == ContentItem.id)
                    .where(
                        ReelProfileRow.creator_id == principal.creator.id,
                        ContentItem.social_account_id == account,
                    )
                    .distinct(ReelProfileRow.content_id)
                    .order_by(
                        ReelProfileRow.content_id,
                        ReelProfileRow.created_at.desc(),
                        ReelProfileRow.id.desc(),
                    )
                )
            )
            # All stored same-account publications form the baseline, including those
            # without a processed profile. Never query a provider or synthesize history.
            publications = {
                row.id: row.published_at
                for row in (
                    await session.execute(
                        select(ContentItem.id, ContentItem.published_at).where(
                            ContentItem.social_account_id == account,
                            ContentItem.kind == "short_video",
                        )
                    )
                ).all()
            }
            observations = await session.scalars(
                select(MetricSnapshot)
                .join(ContentItem)
                .where(
                    ContentItem.social_account_id == account,
                    ContentItem.kind == "short_video",
                    MetricSnapshot.metric_name.in_(["views", "reach", "saves", "shares"]),
                    MetricSnapshot.observed_at >= ContentItem.published_at + timedelta(days=7),
                    MetricSnapshot.observed_at
                    <= ContentItem.published_at + timedelta(days=7, hours=12),
                )
            )
            performance = performance_context(
                publications,
                [
                    MetricSnapshotObservation(
                        row.id,
                        row.content_item_id,
                        row.metric_name,
                        row.metric_value,
                        row.observed_at,
                    )
                    for row in observations
                ],
            )
            previous_refs: set[str] = set(previous.script["reference_ids"]) if previous else set()
            candidates: list[dict[str, Any]] = [
                {
                    "id": str(profile.id),
                    "content_id": str(profile.content_id),
                    "token": profile.source_token,
                    "profile": profile.profile,
                    "comparable_performance": performance.get(str(profile.content_id)),
                }
                for profile in profiles
            ]
            # Publication/identity ties are stable, independent of analysis reruns.
            candidates.sort(
                key=lambda source: (
                    source["profile"]["source"].get("published_at") or "",
                    source["content_id"],
                ),
                reverse=True,
            )
            candidates.sort(
                key=lambda source: selection_key(source, note.note, previous_refs), reverse=True
            )
            selected: list[dict[str, Any]] = []
            seen: set[UUID] = set()
            for candidate in candidates:
                content_id = UUID(candidate["content_id"])
                if candidate["content_id"] not in previous_refs and not relevance(
                    note.note, candidate
                ):
                    continue
                current = await self.source(session, principal.creator.id, content_id)
                if current["token"] != candidate["token"]:
                    continue
                seen.add(content_id)
                selected.append(candidate)
                if len(selected) == 5:
                    break
            # Keep justified prior references in the edit context even after note changes.
            if previous:
                for source in previous.context.get("sources", []):  # validated again on completion
                    if isinstance(source, dict):
                        source = cast(dict[str, Any], source)
                        content_id = UUID(source["content_id"])
                        if source["content_id"] in previous_refs and content_id not in seen:
                            await self._content_scope(session, account, content_id)
                            current = await self.source(session, principal.creator.id, content_id)
                            if current["token"] != source["token"]:
                                raise StudioConflict("reference_needs_analysis")
                            seen.add(content_id)
                            selected.append(source)
            if len(selected) > 5:
                selected = selected[-5:]
            # Refresh observed metrics independently of the immutable media profile.
            for source in selected:
                current = await self.source(
                    session, principal.creator.id, UUID(source["content_id"])
                )
                source["profile"] = deepcopy(source["profile"])
                source["profile"]["statistical_facts"] = current["identity"]["statistical_facts"]
                source["comparable_performance"] = performance.get(source["content_id"])
            selected_account = await session.get(SocialAccount, account) if account else None
            request: dict[str, Any] = {
                "social_account_id": str(account) if account else None,
                "account_revision": await self._account_revision(session, account),
                "command": command_data,
                "note": note.note,
                "selection_policy": POLICY,
                "creator_context": {
                    "display_name": principal.creator.display_name,
                    "origin": "creator_authored",
                },
                "account_context": {
                    "origin": "stored_selected_account",
                    "platform": "instagram",
                    "handle": selected_account.handle if selected_account else None,
                    "display_name": selected_account.display_name if selected_account else None,
                    "personalization_limits": [
                        "No verified author preferences or audience are available",
                        "Current lifetime metrics do not establish successful patterns",
                        "AI hypotheses are unverified interpretations",
                    ],
                },
                "language": note.language,
                "feedback": command.feedback,
                "sources": selected,
                "previous": previous.script if previous else None,
                "parent_id": str(previous.id) if previous else None,
                "next_version": previous.version + 1 if previous else 1,
                "personalization": "video_interpretations"
                if any(
                    source["profile"].get("readiness") in {"partial", "completed"}
                    for source in selected
                )
                else "not_personalized_by_video",
            }
            job = await self._enqueue(
                session, principal, "script", note_id, command.command_id, request, account
            )
            job.timings = {"context_preparation_seconds": monotonic() - preparation_started}
            return job_view(job)

    async def cancel(self, principal: AuthenticatedCreator, job_id: UUID) -> dict[str, Any]:
        async with self.sessions.begin() as session:
            account = await self._principal(session, principal)
            job = await session.get(StudioJob, job_id, with_for_update=True)
            if (
                job is None
                or job.creator_id != principal.creator.id
                or job.social_account_id != account
            ):
                raise StudioUnavailable("job_unavailable")
            if job.state in ACTIVE:
                job.state = "canceled"
                finish_job(job, await session.scalar(select(func.clock_timestamp())))
            return job_view(job)

    async def reels(
        self,
        principal: AuthenticatedCreator,
        account: UUID,
        offset: int = 0,
        *,
        limit: int = 50,
        sort: CatalogSort = "newest",
        period: CatalogPeriod = "all",
    ) -> dict[str, Any]:
        insights = await ReadPilotInsights(self.sessions).execute(
            principal.creator.id, account, limit=None, sort=sort, period=period
        )
        async with self.sessions.begin() as session:
            await self.authorize(
                session,
                principal.creator.id,
                principal.principal.user.id,
                principal.principal.session.id,
                lock=False,
            )
            if not await session.scalar(
                select(SocialAccount.id).where(
                    SocialAccount.id == account, SocialAccount.creator_id == principal.creator.id
                )
            ):
                raise StudioUnavailable("account_unavailable")
            eligible = sum(
                item.engagement_percent is not None
                if sort == "engagement"
                else item.views_7d is not None
                if sort == "views_7d"
                else item.metrics.get(sort) is not None
                if sort != "newest"
                else True
                for item in insights
            )
            rank_available = sort == "newest" or eligible >= 2
            if not rank_available:
                insights = tuple(
                    sorted(
                        insights,
                        key=lambda item: (
                            item.published_at or datetime.min.replace(tzinfo=UTC),
                            str(item.content_id),
                        ),
                        reverse=True,
                    )
                )
            result: list[dict[str, Any]] = []
            for item in insights[offset : offset + limit]:
                profile = await session.scalar(
                    select(ReelProfileRow)
                    .where(
                        ReelProfileRow.creator_id == principal.creator.id,
                        ReelProfileRow.content_id == item.content_id,
                    )
                    .order_by(ReelProfileRow.created_at.desc())
                    .limit(1)
                )
                job = await session.scalar(
                    select(StudioJob)
                    .where(
                        StudioJob.creator_id == principal.creator.id,
                        StudioJob.kind == "profile",
                        StudioJob.target_id == item.content_id,
                    )
                    .order_by(StudioJob.created_at.desc())
                    .limit(1)
                )
                source = await self.source(session, principal.creator.id, item.content_id)
                current = profile is not None and profile.source_token == source["token"]
                state = (
                    job.state
                    if job and job.state in (*ACTIVE, "failed", "canceled")
                    else profile.readiness
                    if current and profile
                    else "waiting"
                )
                result.append(
                    {
                        **item.model_dump(mode="json"),
                        "analysis_state": state,
                        "profile_id": str(profile.id) if current and profile else None,
                        "profile": profile.profile if current and profile else None,
                        "error": job.error if job else None,
                        "retry_available": job is None
                        or job.state != "failed"
                        or job.error in RETRYABLE,
                    }
                )
            total = await session.scalar(
                select(func.count())
                .select_from(ContentItem)
                .join(SocialAccount)
                .where(
                    SocialAccount.creator_id == principal.creator.id,
                    SocialAccount.id == account,
                    ContentItem.kind == "short_video",
                )
            )
            downloaded = await session.scalar(
                select(func.count(func.distinct(ContentMediaAsset.content_item_id)))
                .join(ContentItem, ContentMediaAsset.content_item_id == ContentItem.id)
                .where(
                    ContentItem.social_account_id == account,
                    ContentItem.kind == "short_video",
                    ContentMediaAsset.media_kind == "video",
                    ContentMediaAsset.acquisition_state == "stored",
                )
            )
            completed = 0
            profiles = 0
            partial = 0
            candidates = await session.scalars(
                select(ReelProfileRow)
                .join(ContentItem, ReelProfileRow.content_id == ContentItem.id)
                .where(
                    ReelProfileRow.creator_id == principal.creator.id,
                    ContentItem.social_account_id == account,
                )
                .distinct(ReelProfileRow.content_id)
                .order_by(
                    ReelProfileRow.content_id,
                    ReelProfileRow.created_at.desc(),
                    ReelProfileRow.id.desc(),
                )
            )
            for profile in candidates:
                if (
                    profile.source_token
                    == (await self.source(session, principal.creator.id, profile.content_id))[
                        "token"
                    ]
                ):
                    profiles += 1
                    completed += int(profile.readiness == "completed")
                    partial += int(profile.readiness in {"partial", "metadata_only"})
            return {
                "items": result,
                "total_imported": total or 0,
                "completed": completed,
                "downloaded": downloaded or 0,
                "profiles": profiles,
                "partially_analyzed": partial,
                "incomplete": (total or 0) - completed,
                "visible_limit": limit,
                "matching": len(insights),
                "ranking": {"available": rank_available, "eligible": eligible, "sort": sort},
                "catalog": await self._catalog_status(session, account),
            }

    async def _catalog_status(self, session: AsyncSession, account: UUID) -> dict[str, Any]:
        row = await session.scalar(
            select(RecentContentImport)
            .where(
                RecentContentImport.social_account_id == account,
                RecentContentImport.catalog_only.is_(True),
            )
            .order_by(RecentContentImport.created_at.desc(), RecentContentImport.id)
            .limit(1)
        )
        updated = await session.scalar(
            select(func.max(MetricSnapshot.observed_at))
            .join(ContentItem, MetricSnapshot.content_item_id == ContentItem.id)
            .where(ContentItem.social_account_id == account)
        )
        catalog_updated = await session.scalar(
            select(func.max(RecentContentImport.completed_at)).where(
                RecentContentImport.social_account_id == account,
                RecentContentImport.catalog_only.is_(True),
                RecentContentImport.state == "completed",
            )
        )
        generation = await session.scalar(
            select(SocialConnection.authorization_generation).where(
                SocialConnection.social_account_id == account,
                SocialConnection.status == SocialConnectionStatus.ACTIVE,
            )
        )
        current = row is not None and row.authorization_generation == generation
        return {
            "history_complete": bool(
                current
                and row
                and row.state == "completed"
                and row.next_cursor is None
                and row.error is None
            ),
            "has_more": bool(current and row and row.next_cursor),
            "full_history": bool(row and row.full_history),
            "oldest_found_at": await session.scalar(
                select(func.min(ContentItem.published_at)).where(
                    ContentItem.social_account_id == account, ContentItem.kind == "short_video"
                )
            ),
            "checkpoint_at": row.checkpoint_at if row else None,
            "remaining": None,  # The media edge supplies cursors, not a reliable Reel total.
            "metrics_updated_at": updated,
            "catalog_updated_at": catalog_updated,
            "state": row.state if row else "idle",
            "error": row.error if row else None,
            "metrics_available": bool(current and row and row.metrics_available),
            "retry_at": row.retry_at if row else None,
        }

    async def load_job(self, job_id: UUID) -> StudioJob | None:
        async with self.sessions.begin() as session:
            job = await session.get(StudioJob, job_id)
            if job is None or job.state not in ACTIVE:
                return None
            await self.authorize(session, job.creator_id, job.user_id, job.session_id)
            await self._job_scope(session, job)
            await session.refresh(job, with_for_update=True)
            if job.state not in ACTIVE:
                return None
            job.state = "processing"
            if job.started_at is None:
                started_at = await session.scalar(select(func.clock_timestamp()))
                job.started_at = started_at
                if started_at is not None:
                    job.timings = {
                        **job.timings,
                        "queue_wait_seconds": (started_at - job.created_at).total_seconds(),
                    }
            return job

    async def profile_input(self, job: StudioJob) -> dict[str, Any]:
        async with self.sessions.begin() as session:
            await self.authorize(session, job.creator_id, job.user_id, job.session_id)
            await self._job_scope(session, job)
            source = await self.source(session, job.creator_id, job.target_id)
            identity = source["identity"]
            asset = identity["asset"]
            if asset and asset["state"] == "referenced":
                execution = await session.scalar(
                    select(AnalysisExecution)
                    .where(
                        AnalysisExecution.asset_id == UUID(asset["id"]),
                        AnalysisExecution.source_revision == asset["revision"],
                        AnalysisExecution.stage == "acquisition",
                    )
                    .order_by(
                        AnalysisExecution.generation.desc(), AnalysisExecution.started_at.desc()
                    )
                    .limit(1)
                )
                recovery_pending = (
                    execution is not None
                    and await session.scalar(
                        select(OutboxEvent.id)
                        .where(
                            OutboxEvent.aggregate_id == UUID(asset["id"]),
                            OutboxEvent.event_type == "media.acquisition.requested",
                            OutboxEvent.payload["generation"].as_integer() > execution.generation,
                        )
                        .limit(1)
                    )
                    is not None
                )
                if execution and execution.state == "failed" and not recovery_pending:
                    source["media_unavailable"] = True
                else:
                    await ensure_acquisition_intent(session, UUID(asset["id"]), asset["revision"])
            return source

    async def complete_profile(
        self, job: StudioJob, source: dict[str, Any], profile: dict[str, Any], readiness: str
    ) -> None:
        profile = ReelProfile.model_validate(profile).model_dump(mode="json", by_alias=True)
        async with self.sessions.begin() as session:
            await self.authorize(session, job.creator_id, job.user_id, job.session_id)
            current_job = await session.get(StudioJob, job.id, with_for_update=True)
            if current_job is None or current_job.state not in ACTIVE:
                return
            await self._job_scope(session, job)
            await self._fence_source(session, job.creator_id, job.target_id, str(source["token"]))
            await self.authorize(session, job.creator_id, job.user_id, job.session_id)
            row = ReelProfileRow(
                creator_id=job.creator_id,
                content_id=job.target_id,
                job_id=job.id,
                source_token=str(source["token"]),
                readiness=readiness,
                profile=profile,
            )
            session.add(row)
            await session.flush()
            current_job.state, current_job.result_id = readiness, row.id
            finish_job(current_job, await session.scalar(select(func.clock_timestamp())))
            current_job.request = {
                **current_job.request,
                "source_token": source["token"],
                "processing_profile": processing_token(),
            }

    async def _fence_source(
        self, session: AsyncSession, creator: UUID, content: UUID, token: str
    ) -> None:
        # Match acquisition/import lock order: media slot, content, asset.
        await lock_media_slot(session, content)
        await session.scalar(select(ContentItem).where(ContentItem.id == content).with_for_update())
        source = await self.source(session, creator, content)
        asset = source["identity"]["asset"]
        if asset:
            await lock_current_media(
                session, UUID(asset["id"]), revision=asset["revision"], sha256=asset["sha256"]
            )
        if (await self.source(session, creator, content))["token"] != token:
            raise StudioUnavailable("source_changed")

    async def complete_script(self, job: StudioJob, script: Script, digest: str) -> None:
        sources = job.request["sources"]
        validate_source_support(script, job.request)
        async with self.sessions.begin() as session:
            await self.authorize(session, job.creator_id, job.user_id, job.session_id)
            current_job = await session.get(StudioJob, job.id, with_for_update=True)
            if current_job is None or current_job.state not in ACTIVE:
                return
            await self._note(session, job.creator_id, job.target_id, account=job.social_account_id)
            await self._job_scope(session, job)
            intent_review = validate_intent(script, job.request)
            for source in sorted(sources, key=lambda value: value["content_id"]):
                await self._content_scope(
                    session, job.social_account_id, UUID(source["content_id"])
                )
                await self._fence_source(
                    session, job.creator_id, UUID(source["content_id"]), source["token"]
                )
            parent = await session.scalar(
                select(ScriptRevision.id)
                .where(ScriptRevision.note_id == job.target_id)
                .order_by(ScriptRevision.version.desc())
                .limit(1)
            )
            if (str(parent) if parent else None) != job.request["parent_id"]:
                raise StudioConflict("stale_revision")
            await self.authorize(session, job.creator_id, job.user_id, job.session_id)
            row = ScriptRevision(
                creator_id=job.creator_id,
                note_id=job.target_id,
                job_id=job.id,
                parent_id=parent,
                version=job.request["next_version"],
                script=script.model_dump(mode="json"),
                context={
                    **job.request,
                    "personalization": job.request["personalization"]
                    if script.reference_ids
                    else "not_personalized_by_video",
                },
                provenance={
                    "provider": "ollama",
                    "model": MODEL,
                    "digest": digest,
                    "schema": SCHEMA_VERSION,
                    "prompt": PROMPT_VERSION,
                    "prompt_sha256": PROMPT_SHA256,
                    "opening_policy": OPENING_POLICY,
                    "reference_policy": REFERENCE_POLICY,
                    "intent_review": intent_review,
                    "options": GENERATION_OPTIONS,
                    "selection_policy": job.request.get(
                        "selection_policy", "legacy-selected-views"
                    ),
                    "pipeline": "studio-v1",
                    "generated_at": datetime.now(UTC).isoformat(),
                    "kind": "unverified_creative_proposal",
                },
            )
            session.add(row)
            await session.flush()
            current_job.state, current_job.result_id = "completed", row.id
            finish_job(current_job, await session.scalar(select(func.clock_timestamp())))

    async def fail(self, job_id: UUID, category: str) -> None:
        async with self.sessions.begin() as session:
            job = await session.get(StudioJob, job_id, with_for_update=True)
            if job and job.state in ACTIVE:
                job.state, job.error = "failed", category
                finish_job(job, await session.scalar(select(func.clock_timestamp())))

    async def record_timings(self, job_id: UUID, values: dict[str, Any]) -> None:
        async with self.sessions.begin() as session:
            job = await session.get(StudioJob, job_id, with_for_update=True)
            if job:
                job.timings = {**job.timings, **values}

    async def active(self, job_id: UUID) -> bool:
        async with self.sessions() as session:
            state = await session.scalar(select(StudioJob.state).where(StudioJob.id == job_id))
            return state in ACTIVE
