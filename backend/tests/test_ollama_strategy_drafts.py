import json
from typing import cast
from uuid import UUID

import httpx
import pytest

from app.config import Settings
from app.infrastructure.ollama_strategy_drafts import SYSTEM_PROMPT, OllamaStrategyDraftProvider
from app.planning.strategy_drafts import (
    STRATEGY_DRAFT_PROMPT_VERSION,
    StrategyDraftEvidenceItem,
    StrategyDraftEvidenceRole,
    StrategyDraftGenerationRequest,
    StrategyDraftProviderError,
)


def request() -> StrategyDraftGenerationRequest:
    return StrategyDraftGenerationRequest(
        UUID("be63f830-cb39-4513-a1d5-6c8a778bf727"),
        (
            StrategyDraftEvidenceItem("signal:test", {"value": "safe"}),
            StrategyDraftEvidenceItem("content_understanding_evidence", {"value": "safe"}),
        ),
        ("views",),
    )


def test_prompt_requires_neutral_structural_experiments_and_specific_titles() -> None:
    assert STRATEGY_DRAFT_PROMPT_VERSION == "strategy-draft-v2.5"
    assert "limited" in SYSTEM_PROMPT
    assert "increase, decrease" in SYSTEM_PROMPT
    assert "shorter versus" in SYSTEM_PROMPT
    assert "Titles must name the subject" in SYSTEM_PROMPT
    assert "CONTENT_PERFORMANCE_RELATIONSHIP" in SYSTEM_PROMPT
    assert "not causal rules" in SYSTEM_PROMPT


@pytest.mark.asyncio
async def test_ollama_adapter_sends_schema_and_parses_typed_output() -> None:
    captured: dict[str, object] = {}

    async def handler(http_request: httpx.Request) -> httpx.Response:
        assert str(http_request.url) == "http://ollama.test/api/chat"
        captured.update(cast(dict[str, object], json.loads(http_request.content)))
        return httpx.Response(
            200,
            json={
                "message": {
                    "content": json.dumps(
                        {
                            "schema_version": "2",
                            "summary": "Summary",
                            "directions": [
                                {
                                    "title": "Title",
                                    "observation": "A metric is present.",
                                    "hypothesis": "This may be worth testing.",
                                    "evidence_refs": ["signal:test"],
                                    "experiment": "Compare two variants.",
                                    "success_metrics": ["views"],
                                    "uncertainty": "low",
                                }
                            ],
                        }
                    )
                }
            },
        )

    provider = OllamaStrategyDraftProvider(
        Settings(ollama_base_url="http://ollama.test", ollama_model="qwen3:14b"),
        httpx.MockTransport(handler),
    )
    result = await provider.generate(request())
    assert captured["model"] == "qwen3:14b"
    assert captured["think"] is False
    assert captured["stream"] is False
    assert cast(dict[str, object], captured["options"])["num_predict"] == 1200
    assert cast(dict[str, object], captured["format"])["additionalProperties"] is False
    schema = cast(dict[str, object], captured["format"])
    definitions = cast(dict[str, object], schema["$defs"])
    direction = cast(dict[str, object], definitions["StrategyDirectionV2"])
    direction_properties = cast(dict[str, object], direction["properties"])
    success_metrics = cast(dict[str, object], direction_properties["success_metrics"])
    evidence_refs = cast(dict[str, object], direction_properties["evidence_refs"])
    assert cast(dict[str, object], success_metrics["items"])["enum"] == ["views"]
    assert cast(dict[str, object], evidence_refs["items"])["enum"] == [
        "signal:test",
        "content_understanding_evidence",
    ]
    user_message = cast(list[dict[str, object]], captured["messages"])[1]
    request_payload = json.loads(cast(str, user_message["content"]))
    assert request_payload["ALLOWED_SUCCESS_METRICS"] == ["views"]
    assert request_payload["ALLOWED_EVIDENCE_REFS"] == [
        "signal:test",
        "content_understanding_evidence",
    ]
    assert result.output.directions[0].evidence_refs == ("signal:test",)


