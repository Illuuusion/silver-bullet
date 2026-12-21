"""Pure V1 dataset identity, row projection, and canonical serialization."""

import json
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from typing import Any, cast
from uuid import NAMESPACE_URL, UUID, uuid5

from app.content.models import ContentRepresentation

DATASET_SCHEMA_VERSION = 1
ROW_SCHEMA_VERSION = 1
SPLIT_POLICY_VERSION = 1
SUPPORTED_SPLIT_POLICY_VERSIONS = (1, 2)


def canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


@dataclass(frozen=True)
class DatasetDefinitionV1:
    """Caller supplies exact representation IDs; selection is never a live query."""

    representation_version: int = 1
    definition_version: int = 1
    split_policy_version: int = SPLIT_POLICY_VERSION

    def __post_init__(self) -> None:
        if self.representation_version != 1 or self.definition_version < 1:
            raise ValueError("unsupported dataset definition")
        if self.split_policy_version not in SUPPORTED_SPLIT_POLICY_VERSIONS:
            raise ValueError("unsupported split policy")

    def canonical(self) -> dict[str, object]:
        return {
            "selection": "explicit_representation_ids",
            "representation_version": self.representation_version,
        }


def dataset_fingerprint(definition: DatasetDefinitionV1, ordered_ids: list[UUID]) -> str:
    return sha256(
        canonical_bytes(
            {
                "schema_version": DATASET_SCHEMA_VERSION,
                "definition_version": definition.definition_version,
                "definition": definition.canonical(),
                "representation_version": definition.representation_version,
                "row_schema_version": ROW_SCHEMA_VERSION,
                "split_policy_version": definition.split_policy_version,
                "representation_ids": [str(value) for value in ordered_ids],
            }
        )
    ).hexdigest()


def dataset_id(fingerprint: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"content-dataset-v1:{fingerprint}")


def asset_split(asset_id: UUID, policy_version: int = SPLIT_POLICY_VERSION) -> str:
    if policy_version not in SUPPORTED_SPLIT_POLICY_VERSIONS:
        raise ValueError("unsupported split policy")
    bucket = (
        int.from_bytes(
            sha256(f"asset-split-v{policy_version}:{asset_id}".encode()).digest()[:8], "big"
        )
        % 100
    )
    return "train" if bucket < 80 else "validation" if bucket < 90 else "test"


def materialize_row(
    representation: ContentRepresentation, dataset: UUID, ordinal: int, split: str
) -> dict[str, object]:
    """Project only deterministic content evidence; omit STT model location metadata."""
    evidence = cast(dict[str, object], json.loads(canonical_bytes(representation.evidence)))
    transcript = evidence.get("transcript")
    if isinstance(transcript, dict):
        cast(dict[str, object], transcript).pop("model_id", None)
    return {
        "row_schema_version": ROW_SCHEMA_VERSION,
        "dataset_id": str(dataset),
        "ordinal": ordinal,
        "split": split,
        "representation_id": str(representation.id),
        "representation_schema_version": representation.schema_version,
        "representation_version": representation.representation_version,
        "representation_input_sha256": representation.input_sha256,
        "media_asset_id": str(representation.media_asset_id),
        "source_sha256": representation.source_sha256,
        "input_artifact_ids": {
            "video_analysis_id": str(representation.video_analysis_id),
            "transcript_id": str(representation.transcript_id)
            if representation.transcript_id
            else None,
            "audio_analysis_id": str(representation.audio_analysis_id)
            if representation.audio_analysis_id
            else None,
            "ocr_analysis_id": str(representation.ocr_analysis_id)
            if representation.ocr_analysis_id
            else None,
        },
        "duration_seconds": format(Decimal(representation.duration_seconds), "f"),
        "evidence": evidence,
    }


def row_bytes(row: dict[str, Any]) -> bytes:
    return canonical_bytes(row)


def row_fingerprint(row: dict[str, Any]) -> str:
    return sha256(row_bytes(row)).hexdigest()
