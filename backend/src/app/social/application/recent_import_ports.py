"""Persistence port: page data and durable progress share the explicit UoW."""

from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.social.application.content_listing_ports import ContentSyncUnitOfWork
from app.social.application.ports import MetricSnapshotRepository
from app.social.application.recent_import_dtos import ImportPolicy, ImportProgress, ImportStatus


class RecentImportUnitOfWork(ContentSyncUnitOfWork, Protocol):
    @property
    def metric_snapshots(self) -> MetricSnapshotRepository: ...

    async def lock_account(self, creator_id: UUID, account_id: UUID) -> None: ...
    async def invalidate_authorization(self, connection_id: UUID, generation: int) -> None: ...
    async def latest(self, account_id: UUID) -> ImportStatus: ...
    async def create_import(
        self,
        creator_id: UUID,
        account_id: UUID,
        connection_id: UUID,
        generation: int,
        metrics_available: bool,
        policy: ImportPolicy,
    ) -> ImportStatus: ...
    async def load_import(self, import_id: UUID) -> ImportProgress: ...
    async def save_progress(self, progress: ImportProgress) -> None: ...
    async def set_retry_at(self, import_id: UUID, retry_at: datetime) -> None: ...