@pytest.mark.asyncio
async def test_ollama_adapter_sends_structural_experiment_dimensions() -> None:
    captured: dict[str, object] = {}
    generation_request = StrategyDraftGenerationRequest(
        UUID("be63f830-cb39-4513-a1d5-6c8a778bf727"),
        (
            StrategyDraftEvidenceItem(
                "signal:median_transcript_token_count",
                {},
                StrategyDraftEvidenceRole.CONTENT_STRUCTURE,
                "transcript_token_count",
            ),
            StrategyDraftEvidenceItem(
                "signal:median_transcript_line_count",
                {},
                StrategyDraftEvidenceRole.CONTENT_STRUCTURE,
                "transcript_line_count",
            ),
            StrategyDraftEvidenceItem(
                "signal:median_visual_observation_count",
                {},
                StrategyDraftEvidenceRole.CONTENT_STRUCTURE,
                "visual_observation_count",
            ),
            StrategyDraftEvidenceItem(
                "signal:median_visual_observation_kind_count",
                {},
                StrategyDraftEvidenceRole.CONTENT_STRUCTURE,
                "visual_observation_kind_count",
            ),
            StrategyDraftEvidenceItem(
                "signal:transcript_evidence_coverage",
                {},
                StrategyDraftEvidenceRole.EVIDENCE_COVERAGE,
            ),
            StrategyDraftEvidenceItem(
                "signal:feature_performance_association:artifact:1:duration",
                {
                    "feature_performance": {
                        "feature_name": "duration_ms",
                        "performance_metric": "views",
                    }
                },
                StrategyDraftEvidenceRole.CONTENT_PERFORMANCE_RELATIONSHIP,
            ),
            StrategyDraftEvidenceItem(
                "signal:feature_performance_association:artifact:1:cuts",
                {
                    "feature_performance": {
                        "feature_name": "cuts_per_minute",
                        "performance_metric": "views",
                    }
                },
                StrategyDraftEvidenceRole.CONTENT_PERFORMANCE_RELATIONSHIP,
            ),
        ),
        ("views",),
    )

    async def handler(http_request: httpx.Request) -> httpx.Response:
        captured.update(cast(dict[str, object], json.loads(http_request.content)))
        return httpx.Response(
            200,
            json={
                "message": {
                    "content": json.dumps(
                        {
                            "schema_version": "2",
                            "summary": "Summary.",
                            "directions": [
                                {
                                    "title": "Compare transcript variants",
                                    "observation": "Median transcript token count is available.",
                                    "hypothesis": "The variants may differ in performance.",
                                    "evidence_refs": ["signal:median_transcript_token_count"],
                                    "experiment": (
                                        "Compare two transcript variants with different "
                                        "token counts."
                                    ),
                                    "success_metrics": ["views"],
                                    "uncertainty": "high",
                                }
                            ],
                        }
                    )
                }
            },
        )

    await OllamaStrategyDraftProvider(
        Settings(ollama_base_url="http://ollama.test"), httpx.MockTransport(handler)
    ).generate(generation_request)
    user_message = cast(list[dict[str, object]], captured["messages"])[1]
    request_payload = json.loads(cast(str, user_message["content"]))
    evidence = request_payload["evidence"]
    evidence_by_ref = {item["ref"]: item for item in evidence}
    assert evidence_by_ref["signal:median_transcript_token_count"]["role"] == "CONTENT_STRUCTURE"
    assert evidence_by_ref["signal:median_transcript_token_count"]["experiment_dimension"] == (
        "transcript_token_count"
    )
    assert evidence_by_ref["signal:median_transcript_line_count"]["experiment_dimension"] == (
        "transcript_line_count"
    )
    assert evidence_by_ref["signal:median_visual_observation_count"]["experiment_dimension"] == (
        "visual_observation_count"
    )
    visual_kind_count = evidence_by_ref["signal:median_visual_observation_kind_count"]
    assert visual_kind_count["experiment_dimension"] == (
        "visual_observation_kind_count"
    )
    assert evidence_by_ref["signal:transcript_evidence_coverage"]["experiment_dimension"] is None
    assert evidence_by_ref["signal:transcript_evidence_coverage"]["role"] == "EVIDENCE_COVERAGE"
    duration_relationship = evidence_by_ref[
        "signal:feature_performance_association:artifact:1:duration"
    ]
    cut_relationship = evidence_by_ref["signal:feature_performance_association:artifact:1:cuts"]
    assert duration_relationship["role"] == "CONTENT_PERFORMANCE_RELATIONSHIP"
    assert duration_relationship["fact"]["feature_performance"]["feature_name"] == "duration_ms"
    assert cut_relationship["fact"]["feature_performance"]["feature_name"] == "cuts_per_minute"
    assert len(
        {
            duration_relationship["ref"],
            cut_relationship["ref"],
        }
    ) == 2
    assert request_payload["ALLOWED_EVIDENCE_REFS"][-2:] == [
        "signal:feature_performance_association:artifact:1:duration",
        "signal:feature_performance_association:artifact:1:cuts",
    ]
    schema = cast(dict[str, object], captured["format"])
    definitions = cast(dict[str, object], schema["$defs"])
    direction = cast(dict[str, object], definitions["StrategyDirectionV2"])
    properties = cast(dict[str, object], direction["properties"])
    evidence_refs = cast(dict[str, object], properties["evidence_refs"])
    evidence_ref_items = cast(dict[str, object], evidence_refs["items"])
    allowed_refs = cast(list[str], request_payload["ALLOWED_EVIDENCE_REFS"])
    assert cast(list[str], evidence_ref_items["enum"])[-2:] == allowed_refs[-2:]


