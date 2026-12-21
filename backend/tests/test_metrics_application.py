from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import TracebackType
from uuid import UUID, uuid4

import pytest

from app.infrastructure.oauth_local import InMemoryTokenVault
from app.social.application.connection_dtos import ConnectionRecord
from app.social.application.dtos import (
    ContentItemRecord,
    MetricSnapshotRecord,
    NormalizedMetricSnapshot,
    ProviderPayloadInput,
    ProviderPayloadRecord,
    SocialAccountRecord,
)
from app.social.application.errors import (
    ContentSyncError,
    OAuthProviderError,
    PersistenceConflictError,
)
from app.social.application.metrics import SyncContentMetrics
from app.social.application.metrics_dtos import (
    ContentMetricsResult,
    ProviderMetricObservation,
    SyncContentMetricsInput,
)

NOW = datetime(2026, 9, 7, tzinfo=UTC)


class FakeMetricsProvider:
    provider = "instagram"

    def __init__(self, result: ContentMetricsResult | Exception) -> None:
        self.result = result
        self.calls: list[tuple[str, str]] = []

    async def get_content_metrics(
        self, access_token: str, provider_content_id: str
    ) -> ContentMetricsResult:
        self.calls.append((access_token, provider_content_id))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class FakeContentItems:
    def __init__(self, uow: FakeMetricUow) -> None:
        self._uow = uow

    async def find_by_id(self, content_item_id: UUID) -> ContentItemRecord | None:
        return self._uow.content if content_item_id == self._uow.content.id else None


class FakeSocialAccounts:
    def __init__(self, uow: FakeMetricUow) -> None:
        self._uow = uow

    async def find_by_id(self, social_account_id: UUID) -> SocialAccountRecord | None:
        return self._uow.account if social_account_id == self._uow.account.id else None


class FakeConnections:
    def __init__(self, uow: FakeMetricUow) -> None:
        self._uow = uow

    async def find_active_by_social_account(
        self, creator_id: UUID, provider: str, social_account_id: UUID
    ) -> ConnectionRecord | None:
        connection = self._uow.connection
        if connection is None:
            return None
        if (creator_id, provider, social_account_id) == (
            connection.creator_id,
            connection.provider,
            connection.social_account_id,
        ):
            return connection
        return None


class FakePayloads:
    def __init__(self, uow: FakeMetricUow) -> None:
        self._uow = uow

    async def find_by_identity(self, data: ProviderPayloadInput) -> ProviderPayloadRecord | None:
        assert data.payload_sha256 is not None
        return self._uow.payloads.get(
            (data.provider, data.resource_type, data.external_id, data.payload_sha256)
        )

    async def create(
        self,
        data: ProviderPayloadInput,
        social_account_id: UUID | None,
        content_item_id: UUID | None,
    ) -> ProviderPayloadRecord:
        assert data.payload_sha256 is not None
        record = ProviderPayloadRecord(
            id=uuid4(),
            provider=data.provider,
            resource_type=data.resource_type,
            external_id=data.external_id,
            payload_sha256=data.payload_sha256,
        )
        self._uow.payloads[
            (data.provider, data.resource_type, data.external_id, data.payload_sha256)
        ] = record
        return record


class FakeSnapshots:
    def __init__(self, uow: FakeMetricUow) -> None:
        self._uow = uow

    async def find_by_observation(
        self, content_item_id: UUID, metric_name: str, observed_at: datetime
    ) -> MetricSnapshotRecord | None:
        return self._uow.snapshots.get((content_item_id, metric_name, observed_at))

    async def create(
        self, content_item_id: UUID, provider_payload_id: UUID, data: NormalizedMetricSnapshot
    ) -> MetricSnapshotRecord:
        if self._uow.fail_snapshot_creation:
            raise PersistenceConflictError("simulated metric persistence failure")
        record = MetricSnapshotRecord(
            id=uuid4(),
            content_item_id=content_item_id,
            metric_name=data.metric_name,
            observed_at=data.observed_at,
        )
        self._uow.snapshots[(content_item_id, data.metric_name, data.observed_at)] = record
        return record


