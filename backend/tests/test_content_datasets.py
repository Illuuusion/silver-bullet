"""Pure dataset row and split invariants."""

from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import pytest

from app.content.datasets import (
    DatasetDefinitionV1,
    asset_split,
    canonical_bytes,
    dataset_fingerprint,
    materialize_row,
    row_bytes,
    row_fingerprint,
)
from app.content.models import ContentRepresentation


def test_canonical_row_omits_local_model_metadata_and_stabilizes_decimal() -> None:
    representation = ContentRepresentation(
        id=uuid4(),
        media_asset_id=uuid4(),
        source_sha256="a" * 64,
        schema_version=1,
        representation_version=1,
        input_sha256="b" * 64,
        video_analysis_id=uuid4(),
        duration_seconds=Decimal("4.000"),
        evidence={
            "timeline": [],
            "transcript": {"text": "hello", "model_id": "/Users/example/model.bin"},
        },
    )
    row = materialize_row(representation, uuid4(), 0, "train")
    data = row_bytes(row)
    assert row["duration_seconds"] == "4.000"
    assert b"/Users/" not in data
    assert b"model_id" not in data
    assert row_fingerprint(row) == sha256(data).hexdigest()
    assert canonical_bytes(row) == data
    with pytest.raises(ValueError):
        canonical_bytes({"bad": float("nan")})


def test_definition_and_asset_split_versions_are_explicit() -> None:
    asset = uuid4()
    assert asset_split(asset) == asset_split(asset)
    assert asset_split(asset, 2) == asset_split(asset, 2)
    members = [uuid4(), uuid4()]
    first = dataset_fingerprint(DatasetDefinitionV1(), members)
    assert first == dataset_fingerprint(DatasetDefinitionV1(), members)
    assert first != dataset_fingerprint(DatasetDefinitionV1(definition_version=2), members)
    assert first != dataset_fingerprint(DatasetDefinitionV1(split_policy_version=2), members)
    assert first != dataset_fingerprint(DatasetDefinitionV1(), members[:1])
    with pytest.raises(ValueError):
        DatasetDefinitionV1(split_policy_version=3)
