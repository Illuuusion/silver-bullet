"""Fabricated bilingual authors; no provider payloads, media, credentials or downloads."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.analytics.metric_horizons import MetricSnapshotObservation

NOTE = {
    "en": "Show how I clear my desk in three small steps before breakfast. "
    "A phone, a window, one person. A gentle funny ending. About 30 seconds.",
    "ru": "Показать, как я освобождаю стол за три маленьких шага перед завтраком. "
    "Телефон, окно, один человек. Добрый смешной финал. Около 30 секунд.",
}
CASES = ("many", "mixed", "new")


def author(case: str) -> tuple[list[dict[str, Any]], list[MetricSnapshotObservation]]:
    sources: list[dict[str, Any]] = []
    observations: list[MetricSnapshotObservation] = []
    count = {"many": 60, "mixed": 8, "new": 0}[case]
    for index in range(count):
        content_id = UUID(int=1000 + index)
        published = datetime(2026, 5, 1, tzinfo=UTC) + timedelta(days=index)
        stronger = index < (12 if case == "many" else 2)
        # Older examples have fewer views but stronger normalized useful actions.
        caption = (
            "Освобождаю стол: сначала убираю кружку, затем складываю бумаги, "
            "в финале кладу на чистый стол одну крошку. "
            "Clear my desk: remove the mug, stack the papers, finish with one crumb."
            if stronger
            else "Освобождаю стол: сначала перечисляю вещи, затем показываю стол целиком. "
            "Clear my desk: list the objects, then show the whole desk."
        )
        sources.append(
            {
                "id": str(UUID(int=2000 + index)),
                "content_id": str(content_id),
                "token": "synthetic",
                "profile": {
                    "schema": "reel-profile-v1",
                    "readiness": "metadata_only",
                    "source": {
                        "content_id": str(content_id),
                        "caption": caption,
                        "published_at": published.isoformat(),
                        "transcript": None,
                    },
                    "observations": {},
                    "ai_hypotheses": {},
                    "statistical_facts": [],
                    "missing": ["video_frames", "transcript", "ocr"],
                    "limitations": ["Synthetic caption and observations; no video analysis."],
                    "provenance": {"kind": "synthetic_fixture"},
                    "evidence_references": [str(content_id)],
                },
            }
        )
        metrics = {
            "views": 1000 if stronger else 50000 + index,
            "reach": 800 if stronger else 40000,
            "saves": 80 if stronger else 8,
            "shares": 40 if stronger else 4,
        }
        for ordinal, (name, value) in enumerate(metrics.items()):
            # Mixed author has incomplete share coverage; never fill it with zero.
            if case == "mixed" and name == "shares" and index >= 3:
                continue
            observations.append(
                MetricSnapshotObservation(
                    UUID(int=10000 + index * 10 + ordinal),
                    content_id,
                    name,
                    Decimal(value),
                    published + timedelta(days=7, hours=1),
                )
            )
    return sources, observations
