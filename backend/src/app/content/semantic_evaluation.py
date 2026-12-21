"""Small deterministic human-label evaluation for Stage 9C outputs."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from app.content.datasets import canonical_bytes

LABEL_SCHEMA_VERSION = 1
ProducerIdentity = tuple[str, str, str, str, int, int]
_BINARY_FIELDS = frozenset(("hook.present", "call_to_action.present"))
_TOPIC_VALUES = frozenset(("agree", "related", "disagree", "uncertain"))


@dataclass(frozen=True)
class HumanLabel:
    representation_id: UUID
    field: str
    label: str
    reviewer_id: str
    notes: str | None = None
    annotation_id: UUID | None = None

    def __post_init__(self) -> None:
        if self.field in _BINARY_FIELDS:
            valid = self.label in {"true", "false"} and self.annotation_id is None
        elif self.field == "primary_topic_agreement":
            valid = self.label in _TOPIC_VALUES and self.annotation_id is not None
        else:
            valid = False
        if not valid or not self.reviewer_id or len(self.reviewer_id) > 80:
            raise ValueError("invalid human semantic label")
        if self.notes is not None and len(self.notes) > 500:
            raise ValueError("notes exceed 500 characters")

    @property
    def fingerprint(self) -> str:
        return sha256(
            canonical_bytes(
                {
                    "schema_version": LABEL_SCHEMA_VERSION,
                    "representation_id": str(self.representation_id),
                    "field": self.field,
                    "label": self.label,
                    "reviewer_id": self.reviewer_id,
                    "notes": self.notes,
                    "annotation_id": str(self.annotation_id) if self.annotation_id else None,
                }
            )
        ).hexdigest()


@dataclass(frozen=True)
class SemanticPrediction:
    representation_id: UUID
    producer: ProducerIdentity
    hook_present: bool | None
    cta_present: bool | None
    primary_topic: str | None


@dataclass(frozen=True)
class BinaryEvaluation:
    producer: ProducerIdentity
    field: str
    labeled_count: int
    covered_count: int
    accuracy: float | None
    precision: float | None
    recall: float | None
    disagreement_count: int


def evaluate_binary(
    labels: tuple[HumanLabel, ...], predictions: tuple[SemanticPrediction, ...]
) -> tuple[BinaryEvaluation, ...]:
    # One review per representation/field is required; conflicting reviewer labels
    # must be adjudicated outside this deliberately narrow evaluator.
    lookup: dict[tuple[UUID, str], HumanLabel] = {}
    for label in labels:
        key = (label.representation_id, label.field)
        if key in lookup and lookup[key].label != label.label:
            raise ValueError("conflicting human labels require adjudication")
        lookup[key] = label
    cohorts: dict[ProducerIdentity, list[SemanticPrediction]] = defaultdict(list)
    for prediction in predictions:
        cohorts[prediction.producer].append(prediction)
    result: list[BinaryEvaluation] = []
    for producer, rows in sorted(cohorts.items()):
        for field in sorted(_BINARY_FIELDS):
            reference = {label.representation_id for label in labels if label.field == field}
            pairs: list[tuple[bool, bool]] = []
            for row in rows:
                label = lookup.get((row.representation_id, field))
                value = row.hook_present if field == "hook.present" else row.cta_present
                if label is not None and value is not None:
                    pairs.append((label.label == "true", value))
            correct = sum(truth == predicted for truth, predicted in pairs)
            tp = sum(truth and predicted for truth, predicted in pairs)
            fp = sum(not truth and predicted for truth, predicted in pairs)
            fn = sum(truth and not predicted for truth, predicted in pairs)
            result.append(
                BinaryEvaluation(
                    producer,
                    field,
                    len(reference),
                    len(pairs),
                    correct / len(pairs) if pairs else None,
                    tp / (tp + fp) if tp + fp else None,
                    tp / (tp + fn) if tp + fn else None,
                    len(pairs) - correct,
                )
            )
    return tuple(result)


@dataclass(frozen=True)
class TopicFragmentation:
    producer: ProducerIdentity
    unique_topic_count: int
    singleton_count: int
    below_stage_11_minimum_count: int


def topic_fragmentation(
    predictions: tuple[SemanticPrediction, ...], minimum_group_size: int = 5
) -> tuple[TopicFragmentation, ...]:
    by_producer: dict[ProducerIdentity, Counter[str]] = defaultdict(Counter)
    for row in predictions:
        if row.primary_topic:
            by_producer[row.producer][row.primary_topic] += 1
    return tuple(
        TopicFragmentation(
            producer,
            len(counts),
            sum(n == 1 for n in counts.values()),
            sum(n < minimum_group_size for n in counts.values()),
        )
        for producer, counts in sorted(by_producer.items())
    )
