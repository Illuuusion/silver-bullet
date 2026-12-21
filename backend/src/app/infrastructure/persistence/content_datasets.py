"""Atomic snapshot creation and bounded JSONL export for ContentRepresentation."""

from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.content.datasets import (
    DATASET_SCHEMA_VERSION,
    ROW_SCHEMA_VERSION,
    DatasetDefinitionV1,
    asset_split,
    canonical_bytes,
    dataset_fingerprint,
    dataset_id,
    materialize_row,
    row_bytes,
    row_fingerprint,
)
from app.content.models import ContentDataset, ContentDatasetMember, ContentRepresentation
from app.infrastructure.database import SessionLocal


@dataclass(frozen=True)
class ExportManifestV1:
    dataset_id: UUID
    dataset_fingerprint: str
    dataset_schema_version: int
    dataset_definition_version: int
    row_schema_version: int
    representation_version: int
    split_policy_version: int
    member_count: int
    definition: dict[str, object]
    file_sha256: str
    format: str = "jsonl-v1"

    def canonical(self) -> dict[str, object]:
        return {
            "dataset_id": str(self.dataset_id),
            "dataset_fingerprint": self.dataset_fingerprint,
            "dataset_schema_version": self.dataset_schema_version,
            "dataset_definition_version": self.dataset_definition_version,
            "row_schema_version": self.row_schema_version,
            "representation_version": self.representation_version,
            "split_policy_version": self.split_policy_version,
            "member_count": self.member_count,
            "definition": self.definition,
            "file_sha256": self.file_sha256,
            "format": self.format,
        }


class BuildContentDataset:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def execute(
        self, representation_ids: Iterable[UUID], definition: DatasetDefinitionV1 | None = None
    ) -> ContentDataset:
        definition = definition or DatasetDefinitionV1()
        ids = list(representation_ids)
        if not ids or len(ids) != len(set(ids)):
            raise ValueError("dataset requires distinct representation IDs")
        async with self._session_factory() as session, session.begin():
            representations: list[ContentRepresentation] = []
            for start in range(0, len(ids), 500):
                representations.extend(
                    (
                        await session.scalars(
                            select(ContentRepresentation).where(
                                ContentRepresentation.id.in_(ids[start : start + 500])
                            )
                        )
                    ).all()
                )
            if len(representations) != len(ids) or any(
                row.representation_version != definition.representation_version
                for row in representations
            ):
                raise ValueError("missing or incompatible representation")
            representations.sort(key=lambda row: (row.source_sha256, str(row.id)))
            ordered_ids = [row.id for row in representations]
            fingerprint = dataset_fingerprint(definition, ordered_ids)
            identity = dataset_id(fingerprint)
            created = await session.scalar(
                insert(ContentDataset)
                .values(
                    id=identity,
                    fingerprint=fingerprint,
                    schema_version=DATASET_SCHEMA_VERSION,
                    definition_version=definition.definition_version,
                    representation_version=definition.representation_version,
                    row_schema_version=ROW_SCHEMA_VERSION,
                    split_policy_version=definition.split_policy_version,
                    definition=definition.canonical(),
                    member_count=len(representations),
                )
                .on_conflict_do_nothing(constraint="content_dataset_fingerprint")
                .returning(ContentDataset.id)
            )
            if created is not None:
                for ordinal, representation in enumerate(representations):
                    split = asset_split(
                        representation.media_asset_id, definition.split_policy_version
                    )
                    row = materialize_row(representation, identity, ordinal, split)
                    session.add(
                        ContentDatasetMember(
                            dataset_id=identity,
                            representation_id=representation.id,
                            ordinal=ordinal,
                            split=split,
                            row_sha256=row_fingerprint(row),
                        )
                    )
                await session.flush()
                await session.execute(
                    update(ContentDataset)
                    .where(ContentDataset.id == identity)
                    .values(is_frozen=True)
                )
            dataset = await session.get(ContentDataset, identity)
            assert dataset is not None and dataset.is_frozen
            return dataset


async def iter_dataset_rows(
    session: AsyncSession, dataset: ContentDataset
) -> AsyncIterator[tuple[ContentDatasetMember, dict[str, object]]]:
    statement = (
        select(ContentDatasetMember, ContentRepresentation)
        .join(
            ContentRepresentation,
            ContentDatasetMember.representation_id == ContentRepresentation.id,
        )
        .where(ContentDatasetMember.dataset_id == dataset.id)
        .order_by(ContentDatasetMember.ordinal)
        .execution_options(yield_per=100)
    )
    result = await session.stream(statement)
    async for member, representation in result:
        yield member, materialize_row(representation, dataset.id, member.ordinal, member.split)


class ExportContentDataset:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def execute(self, identity: UUID, output_path: Path) -> ExportManifestV1:
        async with self._session_factory() as session:
            dataset = await session.get(ContentDataset, identity)
            if dataset is None:
                raise ValueError("dataset does not exist")
            digest = sha256()
            count = 0
            with output_path.open("wb") as output:
                async for member, row in iter_dataset_rows(session, dataset):
                    if row_fingerprint(row) != member.row_sha256:
                        raise ValueError("dataset member row fingerprint mismatch")
                    line = row_bytes(row) + b"\n"
                    output.write(line)
                    digest.update(line)
                    count += 1
            if count != dataset.member_count:
                raise ValueError("dataset member count mismatch")
            manifest = ExportManifestV1(
                dataset_id=dataset.id,
                dataset_fingerprint=dataset.fingerprint,
                dataset_schema_version=dataset.schema_version,
                dataset_definition_version=dataset.definition_version,
                row_schema_version=dataset.row_schema_version,
                representation_version=dataset.representation_version,
                split_policy_version=dataset.split_policy_version,
                member_count=count,
                definition=dataset.definition,
                file_sha256=digest.hexdigest(),
            )
            output_path.with_name(output_path.name + ".manifest.json").write_bytes(
                canonical_bytes(manifest.canonical()) + b"\n"
            )
            return manifest
