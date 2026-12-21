from uuid import UUID

from app.social.application.read_dtos import ReadContentItem, ReadMetricSnapshot, ReadSocialAccount
from app.social.application.read_ports import CanonicalReadRepository


class CanonicalReadService:
    def __init__(self, repository: CanonicalReadRepository) -> None:
        self._repository = repository

    async def list_social_accounts(self, creator_id: UUID) -> tuple[ReadSocialAccount, ...]:
        return await self._repository.list_social_accounts(creator_id)

    async def list_content(
        self, creator_id: UUID, account_id: UUID, limit: int, offset: int
    ) -> tuple[ReadContentItem, ...]:
        return await self._repository.list_content(creator_id, account_id, limit, offset)

    async def list_metrics(
        self, creator_id: UUID, content_id: UUID, metric_name: str | None
    ) -> tuple[ReadMetricSnapshot, ...]:
        return await self._repository.list_metrics(creator_id, content_id, metric_name)
