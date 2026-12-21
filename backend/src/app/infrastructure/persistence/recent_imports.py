"""Flush-only bounded import persistence, using the existing ingestion UoW."""

from datetime import UTC, datetime, timedelta
from typing import Self
from uuid import UUID

from sqlalchemy import func, select, text, update

from app.config import get_settings
from app.creators.models import Creator
from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.infrastructure.persistence.social_content import SqlAlchemyIngestionUnitOfWork
from app.social.application.errors import ContentSyncError
from app.social.application.recent_import_dtos import ImportPolicy, ImportProgress, ImportStatus
from app.social.import_models import RecentContentImport
from app.social.models import SocialAccount, SocialConnection, SocialConnectionStatus

RECENT_IMPORT_REQUESTED = "social.recent_import.requested"


class SqlAlchemyRecentImportUnitOfWork(SqlAlchemyIngestionUnitOfWork):
    async def __aenter__(self) -> Self:
        await super().__aenter__()
        return self

    async def lock_account(self, creator_id: UUID, account_id: UUID) -> None:
        assert self._session is not None
        await self._session.scalar(
            select(Creator).where(Creator.id == creator_id).with_for_update()
        )
        account = await self._session.scalar(
            select(SocialAccount)
            .where(SocialAccount.id == account_id, SocialAccount.creator_id == creator_id)
            .with_for_update()
        )
        if account is None:
            raise ContentSyncError("social_account_not_owned")

    async def invalidate_authorization(self, connection_id: UUID, generation: int) -> None:
        assert self._session is not None
        await self._session.execute(
            update(SocialConnection)
            .where(
                SocialConnection.id == connection_id,
                SocialConnection.authorization_generation == generation,
                SocialConnection.status == SocialConnectionStatus.ACTIVE,
            )
            .values(status=SocialConnectionStatus.REVOKED, authorization_generation=generation + 1)
        )

    async def latest(self, account_id: UUID) -> ImportStatus:
        assert self._session is not None
        row = await self._session.scalar(
            select(RecentContentImport)
            .where(RecentContentImport.social_account_id == account_id)
            .order_by(RecentContentImport.created_at.desc(), RecentContentImport.id)
            .limit(1)
        )
        success = await self._session.scalar(
            select(RecentContentImport.completed_at)
            .where(
                RecentContentImport.social_account_id == account_id,
                RecentContentImport.state == "completed",
            )
            .order_by(RecentContentImport.completed_at.desc())
            .limit(1)
        )
        return _status(row, success) if row else ImportStatus(import_id=None, state="idle")

    async def create_import(
        self,
        creator_id: UUID,
        account_id: UUID,
        connection_id: UUID,
        generation: int,
        metrics_available: bool,
        policy: ImportPolicy,
    ) -> ImportStatus:
        assert self._session is not None
        if get_settings().closed_team_test_enabled:
            await self._session.execute(text("SELECT pg_advisory_xact_lock(714205960)"))
            active = await self._session.scalar(
                select(func.count())
                .select_from(RecentContentImport)
                .where(RecentContentImport.state == "importing")
            )
            if (active or 0) >= 2:
                raise ContentSyncError("import_queue_full")
        row = RecentContentImport(
            creator_id=creator_id,
            social_account_id=account_id,
            connection_id=connection_id,
            authorization_generation=generation,
            metrics_available=metrics_available,
            max_items=policy.max_items,
            max_pages=policy.max_pages,
            page_size=policy.page_size,
            catalog_only=policy.catalog_only,
            full_history=policy.full_history,
        )
        self._session.add(row)
        await self._session.flush()
        self._session.add(
            OutboxEvent(
                event_type=RECENT_IMPORT_REQUESTED,
                aggregate_id=account_id,
                payload={"import_id": str(row.id)},
                deduplication_key=f"recent-import:{row.id}",
            )
        )
        await self._session.flush()
        return _status(row)

    async def load_import(self, import_id: UUID) -> ImportProgress:
        assert self._session is not None
        row = await self._session.get(RecentContentImport, import_id, with_for_update=True)
        if row is None:
            raise ContentSyncError("import_not_found")
        return ImportProgress(
            status=_status(row),
            creator_id=row.creator_id,
            social_account_id=row.social_account_id,
            connection_id=row.connection_id,
            authorization_generation=row.authorization_generation,
            policy=ImportPolicy(
                max_items=row.max_items,
                max_pages=row.max_pages,
                page_size=row.page_size,
                catalog_only=row.catalog_only,
                full_history=row.full_history,
            ),
            seen_ids=tuple(row.seen_ids),
            cursor_hashes=tuple(row.cursor_hashes),
            next_cursor=row.next_cursor,
        )

    async def save_progress(self, progress: ImportProgress) -> None:
        assert self._session is not None and progress.status.import_id is not None
        row = await self._session.get(RecentContentImport, progress.status.import_id)
        assert row is not None
        for field in (
            "state",
            "metrics_available",
            "discovered",
            "imported",
            "created",
            "skipped",
            "queued_for_analysis",
            "pages",
            "error",
            "oldest_found_at",
            "checkpoint_at",
            "coverage_error",
        ):
            setattr(row, field, getattr(progress.status, field))
        row.updated_at = datetime.now(UTC)
        row.seen_ids, row.cursor_hashes = list(progress.seen_ids), list(progress.cursor_hashes)
        row.next_cursor = progress.next_cursor
        if progress.status.state != "importing":
            row.completed_at = datetime.now(UTC)
        await self._session.flush()

    async def set_retry_at(self, import_id: UUID, retry_at: datetime) -> None:
        assert self._session is not None
        row = await self._session.get(RecentContentImport, import_id)
        assert row is not None
        row.retry_at = retry_at
        await self._session.flush()


def _status(row: RecentContentImport, success: datetime | None = None) -> ImportStatus:
    return ImportStatus(
        import_id=row.id,
        state=row.state,
        recovery_available=row.state == "importing"
        and row.updated_at < datetime.now(UTC) - timedelta(minutes=30),
        discovered=row.discovered,
        imported=row.imported,
        created=row.created,
        skipped=row.skipped,
        queued_for_analysis=row.queued_for_analysis,
        pages=row.pages,
        metrics_available=row.metrics_available,
        error=row.error,
        last_success_at=success or (row.completed_at if row.state == "completed" else None),
        continuation_available=row.state in {"completed", "partial", "paused", "failed"}
        and row.next_cursor is not None
        and row.error != "pagination_stalled",
        catalog_only=row.catalog_only,
        history_complete=row.catalog_only
        and row.state == "completed"
        and row.next_cursor is None
        and row.error is None,
        full_history=row.full_history,
        oldest_found_at=row.oldest_found_at,
        checkpoint_at=row.checkpoint_at,
        coverage_error=row.coverage_error,
        retry_at=row.retry_at,
    )
