"""Opt-in PostgreSQL round trip and database immutability for offline Decisions."""

import asyncio
import json
from datetime import UTC, datetime
from typing import cast
from uuid import uuid4

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import delete, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import QueuePool

from app.creators.models import Creator
from app.decision.context import DecisionContextV1
from app.decision.generate import GenerateDecision, output_bytes
from app.decision.wire import model_context_json
from app.infrastructure.persistence.decisions import DecisionRow, SqlAlchemyDecisionRepository
from app.social.models import SocialAccount, SocialPlatform
from test_decision_v1 import FakeProvider, context, output
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import (
    isolated_migration_db as isolated_migration_db,
)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_persist_exact_context_and_reject_mutation(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id, account_id = uuid4(), uuid4()
    async with db.sessions.begin() as session:
        session.add(Creator(id=creator_id, display_name="offline"))
        await session.flush()
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=datetime.now(UTC),
            )
        )
    ctx = context(creator_id=creator_id, account_id=account_id)

    class NoOpenTransactionProvider(FakeProvider):
        async def generate(self, context_json: str, repair_error: str | None = None) -> str:
            assert cast(QueuePool, db.engine.sync_engine.pool).checkedout() == 0
            return await super().generate(context_json, repair_error)

    provider = NoOpenTransactionProvider([output(ctx).model_dump_json()])
    repository = SqlAlchemyDecisionRepository(db.sessions)
    decision = await GenerateDecision(provider, repository)(ctx)
    persisted_available_at = decision.available_at
    assert persisted_available_at.tzinfo is not None
    assert persisted_available_at.utcoffset() is not None
    equivalent_noncanonical = json.dumps(json.loads(decision.context_json), indent=2)
    with pytest.raises(ValueError, match="not canonical"):
        await repository.insert(
            decision.model_copy(
                update={"decision_id": uuid4(), "context_json": equivalent_noncanonical}
            )
        )
    reloaded = await repository.get(decision.decision_id)
    assert reloaded is not None
    assert reloaded == decision
    assert reloaded.available_at == persisted_available_at
    assert reloaded.available_at.tzinfo is not None
    assert reloaded.available_at.utcoffset() is not None
    assert reloaded.model_dump(mode="json")["available_at"]
    assert reloaded.context_json.encode() == ctx.canonical_json()
    assert DecisionContextV1.model_validate_json(reloaded.context_json).context_fingerprint == (
        ctx.context_fingerprint
    )
    assert provider.seen_context_json == [reloaded.model_context_json]
    assert reloaded.model_context_json == model_context_json(ctx)
    assert reloaded.producer.provider == "fake"
    assert reloaded.producer.model == "fixture"
    assert reloaded.producer.model_digest == "fixture-digest"
    assert reloaded.producer.runtime == "fixture"
    assert reloaded.producer.prompt_version == "decision-v1-prompt-4"
    assert reloaded.producer.config_version == "decision-v1-local-2"
    assert reloaded.producer.validation_version == "decision-v1-policy-2"
    assert reloaded.producer.sampling.temperature == 0
    assert reloaded.producer.sampling.num_predict == 1600
    async with db.sessions() as session:
        row = await session.get(DecisionRow, decision.decision_id)
        assert row is not None
        assert row.context_fingerprint == ctx.context_fingerprint
        assert row.producer_json == decision.producer.model_dump_json()
        assert row.context_json == reloaded.context_json
        assert row.model_context_json == provider.seen_context_json[0]
        assert row.available_at >= row.created_at
        assert row.available_at == persisted_available_at
        assert row.output_json == output_bytes(decision.output).decode("utf-8")
    for mutation in (
        update(DecisionRow)
        .where(DecisionRow.decision_id == decision.decision_id)
        .values(status="abstain"),
        delete(DecisionRow).where(DecisionRow.decision_id == decision.decision_id),
    ):
        with pytest.raises(DBAPIError, match="immutable"):
            async with db.sessions.begin() as session:
                await session.execute(mutation)
    async with db.sessions() as session:
        count = await session.scalar(text("SELECT count(*) FROM decisions"))
    assert count == 1
    await db.engine.dispose()
    with migration_url(db.url), pytest.raises(RuntimeError, match="populated"):
        command.downgrade(alembic_config(), "0035_finalized_evidence_availability")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_empty_0036_downgrade_and_upgrade(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    await db.engine.dispose()
    with migration_url(db.url):
        command.downgrade(alembic_config(), "0035_finalized_evidence_availability")
        command.upgrade(alembic_config(), "head")
    async with db.sessions() as session:
        revision = await session.scalar(text("SELECT version_num FROM alembic_version"))
        assert revision == ScriptDirectory.from_config(alembic_config()).get_current_head()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_decision_availability_uses_insert_time_not_transaction_start(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    creator_id, account_id = uuid4(), uuid4()
    async with db.sessions.begin() as session:
        session.add(Creator(id=creator_id, display_name="availability"))
        await session.flush()
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=datetime.now(UTC),
            )
        )
    ctx = context(creator_id=creator_id, account_id=account_id)
    decision = await GenerateDecision(
        FakeProvider([output(ctx).model_dump_json()]),
        SqlAlchemyDecisionRepository(db.sessions),
    )(ctx)
    inserted_decision_id = None
    database_available_at = None
    async with db.sessions.begin() as session:
        await session.execute(text("SELECT 1"))
        boundary = await session.scalar(text("SELECT clock_timestamp()"))
        assert boundary is not None
        await asyncio.sleep(0.02)
        row = DecisionRow(
            decision_id=uuid4(),
            creator_id=creator_id,
            social_account_id=account_id,
            context_fingerprint=ctx.context_fingerprint,
            decision_schema_version=decision.output.schema_version,
            status=decision.output.status.value,
            context_json=decision.context_json,
            model_context_json=decision.model_context_json,
            output_json=output_bytes(decision.output).decode(),
            producer_json=decision.producer.model_dump_json(),
            generated_at=decision.generated_at,
            attempt_count=1,
        )
        session.add(row)
        await session.flush()
        await session.refresh(row)
        assert row.created_at <= boundary < row.available_at
        inserted_decision_id = row.decision_id
        database_available_at = row.available_at
    assert inserted_decision_id is not None
    reloaded = await SqlAlchemyDecisionRepository(db.sessions).get(inserted_decision_id)
    assert reloaded is not None
    assert reloaded.available_at == database_available_at
    assert reloaded.available_at.tzinfo is not None
    assert reloaded.available_at.utcoffset() is not None
