from collections.abc import Iterable
from datetime import datetime
from hashlib import sha256
from types import TracebackType
from uuid import UUID

from sqlalchemy import select, text, true
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.models import (
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
    MetricSnapshot,
)
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal
from app.infrastructure.persistence.social_connections import SqlAlchemySocialConnectionRepository
from app.social.application.dtos import (
    ContentItemRecord,
    MetricSnapshotRecord,
    NormalizedContentItem,
    NormalizedMetricSnapshot,
    NormalizedSocialAccount,
    ProviderPayloadInput,
    ProviderPayloadRecord,
    SocialAccountRecord,
)
from app.social.application.errors import PersistenceConflictError, UnsupportedCanonicalValueError
from app.social.application.ports import (
    ContentItemRepository,
    MetricSnapshotRepository,
    ProviderPayloadRepository,
    SocialAccountRepository,
)
from app.social.models import (
    ProviderPayload,
    ProviderResourceType,
    SocialAccount,
    SocialPlatform,
)


class SqlAlchemySocialAccountRepository(SocialAccountRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_by_id(self, social_account_id: UUID) -> SocialAccountRecord | None:
        account = await self._session.get(SocialAccount, social_account_id)
        return _social_account_record(account) if account is not None else None

    async def find_by_provider_identity(
        self, provider: str, provider_account_id: str
    ) -> SocialAccountRecord | None:
        platform = _platform(provider)
        statement = select(SocialAccount).where(
            SocialAccount.platform == platform,
            SocialAccount.external_account_id == provider_account_id,
        )
        account = (await self._session.execute(statement)).scalar_one_or_none()
        return _social_account_record(account) if account is not None else None

    async def create(self, data: NormalizedSocialAccount) -> SocialAccountRecord:
        account = SocialAccount(
            creator_id=data.creator_id,
            platform=_platform(data.provider),
            external_account_id=data.provider_account_id,
            identifier_namespace=data.identifier_namespace,
            handle=data.handle,
            display_name=data.display_name,
            account_type=data.account_type,
            raw_payload=data.raw_payload,
            provider_api_version=data.provider_api_version,
            fetched_at=data.fetched_at,
        )
        self._session.add(account)
        await _flush(self._session)
        return _social_account_record(account)

    async def update(self, account_id: UUID, data: NormalizedSocialAccount) -> SocialAccountRecord:
        account = await self._session.get(SocialAccount, account_id)
        if account is None:
            raise PersistenceConflictError("Social account disappeared during update")
        if data.handle is not None:
            account.handle = data.handle
        if data.display_name is not None:
            account.display_name = data.display_name
        if data.account_type is not None:
            account.account_type = data.account_type
        if data.provider_api_version is not None:
            account.provider_api_version = data.provider_api_version
        account.raw_payload = data.raw_payload
        account.fetched_at = data.fetched_at
        await _flush(self._session)
        return _social_account_record(account)


class SqlAlchemyContentItemRepository(ContentItemRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_by_id(self, content_item_id: UUID) -> ContentItemRecord | None:
        item = await self._session.get(ContentItem, content_item_id)
        return _content_item_record(item) if item is not None else None

    async def find_by_provider_identity(
        self, social_account_id: UUID, provider_content_id: str
    ) -> ContentItemRecord | None:
        statement = select(ContentItem).where(
            ContentItem.social_account_id == social_account_id,
            ContentItem.external_content_id == provider_content_id,
        )
        content_item = (await self._session.execute(statement)).scalar_one_or_none()
        return _content_item_record(content_item) if content_item is not None else None

    async def create(
        self, social_account_id: UUID, provider: str, data: NormalizedContentItem
    ) -> ContentItemRecord:
        content_item = ContentItem(
            social_account_id=social_account_id,
            platform=_platform(provider),
            external_content_id=data.provider_content_id,
            kind=_content_kind(data.kind),
            caption=data.caption,
            permalink=data.permalink,
            published_at=data.published_at,
            duration_seconds=data.duration_seconds,
            raw_payload=data.raw_payload,
            provider_api_version=data.provider_api_version,
            fetched_at=data.fetched_at,
        )
        self._session.add(content_item)
        await _flush(self._session)
        return _content_item_record(content_item)

    async def update(self, content_item_id: UUID, data: NormalizedContentItem) -> ContentItemRecord:
        content_item = await self._session.get(ContentItem, content_item_id)
        if content_item is None:
            raise PersistenceConflictError("Content item disappeared during update")
        if data.caption is not None:
            content_item.caption = data.caption
        if data.permalink is not None:
            content_item.permalink = data.permalink
        if data.duration_seconds is not None:
            content_item.duration_seconds = data.duration_seconds
        if content_item.published_at is None and data.published_at is not None:
            content_item.published_at = data.published_at
        if data.provider_api_version is not None:
            content_item.provider_api_version = data.provider_api_version
        content_item.fetched_at = data.fetched_at
        await _flush(self._session)
        return _content_item_record(content_item)


class SqlAlchemyContentMediaReferenceRepository:
    """Create source-reference assets while a provider content item is persisted."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert_reference(
        self,
        content_item_id: UUID,
        media_kind: str,
        source_url: str,
        *,
        slot_lock_held: bool = False,
        acquire: bool = True,
    ) -> None:
        from app.workflows.media_outbox import enqueue_acquisition, ensure_acquisition_intent

        kind = ContentMediaKind(media_kind)
        if not slot_lock_held:
            await self.acquire_reference_slots(((content_item_id, kind.value),))
        candidates = (
            await self._session.scalars(
                select(ContentMediaAsset)
                .where(
                    ContentMediaAsset.content_item_id == content_item_id,
                    ContentMediaAsset.media_kind == kind,
                    ContentMediaAsset.source_url.is_not(None)
                    if kind == ContentMediaKind.IMAGE
                    else true(),
                )
                .order_by(ContentMediaAsset.id)
                .with_for_update()
            )
        ).all()
        if len(candidates) > 1:
            raise PersistenceConflictError(
                "Multiple provider media references exist for one content item and media kind"
            )
        if not candidates:
            asset = ContentMediaAsset(
                content_item_id=content_item_id,
                source_url=source_url,
                acquisition_state=ContentMediaAcquisitionState.REFERENCED,
                media_kind=kind,
                preview_source="provider_thumbnail" if kind == ContentMediaKind.IMAGE else None,
                source_revision=1,
            )
            self._session.add(asset)
            await _flush(self._session)
            if acquire:
                enqueue_acquisition(self._session, asset.id, asset.source_revision)
            return

        existing = candidates[0]
        if (
            existing.acquisition_state == ContentMediaAcquisitionState.REFERENCED
            and existing.source_url != source_url
        ):
            existing.source_url = source_url
            existing.source_revision = (existing.source_revision or 1) + 1
            await _flush(self._session)
            if acquire:
                enqueue_acquisition(self._session, existing.id, existing.source_revision)
        elif acquire and existing.acquisition_state == ContentMediaAcquisitionState.REFERENCED:
            await ensure_acquisition_intent(self._session, existing.id, existing.source_revision)

    async def acquire_reference_slots(self, slots: Iterable[tuple[UUID, str]]) -> None:
        identities = {
            (content_item_id, ContentMediaKind(media_kind)) for content_item_id, media_kind in slots
        }
        ordered_slots = sorted(
            identities,
            key=lambda slot: provider_media_slot_advisory_keys(*slot),
        )
        for content_item_id, media_kind in ordered_slots:
            key_one, key_two = provider_media_slot_advisory_keys(content_item_id, media_kind)
            await self._session.execute(
                text("SELECT pg_advisory_xact_lock(:key_one, :key_two)"),
                {"key_one": key_one, "key_two": key_two},
            )


def provider_media_slot_advisory_keys(
    content_item_id: UUID, media_kind: ContentMediaKind
) -> tuple[int, int]:
    identity = (
        b"provider-media-reference-slot:v1:"
        + content_item_id.bytes
        + b":"
        + media_kind.value.encode()
    )
    digest = sha256(identity).digest()
    return _signed_int32(int.from_bytes(digest[:4], "big")), _signed_int32(
        int.from_bytes(digest[4:8], "big")
    )


def _signed_int32(value: int) -> int:
    value &= (1 << 32) - 1
    return value - (1 << 32) if value >= (1 << 31) else value


class SqlAlchemyProviderPayloadRepository(ProviderPayloadRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_by_identity(self, data: ProviderPayloadInput) -> ProviderPayloadRecord | None:
        payload_sha256 = _payload_hash(data)
        statement = select(ProviderPayload).where(
            ProviderPayload.platform == _platform(data.provider),
            ProviderPayload.resource_type == _resource_type(data.resource_type),
            ProviderPayload.external_id == data.external_id,
            ProviderPayload.payload_sha256 == payload_sha256,
        )
        payload = (await self._session.execute(statement)).scalar_one_or_none()
        return _provider_payload_record(payload) if payload is not None else None

    async def create(
        self,
        data: ProviderPayloadInput,
        social_account_id: UUID | None,
        content_item_id: UUID | None,
    ) -> ProviderPayloadRecord:
        payload = ProviderPayload(
            platform=_platform(data.provider),
            resource_type=_resource_type(data.resource_type),
            external_id=data.external_id,
            social_account_id=social_account_id,
            content_item_id=content_item_id,
            payload_sha256=_payload_hash(data),
            payload=data.payload,
            provider_api_version=data.provider_api_version,
            fetched_at=data.fetched_at,
        )
        self._session.add(payload)
        await _flush(self._session)
        return _provider_payload_record(payload)


class SqlAlchemyMetricSnapshotRepository(MetricSnapshotRepository):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def find_by_observation(
        self, content_item_id: UUID, metric_name: str, observed_at: datetime
    ) -> MetricSnapshotRecord | None:
        statement = select(MetricSnapshot).where(
            MetricSnapshot.content_item_id == content_item_id,
            MetricSnapshot.metric_name == metric_name,
            MetricSnapshot.observed_at == observed_at,
        )
        snapshot = (await self._session.execute(statement)).scalar_one_or_none()
        return _metric_snapshot_record(snapshot) if snapshot is not None else None

    async def create(
        self,
        content_item_id: UUID,
        provider_payload_id: UUID,
        data: NormalizedMetricSnapshot,
    ) -> MetricSnapshotRecord:
        snapshot = MetricSnapshot(
            content_item_id=content_item_id,
            provider_payload_id=provider_payload_id,
            metric_name=data.metric_name,
            metric_value=data.metric_value,
            observed_at=data.observed_at,
            fetched_at=data.fetched_at,
        )
        self._session.add(snapshot)
        await _flush(self._session)
        from app.infrastructure.persistence.decision_refresh import ensure_current_decision_refresh

        await ensure_current_decision_refresh(self._session, content_item_id, only_if_changed=True)
        return _metric_snapshot_record(snapshot)


class SqlAlchemyIngestionUnitOfWork:
    """Owns one explicit SQLAlchemy transaction for an ingestion persistence request."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory
        self._session: AsyncSession | None = None

    async def __aenter__(self) -> "SqlAlchemyIngestionUnitOfWork":
        if self._session is not None:
            raise RuntimeError("Unit of work is already active")
        self._session = self._session_factory()
        self.social_accounts = SqlAlchemySocialAccountRepository(self._session)
        self.content_items = SqlAlchemyContentItemRepository(self._session)
        self.content_media_references = SqlAlchemyContentMediaReferenceRepository(self._session)
        self.provider_payloads = SqlAlchemyProviderPayloadRepository(self._session)
        self.metric_snapshots = SqlAlchemyMetricSnapshotRepository(self._session)
        self.connections = SqlAlchemySocialConnectionRepository(self._session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is not None:
            await self.rollback()
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def lock_account(self, creator_id: UUID, account_id: UUID) -> None:
        assert self._session is not None
        await self._session.scalar(
            select(Creator).where(Creator.id == creator_id).with_for_update()
        )
        await self._session.scalar(
            select(SocialAccount)
            .where(SocialAccount.id == account_id, SocialAccount.creator_id == creator_id)
            .with_for_update()
        )

    async def commit(self) -> None:
        if self._session is None:
            raise RuntimeError("Unit of work has not been entered")
        try:
            await self._session.commit()
        except IntegrityError as error:
            await self._session.rollback()
            raise PersistenceConflictError(
                "Database constraints rejected the ingestion request"
            ) from error

    async def rollback(self) -> None:
        if self._session is not None:
            await self._session.rollback()


async def _flush(session: AsyncSession) -> None:
    try:
        await session.flush()
    except IntegrityError as error:
        raise PersistenceConflictError(
            "Database constraints rejected the ingestion request"
        ) from error


def _platform(value: str) -> SocialPlatform:
    try:
        return SocialPlatform(value)
    except ValueError as error:
        raise UnsupportedCanonicalValueError(f"Unsupported provider: {value}") from error


def _resource_type(value: str) -> ProviderResourceType:
    try:
        return ProviderResourceType(value)
    except ValueError as error:
        raise UnsupportedCanonicalValueError(
            f"Unsupported provider resource type: {value}"
        ) from error


def _content_kind(value: str) -> ContentKind:
    try:
        return ContentKind(value)
    except ValueError as error:
        raise UnsupportedCanonicalValueError(f"Unsupported content kind: {value}") from error


def _payload_hash(data: ProviderPayloadInput) -> str:
    if data.payload_sha256 is None:
        raise PersistenceConflictError(
            "Provider payload must have a deterministic hash before persistence"
        )
    return data.payload_sha256


def _social_account_record(account: SocialAccount) -> SocialAccountRecord:
    return SocialAccountRecord(
        id=account.id,
        creator_id=account.creator_id,
        provider=account.platform.value,
        provider_account_id=account.external_account_id,
        identifier_namespace=account.identifier_namespace,
    )


def _content_item_record(content_item: ContentItem) -> ContentItemRecord:
    return ContentItemRecord(
        id=content_item.id,
        social_account_id=content_item.social_account_id,
        provider_content_id=content_item.external_content_id,
    )


def _provider_payload_record(payload: ProviderPayload) -> ProviderPayloadRecord:
    return ProviderPayloadRecord(
        id=payload.id,
        provider=payload.platform.value,
        resource_type=payload.resource_type.value,
        external_id=payload.external_id,
        payload_sha256=payload.payload_sha256,
    )


def _metric_snapshot_record(snapshot: MetricSnapshot) -> MetricSnapshotRecord:
    return MetricSnapshotRecord(
        id=snapshot.id,
        content_item_id=snapshot.content_item_id,
        metric_name=snapshot.metric_name,
        observed_at=snapshot.observed_at,
    )
