from typing import Protocol
from uuid import UUID

from app.social.application.read_dtos import ReadContentItem, ReadMetricSnapshot, ReadSocialAccount


class CanonicalReadRepository(Protocol):
    async def list_social_accounts(self, creator_id: UUID) -> tuple[ReadSocialAccount, ...]: ...
    async def list_content(
        self, creator_id: UUID, account_id: UUID, limit: int, offset: int
    ) -> tuple[ReadContentItem, ...]: ...
    async def list_metrics(
        self, creator_id: UUID, content_id: UUID, metric_name: str | None
    ) -> tuple[ReadMetricSnapshot, ...]: ...
