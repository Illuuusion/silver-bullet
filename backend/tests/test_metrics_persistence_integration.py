import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from os import environ
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from app.content.models import ContentItem, ContentKind, MetricSnapshot
from app.creators.models import Creator
from app.infrastructure.database import SessionLocal, engine
from app.infrastructure.persistence.social_content import SqlAlchemyIngestionUnitOfWork
from app.social.application.dtos import NormalizedMetricSnapshot, ProviderPayloadInput
from app.social.models import ProviderPayload, SocialAccount, SocialPlatform


@pytest.mark.integration
@pytest.mark.asyncio
async def test_metric_snapshots_are_append_only_and_payloads_are_deduplicated() -> None:
    if environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("set RUN_POSTGRES_INTEGRATION=1 to run PostgreSQL integration tests")

    now = datetime(2026, 9, 7, tzinfo=UTC)
    creator_id, account_id, content_id = uuid4(), uuid4(), uuid4()
    external_id = f"metrics-{uuid4()}"
    async with SessionLocal() as session:
        session.add(Creator(id=creator_id, display_name="Metric integration creator"))
        await session.flush()
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=f"account-{uuid4()}",
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        session.add(
            ContentItem(
                id=content_id,
                social_account_id=account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=external_id,
                kind=ContentKind.SHORT_VIDEO,
                caption=None,
                permalink=None,
                published_at=now,
                duration_seconds=None,
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.commit()
    try:
        payload_data = ProviderPayloadInput(
            provider="instagram",
            resource_type="metrics",
            external_id=external_id,
            payload={"data": [{"name": "views", "value": 100}]},
            provider_api_version="v25.0",
            fetched_at=now,
        )
        payload_data = replace(
            payload_data,
            payload_sha256=sha256(
                json.dumps(payload_data.payload, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
        )
        async with SqlAlchemyIngestionUnitOfWork() as uow:
            payload = await uow.provider_payloads.create(payload_data, account_id, content_id)
            for name, value in (("views", Decimal("100")), ("reach", Decimal("80"))):
                await uow.metric_snapshots.create(
                    content_id,
                    payload.id,
                    NormalizedMetricSnapshot(
                        metric_name=name,
                        metric_value=value,
                        observed_at=now,
                        fetched_at=now,
                        provider_payload=payload_data,
                    ),
                )
            await uow.commit()
        async with SqlAlchemyIngestionUnitOfWork() as uow:
            same_payload = await uow.provider_payloads.find_by_identity(payload_data)
            existing = await uow.metric_snapshots.find_by_observation(content_id, "views", now)
            assert same_payload is not None and existing is not None
            await uow.metric_snapshots.create(
                content_id,
                same_payload.id,
                NormalizedMetricSnapshot(
                    metric_name="views",
                    metric_value=Decimal("120"),
                    observed_at=now + timedelta(hours=1),
                    fetched_at=now + timedelta(hours=1),
                    provider_payload=payload_data,
                ),
            )
            await uow.commit()
        async with SessionLocal() as session:
            snapshots = list(
                (
                    await session.scalars(
                        select(MetricSnapshot).where(MetricSnapshot.content_item_id == content_id)
                    )
                ).all()
            )
            payloads = list(
                (
                    await session.scalars(
                        select(ProviderPayload).where(ProviderPayload.external_id == external_id)
                    )
                ).all()
            )
        assert len(snapshots) == 3
        assert len(payloads) == 1
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(Creator).where(Creator.id == creator_id))
            await session.execute(
                delete(ProviderPayload).where(ProviderPayload.external_id == external_id)
            )
            await session.commit()
        await engine.dispose()
