"""Versioned deterministic integrity evaluator for one exported snapshot."""

import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import cast
from uuid import UUID

from app.content.datasets import canonical_bytes

EVALUATOR_VERSION = 1


@dataclass(frozen=True)
class DatasetIntegrityResultV1:
    dataset_id: UUID
    evaluator_version: int
    member_count: int
    passed_count: int
    failed_ordinals: tuple[int, ...]
    result_fingerprint: str


def evaluate_export(
    path: Path, dataset_id: UUID, expected_row_sha256: tuple[str, ...]
) -> DatasetIntegrityResultV1:
    failures: list[int] = []
    passed = 0
    count = 0
    with path.open("rb") as source:
        for count, line in enumerate(source, start=1):
            ordinal = count - 1
            try:
                parsed: object = json.loads(line)
                if not isinstance(parsed, dict):
                    raise ValueError("row is not an object")
                row = cast(dict[str, object], parsed)
                valid = (
                    line.endswith(b"\n")
                    and ordinal < len(expected_row_sha256)
                    and row.get("dataset_id") == str(dataset_id)
                    and row.get("ordinal") == ordinal
                    and row.get("row_schema_version") == 1
                    and canonical_bytes(row) + b"\n" == line
                    and sha256(canonical_bytes(row)).hexdigest() == expected_row_sha256[ordinal]
                )
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
                valid = False
            if not valid:
                failures.append(ordinal)
            else:
                passed += 1
    failures.extend(range(count, len(expected_row_sha256)))
    payload = {
        "dataset_id": str(dataset_id),
        "evaluator_version": EVALUATOR_VERSION,
        "member_count": len(expected_row_sha256),
        "passed_count": passed,
        "failed_ordinals": failures,
    }
    return DatasetIntegrityResultV1(
        dataset_id=dataset_id,
        evaluator_version=EVALUATOR_VERSION,
        member_count=len(expected_row_sha256),
        passed_count=passed,
        failed_ordinals=tuple(failures),
        result_fingerprint=sha256(canonical_bytes(payload)).hexdigest(),
    )