class FakeMetricUow:
    def __init__(self, account: SocialAccountRecord, connection: ConnectionRecord | None) -> None:
        self.account = account
        self.connection = connection
        self.content = ContentItemRecord(
            id=UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f"),
            social_account_id=account.id,
            provider_content_id="reel-1",
        )
        self.content_items = FakeContentItems(self)
        self.social_accounts = FakeSocialAccounts(self)
        self.connections = FakeConnections(self)
        self.provider_payloads = FakePayloads(self)
        self.metric_snapshots = FakeSnapshots(self)
        self.payloads: dict[tuple[str, str, str, str], ProviderPayloadRecord] = {}
        self.snapshots: dict[tuple[UUID, str, datetime], MetricSnapshotRecord] = {}
        self.commit_count = 0
        self.rollback_count = 0
        self.fail_snapshot_creation = False
        self._snapshot: (
            tuple[
                dict[tuple[str, str, str, str], ProviderPayloadRecord],
                dict[tuple[UUID, str, datetime], MetricSnapshotRecord],
                int,
            ]
            | None
        ) = None

    async def __aenter__(self) -> FakeMetricUow:
        self._snapshot = deepcopy((self.payloads, self.snapshots, self.commit_count))
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is not None:
            await self.rollback()

    async def lock_account(self, creator_id: UUID, account_id: UUID) -> None:
        assert creator_id == self.account.creator_id and account_id == self.account.id

    async def commit(self) -> None:
        self.commit_count += 1

    async def rollback(self) -> None:
        self.rollback_count += 1
        if self._snapshot is not None:
            self.payloads, self.snapshots, self.commit_count = deepcopy(self._snapshot)


def test_metrics_sync_persists_observations_idempotently_and_appends_history() -> None:
    account = social_account()
    vault = InMemoryTokenVault()
    reference = run(vault.store("access-token"))
    uow = FakeMetricUow(
        account, replace(active_connection(account), access_token_secret_ref=reference)
    )
    provider = FakeMetricsProvider(metrics_result())
    service = SyncContentMetrics(vault, provider, uow)

    first = run(service.execute(command(account)))
    replay = run(service.execute(command(account)))
    provider.result = metrics_result(observed_at=NOW + timedelta(hours=1))
    later = run(service.execute(command(account)))

    assert [snapshot.metric_name for snapshot in first.metrics] == ["views", "reach"]
    assert [snapshot.metric_name for snapshot in replay.metrics] == ["views", "reach"]
    assert len(uow.snapshots) == 4
    assert len(uow.payloads) == 1
    assert later.observed_at == NOW + timedelta(hours=1)
    assert provider.calls == [("access-token", "reel-1")] * 3


def test_metrics_sync_rejects_invalid_context_and_rolls_back_persistence_failure() -> None:
    account = social_account()
    vault = InMemoryTokenVault()
    uow = FakeMetricUow(account, active_connection(account))
    service = SyncContentMetrics(vault, FakeMetricsProvider(metrics_result()), uow)

    with pytest.raises(ContentSyncError, match="content_item_not_owned"):
        run(service.execute(command(account, creator_id=uuid4())))
    with pytest.raises(ContentSyncError, match="missing_access_token"):
        run(service.execute(command(account)))

    reference = run(vault.store("access-token"))
    uow.connection = replace(active_connection(account), access_token_secret_ref=reference)
    uow.fail_snapshot_creation = True
    with pytest.raises(PersistenceConflictError):
        run(service.execute(command(account)))
    assert not uow.payloads
    assert not uow.snapshots
    assert uow.rollback_count >= 1


def test_metrics_sync_rejects_missing_vault_token_and_connection() -> None:
    account = social_account()
    vault = InMemoryTokenVault()
    reference = run(vault.store("access-token"))
    run(vault.delete(reference))
    uow = FakeMetricUow(
        account, replace(active_connection(account), access_token_secret_ref=reference)
    )
    service = SyncContentMetrics(vault, FakeMetricsProvider(metrics_result()), uow)

    with pytest.raises(ContentSyncError, match="access_token_unavailable"):
        run(service.execute(command(account)))

    uow.connection = None
    with pytest.raises(ContentSyncError, match="active_connection_not_found"):
        run(service.execute(command(account)))


