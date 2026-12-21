"""The exact bounded evidence projection used by inference and commit validation."""

from typing import Any
from uuid import UUID

from app.creator_studio.contracts import Script, StudioGenerationError, validate_references

REFERENCE_POLICY = "supported-uses-subset-v1"


def align_reference_ids(script: Script) -> Script:
    """Drop merely listed sources; never manufacture an application or its support.

    Missing declarations/applications still fail strict validation. An edit removing
    a prior reference still needs an explicit reason after this normalization.
    """
    used = {use.content_id for use in script.reference_uses}
    if used and used < set(script.reference_ids):
        return Script.model_validate(
            {
                **script.model_dump(),
                "reference_ids": [
                    identity for identity in script.reference_ids if identity in used
                ],
            }
        )
    return script


def evidence_projection(context: dict[str, Any]) -> list[dict[str, Any]]:
    projected: list[dict[str, Any]] = []
    for index, entry in enumerate(context.get("sources", [])):
        profile = entry["profile"]
        source = profile["source"]
        frames = profile.get("observations", {}).get("frames", [])
        projected.append(
            {
                "evidence_id": f"E{index + 1}",
                "readiness": profile["readiness"],
                "publication_facts": {"published_at": source.get("published_at")},
                "caption": str(source.get("caption") or "")[:400],
                "transcript": str(source.get("transcript") or "")[:800],
                "ocr": "\n".join(str(frame.get("ocr_text") or "") for frame in frames)[:800],
                "ai_hypotheses": {
                    key: value[:180] if isinstance(value, str) else value
                    for key, value in profile["ai_hypotheses"].items()
                    if value is not None and value != []
                },
                "statistical_facts": [
                    {key: value for key, value in fact.items() if key != "id"}
                    for fact in profile["statistical_facts"]
                ],
                "comparable_performance": {
                    key: [
                        {name: item for name, item in fact.items() if name != "snapshot_ids"}
                        for fact in value
                    ]
                    if key == "metrics"
                    else value
                    for key, value in entry["comparable_performance"].items()
                    if key != "metric_id"
                }
                if entry.get("comparable_performance")
                else None,
                "missing": profile["missing"],
                "limitations": profile.get("limitations", []),
            }
        )
    return projected


def validate_source_support(script: Script, context: dict[str, Any]) -> None:
    sources = context.get("sources", [])
    previous = context.get("previous")
    validate_references(
        script,
        {UUID(source["content_id"]) for source in sources},
        {UUID(value) for value in previous["reference_ids"]} if previous else set(),
    )
    evidence = {
        UUID(source["content_id"]): projected
        for source, projected in zip(sources, evidence_projection(context), strict=True)
    }
    references = set(script.reference_ids)
    if {use.content_id for use in script.reference_uses} != references:
        raise StudioGenerationError(
            "insufficient_evidence", fields=["reference_ids", "reference_uses"]
        )
    for use in script.reference_uses:
        if (
            use.content_id not in evidence
            or use.quote not in evidence[use.content_id][use.field]
            or use.scene_index >= len(script.scenes)
        ):
            raise StudioGenerationError("invalid_source_reference")
