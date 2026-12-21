"""Stage 9B snapshot, export, evaluator, and migration proofs on PostgreSQL."""

import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

from app.content.dataset_evaluation import evaluate_export
from app.content.datasets import DatasetDefinitionV1, asset_split
from app.content.models import (
    ContentDataset,
    ContentDatasetMember,
    ContentItem,
    ContentKind,
    ContentMediaAcquisitionState,
    ContentMediaAsset,
    ContentMediaKind,
    ContentRepresentation,
    ContentVideoAnalysis,
)
from app.content.representation import input_sha256
from app.creators.models import Creator
from app.infrastructure.database import Base
from app.infrastructure.persistence.content_datasets import (
    BuildContentDataset,
    ExportContentDataset,
)
from app.social.models import SocialAccount, SocialPlatform
from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)
from test_media_analysis_artifacts_integration import (
    isolated_migration_db as isolated_migration_db,
)


async def seed_representations(
    db: MigrationDatabase, *, first_evidence: dict[str, object] | None = None
) -> tuple[UUID, UUID, UUID]:
    creator_id, account_id = uuid4(), uuid4()
    now = datetime.now(UTC)
    async with db.sessions() as session:
        session.add(Creator(id=creator_id, display_name="dataset fixture"))
        await session.flush()
        session.add(
            SocialAccount(
                id=account_id,
                creator_id=creator_id,
                platform=SocialPlatform.INSTAGRAM,
                external_account_id=str(account_id),
                raw_payload={},
                fetched_at=now,
            )
        )
        await session.flush()
        ids: list[UUID] = []
        for number in range(2):
            item = ContentItem(
                social_account_id=account_id,
                platform=SocialPlatform.INSTAGRAM,
                external_content_id=str(uuid4()),
                kind=ContentKind.SHORT_VIDEO,
                raw_payload={},
                fetched_at=now,
            )
            session.add(item)
            await session.flush()
            source_sha = str(number + 1) * 64
            asset = ContentMediaAsset(
                content_item_id=item.id,
                acquisition_state=ContentMediaAcquisitionState.STORED,
                storage_key=f"dataset-fixture-{number}",
                media_kind=ContentMediaKind.VIDEO,
                content_type="video/mp4",
                byte_size=1,
                sha256=source_sha,
            )
            session.add(asset)
            await session.flush()
            video = ContentVideoAnalysis(
                media_asset_id=asset.id,
                source_sha256=source_sha,
                schema_version=1,
                measurement_version=3,
                config_version="scene-0.30",
                status="observed",
                duration_seconds=Decimal("4.000"),
                width=800,
                height=240,
                frame_rate="25/1",
                has_video_stream=True,
                has_audio_stream=False,
                cut_count=0,
            )
            session.add(video)
            await session.flush()
            representation = ContentRepresentation(
                media_asset_id=asset.id,
                source_sha256=source_sha,
                schema_version=1,
                representation_version=1,
                input_sha256=input_sha256(asset.id, source_sha, video.id, None, None, None),
                video_analysis_id=video.id,
                duration_seconds=Decimal("4.000"),
                evidence=first_evidence
                if number == 0 and first_evidence is not None
                else {
                    "duration_seconds": "4.000",
                    "timeline": [],
                    "transcript": {"status": "not_available"},
                },
            )
            session.add(representation)
            await session.flush()
            ids.append(representation.id)
            if number == 1:
                variant_video = ContentVideoAnalysis(
                    media_asset_id=asset.id,
                    source_sha256=source_sha,
                    schema_version=1,
                    measurement_version=3,
                    config_version="scene-0.31",
                    status="observed",
                    duration_seconds=Decimal("4.000"),
                    width=800,
                    height=240,
                    frame_rate="25/1",
                    has_video_stream=True,
                    has_audio_stream=False,
                    cut_count=0,
                )
                session.add(variant_video)
                await session.flush()
                variant = ContentRepresentation(
                    media_asset_id=asset.id,
                    source_sha256=source_sha,
                    schema_version=1,
                    representation_version=1,
                    input_sha256=input_sha256(
                        asset.id, source_sha, variant_video.id, None, None, None
                    ),
                    video_analysis_id=variant_video.id,
                    duration_seconds=Decimal("4.000"),
                    evidence={
                        "duration_seconds": "4.000",
                        "timeline": [],
                        "transcript": {"status": "not_available"},
                    },
                )
                session.add(variant)
                await session.flush()
                ids.append(variant.id)
        await session.commit()
    return ids[0], ids[1], ids[2]