def test_equal_legacy_subject_does_not_supply_unlinked_account_credentials() -> None:
    account = social_account()
    connection = replace(
        active_connection(account),
        social_account_id=None,
        provider_subject_id=account.provider_account_id,
    )
    provider = FakeMetricsProvider(metrics_result())
    service = SyncContentMetrics(InMemoryTokenVault(), provider, FakeMetricUow(account, connection))
    with pytest.raises(ContentSyncError, match="active_connection_not_found"):
        run(service.execute(command(account)))
    assert provider.calls == []


@pytest.mark.parametrize(
    "result",
    [
        OAuthProviderError("authentication_or_permission_failure"),
        OAuthProviderError("rate_limited"),
        OAuthProviderError("network_failure"),
    ],
)
def test_metrics_sync_propagates_sanitized_provider_failures(result: Exception) -> None:
    account = social_account()
    vault = InMemoryTokenVault()
    reference = run(vault.store("access-token"))
    uow = FakeMetricUow(
        account, replace(active_connection(account), access_token_secret_ref=reference)
    )
    with pytest.raises(OAuthProviderError) as raised:
        run(SyncContentMetrics(vault, FakeMetricsProvider(result), uow).execute(command(account)))
    assert "access-token" not in str(raised.value)


def test_metrics_application_has_no_instagram_import_or_type() -> None:
    application_directory = Path(__file__).parents[1] / "src" / "app" / "social" / "application"
    application_source = "\n".join(path.read_text() for path in application_directory.glob("*.py"))
    assert "instagram" not in application_source.lower()


def social_account() -> SocialAccountRecord:
    return SocialAccountRecord(
        id=UUID("eaafba1a-65da-4431-84c0-82b3b4551d30"),
        creator_id=UUID("a5e923f5-079e-4846-9f60-9cda84e30c51"),
        provider="instagram",
        provider_account_id="17841400000000000",
    )


def active_connection(account: SocialAccountRecord) -> ConnectionRecord:
    return ConnectionRecord(
        id=uuid4(),
        creator_id=account.creator_id,
        provider=account.provider,
        provider_subject_id="app-scoped-principal",
        provider_issuer="test-app",
        social_account_id=account.id,
        status="active",
        granted_scopes=(),
        access_token_secret_ref=None,
        refresh_token_secret_ref=None,
    )


def metrics_result(*, observed_at: datetime = NOW) -> ContentMetricsResult:
    return ContentMetricsResult(
        observations=(
            ProviderMetricObservation(
                metric_name="views", metric_value=Decimal("100"), observed_at=observed_at
            ),
            ProviderMetricObservation(
                metric_name="reach", metric_value=Decimal("80"), observed_at=observed_at
            ),
        ),
        raw_payload={"data": [{"name": "views", "values": [{"value": "100"}]}]},
        provider_api_version="v25.0",
        fetched_at=observed_at,
    )


def command(
    account: SocialAccountRecord, *, creator_id: UUID | None = None
) -> SyncContentMetricsInput:
    return SyncContentMetricsInput(
        creator_id=creator_id or account.creator_id,
        content_item_id=UUID("d3c34e2d-387c-4329-b8df-aa03d4d2fb4f"),
    )


def run[T](awaitable: Coroutine[object, object, T]) -> T:
    return asyncio.run(awaitable)


def test_null_issuer_linked_connection_never_calls_metrics_provider() -> None:
    account, vault = social_account(), InMemoryTokenVault()
    reference = run(vault.store("credential"))
    legacy = replace(
        active_connection(account), provider_issuer=None, access_token_secret_ref=reference
    )
    uow, provider = FakeMetricUow(account, legacy), FakeMetricsProvider(metrics_result())
    with pytest.raises(ContentSyncError, match="active_connection_not_found"):
        run(SyncContentMetrics(vault, provider, uow).execute(command(account)))
    assert not provider.calls
