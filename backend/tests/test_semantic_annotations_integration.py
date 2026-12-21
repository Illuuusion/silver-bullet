"""Stage 9C immutable PostgreSQL persistence and transaction proofs."""

import asyncio
from os import environ
from typing import cast
from uuid import UUID, uuid4

import pytest
from alembic import command
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

from app.config import get_settings
from app.content.models import ContentRepresentation, ContentSemanticAnnotation
from app.content.semantic_annotations import (
    EvidenceReferenceError,
    SemanticAnnotationPayloadV1,
    SemanticFact,
    SemanticPresence,
    SemanticProducer,
    SemanticTopic,
)
from app.infrastructure.database import Base
from app.infrastructure.ollama_semantic_annotations import OllamaSemanticAnnotationProvider
from app.infrastructure.persistence.content_datasets import BuildContentDataset
from app.infrastructure.persistence.content_semantic_annotations import (
    AnnotateContentRepresentation,
    ContentSemanticAnnotationReads,
    evaluate_semantic_dataset,
)
from test_content_datasets_integration import seed_representations
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import (
    isolated_migration_db as isolated_migration_db,
)


class FakeProvider:
    def __init__(
        self, model: str = "fake-v1", prompt_version: int = 1, config_version: str = "test-config-1"
    ) -> None:
        self.producer = SemanticProducer(
            "test", model, "fake-runtime-1", config_version, prompt_version
        )
        self.calls = 0
        self.delay = 0.0
        self.failure: Exception | None = None
        self.payload: SemanticAnnotationPayloadV1 | None = None
        self.probe: object | None = None

    async def annotate(self, input_data: object) -> SemanticAnnotationPayloadV1:
        self.calls += 1
        if self.probe is not None:
            await self.probe()  # type: ignore[operator]
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.failure:
            raise self.failure
        if self.payload:
            return self.payload
        return SemanticAnnotationPayloadV1(
            content_summary=SemanticFact(
                text="A morning routine is described.", evidence_refs=["T0"]
            ),
            primary_topic=SemanticTopic(text="morning routine", evidence_refs=["T0"]),
            hook=SemanticPresence(
                present=True, description="Opening tips promise", evidence_refs=["T0"]
            ),
            call_to_action=SemanticPresence(
                present=True, description="Follow", evidence_refs=["T1"]
            ),
        )


async def semantic_source(db: MigrationDatabase) -> UUID:
    first, _, _ = await seed_representations(
        db,
        first_evidence={
            "duration_seconds": "4.000",
            "timeline": [
                {
                    "kind": "transcript_segment",
                    "id": str(uuid4()),
                    "ordinal": 0,
                    "timestamp_seconds": "0",
                    "end_seconds": "2",
                    "text": "Three tips for improving your morning routine.",
                },
                {
                    "kind": "transcript_segment",
                    "id": str(uuid4()),
                    "ordinal": 1,
                    "timestamp_seconds": "2",
                    "end_seconds": "4",
                    "text": "Follow for more productivity tips.",
                },
                {
                    "kind": "ocr_frame",
                    "id": str(uuid4()),
                    "ordinal": 0,
                    "timestamp_seconds": "1",
                    "recognized_text": "Morning routine",
                },
                {"kind": "cut", "id": str(uuid4()), "ordinal": 0, "timestamp_seconds": "2"},
            ],
        },
    )
    return first


