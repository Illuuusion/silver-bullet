"""Deterministic stored observations; no inference, acquisition or provider calls."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from app.creator_studio.contracts import ReelProfile


def metrics_profile(identity: dict[str, Any]) -> dict[str, Any]:
    facts = {fact["name"]: fact for fact in identity["statistical_facts"]}
    ratios: dict[str, str] = {}
    reach = facts.get("reach")
    for name in ("saves", "shares"):
        value = facts.get(name)
        if (
            reach
            and value
            and Decimal(reach["value"]) > 0
            and reach["observed_at"] == value["observed_at"]
        ):
            ratios[name + "_per_reach_percent"] = str(
                Decimal(value["value"]) * 100 / Decimal(reach["value"])
            )
    fields = [
        "visual_description",
        "theme",
        "hook",
        "story_structure",
        "filming_style",
        "editing_characteristics",
        "cta",
    ]
    return ReelProfile.model_validate(
        {
            "schema": "reel-profile-v1",
            "readiness": "metadata_only",
            "source": identity,
            "observations": {"analysis": "stored_metrics_only", "ratios": ratios},
            "ai_hypotheses": {**dict.fromkeys(fields), "unknown_fields": fields},
            "missing": ["video_frames", "transcript", "ocr"],
            "statistical_facts": identity["statistical_facts"],
            "limitations": [
                "Stored current observations only; missing values are not zero",
                "Lifetime metrics are not age-matched and do not establish causation",
                "Video, speech and on-screen text have not been analyzed",
            ],
            "provenance": {
                "pipeline": "stored-metrics-v1",
                "created_at": datetime.now(UTC).isoformat(),
            },
            "evidence_references": [identity["content_id"]],
        }
    ).model_dump(mode="json", by_alias=True)