@pytest.mark.integration
@pytest.mark.asyncio
async def test_snapshot_concurrency_export_evaluation_and_immutability(
    isolated_migration_db: MigrationDatabase, tmp_path: Path
) -> None:
    db = isolated_migration_db
    first_id, second_id, variant_id = await seed_representations(db)
    builder = BuildContentDataset(db.sessions)
    first, concurrent = await asyncio.gather(
        builder.execute([second_id, first_id]), builder.execute([first_id, second_id])
    )
    assert first.id == concurrent.id and first.fingerprint == concurrent.fingerprint
    assert first.is_frozen and first.member_count == 2
    assert (await builder.execute([first_id, second_id])).id == first.id
    with pytest.raises(ValueError, match="distinct"):
        await builder.execute([first_id, first_id])
    with pytest.raises(ValueError, match="missing"):
        await builder.execute([first_id, uuid4()])
    smaller = await builder.execute([first_id])
    changed_version = await builder.execute(
        [first_id, second_id], DatasetDefinitionV1(definition_version=2)
    )
    changed_split = await builder.execute(
        [first_id, second_id], DatasetDefinitionV1(split_policy_version=2)
    )
    same_asset_dataset = await builder.execute([second_id, variant_id])
    assert (
        len(
            {
                first.fingerprint,
                smaller.fingerprint,
                changed_version.fingerprint,
                changed_split.fingerprint,
            }
        )
        == 4
    )
    async with db.sessions() as fresh:
        same_asset_splits = (
            await fresh.scalars(
                select(ContentDatasetMember.split).where(
                    ContentDatasetMember.dataset_id == same_asset_dataset.id
                )
            )
        ).all()
        assert len(same_asset_splits) == 2 and len(set(same_asset_splits)) == 1
        reread = await fresh.get(ContentDataset, first.id)
        assert reread is not None and reread.fingerprint == first.fingerprint
        members = (
            await fresh.scalars(
                select(ContentDatasetMember)
                .where(ContentDatasetMember.dataset_id == first.id)
                .order_by(ContentDatasetMember.ordinal)
            )
        ).all()
        assert [m.representation_id for m in members] == [first_id, second_id]
        assert [m.ordinal for m in members] == [0, 1]
        assert len(members) == reread.member_count
        for member in members:
            representation = await fresh.get(ContentRepresentation, member.representation_id)
            assert representation is not None
            assert member.split == asset_split(representation.media_asset_id)
        assert (
            await fresh.scalar(
                select(func.count())
                .select_from(ContentDataset)
                .where(ContentDataset.id == first.id)
            )
            == 1
        )
    exporter = ExportContentDataset(db.sessions)
    path_a, path_b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    manifest_a = await exporter.execute(first.id, path_a)
    manifest_b = await exporter.execute(first.id, path_b)
    assert path_a.read_bytes() == path_b.read_bytes()
    assert path_a.read_bytes().endswith(b"\n")
    assert manifest_a.canonical() == manifest_b.canonical()
    rows = [json.loads(line) for line in path_a.read_bytes().splitlines()]
    assert [row["representation_id"] for row in rows] == [str(first_id), str(second_id)]
    assert all(
        row["row_schema_version"] == 1 and row["duration_seconds"] == "4.000" for row in rows
    )
    assert b"/Users/" not in path_a.read_bytes()
    expected = tuple(member.row_sha256 for member in members)
    good = evaluate_export(path_a, first.id, expected)
    assert good.passed_count == 2 and good.failed_ordinals == ()
    assert evaluate_export(path_b, first.id, expected) == good
    path_b.write_bytes(path_b.read_bytes().replace(b"4.000", b"5.000", 1))
    assert evaluate_export(path_b, first.id, expected).failed_ordinals == (0,)
    with pytest.raises(DBAPIError, match="membership is immutable"):
        async with db.sessions() as session, session.begin():
            await session.execute(
                text(
                    "INSERT INTO content_dataset_members "
                    "(dataset_id, representation_id, ordinal, split, row_sha256) "
                    "VALUES (:dataset_id, :representation_id, 2, 'train', :row_sha256)"
                ),
                {
                    "dataset_id": first.id,
                    "representation_id": variant_id,
                    "row_sha256": "0" * 64,
                },
            )
    with pytest.raises(DBAPIError):
        async with db.sessions() as session, session.begin():
            await session.execute(
                update(ContentDatasetMember)
                .where(ContentDatasetMember.dataset_id == first.id)
                .values(split="test")
            )
    with pytest.raises(DBAPIError):
        async with db.sessions() as session, session.begin():
            await session.execute(
                text("DELETE FROM content_dataset_members WHERE dataset_id = :id"),
                {"id": first.id},
            )
    with pytest.raises(DBAPIError, match="snapshots are immutable"):
        async with db.sessions() as session, session.begin():
            await session.execute(
                update(ContentDataset).where(ContentDataset.id == first.id).values(member_count=3)
            )
    with pytest.raises(DBAPIError, match="snapshots are immutable"):
        async with db.sessions() as session, session.begin():
            await session.execute(
                text("DELETE FROM content_datasets WHERE id = :id"), {"id": first.id}
            )
    async with db.sessions() as fresh:
        unchanged = await fresh.get(ContentDataset, first.id)
        assert unchanged is not None and unchanged.is_frozen
        assert unchanged.member_count == 2 and unchanged.fingerprint == first.fingerprint
        assert (
            await fresh.scalar(
                select(func.count())
                .select_from(ContentDatasetMember)
                .where(ContentDatasetMember.dataset_id == first.id)
            )
            == unchanged.member_count
        )
    manifest_after = await exporter.execute(first.id, tmp_path / "after.jsonl")
    assert manifest_after.file_sha256 == manifest_a.file_sha256
    assert (tmp_path / "after.jsonl").read_bytes() == path_a.read_bytes()
    with migration_url(db.url), pytest.raises(RuntimeError, match="cannot downgrade"):
        command.downgrade(alembic_config(), "0029_content_representation")


@pytest.mark.integration
@pytest.mark.asyncio
async def test_0030_empty_downgrade_and_upgrade(isolated_migration_db: MigrationDatabase) -> None:
    with migration_url(isolated_migration_db.url):
        command.downgrade(alembic_config(), "0029_content_representation")
        command.upgrade(alembic_config(), "0030_content_datasets")
    async with isolated_migration_db.sessions() as session:
        assert await session.scalar(text("SELECT COUNT(*) FROM content_datasets")) == 0
        for table_name in ("content_datasets", "content_dataset_members"):
            columns = set(
                (
                    await session.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_name = :table_name"
                        ),
                        {"table_name": table_name},
                    )
                ).scalars()
            )
            assert columns == set(Base.metadata.tables[table_name].c.keys())