@pytest.mark.asyncio
async def test_ollama_adapter_schema_allows_complete_prose_beyond_previous_caps() -> None:
    captured: dict[str, object] = {}
    long_summary = f"{'A' * 500}."
    long_observation = f"{'B' * 400}."

    async def handler(http_request: httpx.Request) -> httpx.Response:
        captured.update(cast(dict[str, object], json.loads(http_request.content)))
        return httpx.Response(
            200,
            json={
                "message": {
                    "content": json.dumps(
                        {
                            "schema_version": "2",
                            "summary": long_summary,
                            "directions": [
                                {
                                    "title": "Title",
                                    "observation": long_observation,
                                    "hypothesis": "This may be worth testing.",
                                    "evidence_refs": ["signal:test"],
                                    "experiment": "Compare two variants.",
                                    "success_metrics": ["views"],
                                    "uncertainty": "medium",
                                }
                            ],
                        }
                    )
                }
            },
        )

    result = await OllamaStrategyDraftProvider(
        Settings(ollama_base_url="http://ollama.test"), httpx.MockTransport(handler)
    ).generate(request())
    schema = cast(dict[str, object], captured["format"])
    properties = cast(dict[str, object], schema["properties"])
    direction_item = cast(
        dict[str, object], cast(dict[str, object], properties["directions"])["items"]
    )
    direction = cast(
        dict[str, object],
        cast(dict[str, object], schema["$defs"])[str(direction_item["$ref"]).split("/")[-1]],
    )
    direction_properties = cast(dict[str, object], direction["properties"])
    assert cast(dict[str, object], properties["summary"])["maxLength"] == 800
    assert cast(dict[str, object], direction_properties["observation"])["maxLength"] == 700
    assert result.output.summary == long_summary
    assert result.output.directions[0].observation == long_observation


@pytest.mark.asyncio
async def test_ollama_adapter_maps_malformed_and_connection_failures() -> None:
    async def malformed(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"content": "{}"}})

    async def unavailable(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("private", request=httpx.Request("POST", "http://x"))

    with pytest.raises(StrategyDraftProviderError):
        await OllamaStrategyDraftProvider(Settings(), httpx.MockTransport(malformed)).generate(
            request()
        )
    with pytest.raises(StrategyDraftProviderError):
        await OllamaStrategyDraftProvider(Settings(), httpx.MockTransport(unavailable)).generate(
            request()
        )