@pytest.mark.integration
@pytest.mark.asyncio
async def test_persistence_identity_concurrency_fresh_session_and_immutability(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    source_id = await semantic_source(db)
    provider = FakeProvider()
    provider.delay = 0.05
    annotator = AnnotateContentRepresentation(provider, db.sessions)
    first, second = await asyncio.gather(annotator.execute(source_id), annotator.execute(source_id))
    assert first.id == second.id
    assert (await annotator.execute(source_id)).id == first.id
    assert provider.calls == 2
    reads = ContentSemanticAnnotationReads(db.sessions)
    assert (await reads.get(first.id)).id == first.id  # type: ignore[union-attr]
    assert (await reads.get_exact(first.identity_sha256)).id == first.id  # type: ignore[union-attr]
    assert (await reads.get_for_representation(source_id, first.identity_sha256)).id == first.id  # type: ignore[union-attr]
    async with db.sessions() as fresh:
        row = await fresh.get(ContentSemanticAnnotation, first.id)
        source = await fresh.get(ContentRepresentation, source_id)
        assert row is not None and source is not None
        assert row.representation_id == source.id
        assert row.provider == "test" and row.model == "fake-v1"
        assert row.prompt_template_version == 1 and row.config_version == "test-config-1"
        cta = cast(dict[str, object], row.payload["call_to_action"])
        timeline = cast(list[dict[str, object]], source.evidence["timeline"])
        assert cta["evidence_refs"] == [timeline[1]["id"]]
        assert len(row.input_fingerprint) == len(row.output_fingerprint) == 64
        assert await fresh.scalar(select(func.count()).select_from(ContentSemanticAnnotation)) == 1
    other_model = await AnnotateContentRepresentation(FakeProvider("fake-v2"), db.sessions).execute(
        source_id
    )
    other_prompt = await AnnotateContentRepresentation(
        FakeProvider(prompt_version=2), db.sessions
    ).execute(source_id)
    other_config = await AnnotateContentRepresentation(
        FakeProvider(config_version="test-config-2"), db.sessions
    ).execute(source_id)
    assert len({first.id, other_model.id, other_prompt.id, other_config.id}) == 4
    with pytest.raises(DBAPIError, match="immutable"):
        async with db.sessions() as session, session.begin():
            await session.execute(
                update(ContentSemanticAnnotation)
                .where(ContentSemanticAnnotation.id == first.id)
                .values(status="insufficient_evidence")
            )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_failures_transaction_boundary_dataset_and_absence(
    isolated_migration_db: MigrationDatabase,
) -> None:
    db = isolated_migration_db
    source_id = await semantic_source(db)
    provider = FakeProvider()

    async def probe() -> None:
        async with db.sessions() as session:
            idle_transactions = await session.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                    "AND state = 'idle in transaction' AND pid <> pg_backend_pid()"
                )
            )
            assert idle_transactions == 0

    provider.probe = probe
    row = await AnnotateContentRepresentation(provider, db.sessions).execute(source_id)
    assert row.status == "completed"
    source_b, same_asset_a, same_asset_b = await seed_representations(db)
    # A newer distinct source never changes the old annotation.
    assert source_b != source_id
    assert (
        await ContentSemanticAnnotationReads(db.sessions).get(row.id)
    ).representation_id == source_id  # type: ignore[union-attr]
    failing = FakeProvider("fail-v1")
    failing.failure = TimeoutError("model unavailable")
    with pytest.raises(TimeoutError):
        await AnnotateContentRepresentation(failing, db.sessions).execute(source_id)
    invalid = FakeProvider("bad-refs")
    invalid.payload = SemanticAnnotationPayloadV1(
        content_summary=SemanticFact(text="Unsupported", evidence_refs=["T999"]),
        primary_topic=None,
        hook=SemanticPresence(present=False),
        call_to_action=SemanticPresence(present=False),
    )
    with pytest.raises(EvidenceReferenceError):
        await AnnotateContentRepresentation(invalid, db.sessions).execute(source_id)
    async with db.sessions() as session:
        assert (
            await session.scalar(select(func.count()).select_from(ContentSemanticAnnotation)) == 1
        )
    dataset = await BuildContentDataset(db.sessions).execute([source_id, source_b])
    evaluation = await evaluate_semantic_dataset(
        dataset.id,
        annotator=AnnotateContentRepresentation(provider, db.sessions),
        session_factory=db.sessions,
    )
    assert evaluation["member_count"] == 2
    assert evaluation["completed_count"] == 1
    assert evaluation["insufficient_evidence_count"] == 1
    assert evaluation["failed_count"] == 0
    # Two exact representations of one asset keep distinct, readable annotations.
    same_asset_first = await AnnotateContentRepresentation(provider, db.sessions).execute(
        same_asset_a
    )
    same_asset_second = await AnnotateContentRepresentation(provider, db.sessions).execute(
        same_asset_b
    )
    assert same_asset_first.id != same_asset_second.id
    assert (
        await ContentSemanticAnnotationReads(db.sessions).get(same_asset_first.id)
    ).representation_id == same_asset_a  # type: ignore[union-attr]
    async with db.sessions() as session:
        unchanged = await session.get(ContentRepresentation, source_id)
        assert unchanged is not None
        timeline = cast(list[dict[str, object]], unchanged.evidence["timeline"])
        assert str(timeline[0]["text"]).startswith("Three tips")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_0031_migration_inventory_and_empty_downgrade(
    isolated_migration_db: MigrationDatabase,
) -> None:
    with migration_url(isolated_migration_db.url):
        command.downgrade(alembic_config(), "0030_content_datasets")
        command.upgrade(alembic_config(), "0031_content_semantic_annotations")
    async with isolated_migration_db.sessions() as session:
        columns = set(
            (
                await session.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'content_semantic_annotations'"
                    )
                )
            ).scalars()
        )
        # Stage 11.5 adds write availability only in 0034, after this inventory.
        assert columns == set(Base.metadata.tables["content_semantic_annotations"].c.keys()) - {
            "available_at"
        }


@pytest.mark.integration
@pytest.mark.asyncio
async def test_opt_in_real_local_semantic_model(
    isolated_migration_db: MigrationDatabase,
) -> None:
    if environ.get("RUN_OLLAMA_SEMANTIC_INTEGRATION") != "1":
        pytest.skip("set RUN_OLLAMA_SEMANTIC_INTEGRATION=1 when local model is available")
    source_id = await semantic_source(isolated_migration_db)
    provider = await OllamaSemanticAnnotationProvider.from_local_runtime(get_settings())
    row = await AnnotateContentRepresentation(provider, isolated_migration_db.sessions).execute(
        source_id
    )
    assert row.status == "completed"
    assert row.model.startswith(get_settings().ollama_model + "@")
    assert row.payload["content_summary"] is not None
    assert row.payload["call_to_action"] is not None
    cta = cast(dict[str, object], row.payload["call_to_action"])
    assert cta["present"] is True
    assert len(cast(list[str], cta["evidence_refs"])) >= 1
