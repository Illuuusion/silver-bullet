"""Objective opening delivery, schema constraints and truthful progress callbacks."""

import json
from typing import Any

import pytest

from app.creator_studio.contracts import Script, StudioGenerationError
from app.creator_studio.evidence import evidence_projection
from app.creator_studio.quality import align_opening_hook, validate_opening_hook
from app.infrastructure.ollama_studio import OllamaStudio, compact_schema
from test_creator_studio import script
from test_generation_reliability import context, transport, wire_output


def test_hook_must_be_in_opening_not_only_in_explanation_or_later_scene() -> None:
    output = script()
    output.scenes[0].on_screen_text = ""
    with pytest.raises(StudioGenerationError, match="hook_missing_from_opening"):
        validate_opening_hook(output)
    output.scenes[0].on_screen_text = "WHERE is the plant?!"
    validate_opening_hook(output)
    output.scenes[0].on_screen_text = ""
    output.scenes[0].voiceover = "Where is the plant? Here it is."
    validate_opening_hook(output)


def test_compact_schema_preserves_fields_required_and_validation_constraints() -> None:
    original = Script.model_json_schema()
    reduced = compact_schema(original)
    assert "title" in reduced["properties"]
    assert reduced["required"] == original["required"]
    assert reduced["additionalProperties"] is False
    assert reduced["$defs"]["Scene"]["properties"]["end"]["maximum"] == 180
    assert reduced["properties"]["scenes"]["maxItems"] == 20
    assert reduced["$defs"]["ReferenceUse"]["properties"]["quote"]["minLength"] == 8
    assert len(json.dumps(reduced)) < len(json.dumps(original))


def test_evidence_keeps_metrics_separate_from_words_and_hypotheses() -> None:
    data = context()
    profile = data["sources"][0]["profile"]
    profile["source"]["published_at"] = "2026-10-01"
    profile["ai_hypotheses"] = {"hook": "Unverified cause", "theme": None}
    profile["statistical_facts"] = [{"id": "private_metric_id", "value": "1000"}]
    evidence = evidence_projection(data)[0]
    assert evidence["publication_facts"] == {"published_at": "2026-10-01"}
    assert evidence["ai_hypotheses"] == {"hook": "Unverified cause"}
    assert evidence["statistical_facts"] == [{"value": "1000"}]
    assert evidence["transcript"] == ""


@pytest.mark.asyncio
async def test_opening_metadata_alignment_preserves_speech_without_repair() -> None:
    requests: list[dict[str, Any]] = []
    invalid: dict[str, Any] = {**wire_output(), "hook": "Undelivered hook"}
    model = OllamaStudio(
        "http://localhost:11434", transport=transport([invalid, wire_output()], requests)
    )
    stages: list[str] = []

    async def changed(stage: str) -> None:
        stages.append(stage)

    model.on_stage = changed
    result, _ = await model.script(context())
    assert stages == ["generation", "validation"]
    assert len(requests) == 1
    assert result.hook == "Oops!"
    assert result.scenes[0].voiceover == invalid["scenes"][0]["voiceover"]
    assert result.scenes[0].on_screen_text == invalid["scenes"][0]["on_screen_text"]
    validate_opening_hook(result)
    assert model.last_metrics["repair_attempts"] == 0
    assert model.last_metrics["opening_hook_normalized"] == 1
    assert model.last_metrics["validation_seconds"] >= 0


def test_silent_opening_uses_existing_title_or_adds_only_the_models_hook() -> None:
    output = script()
    output.scenes[0].voiceover = ""
    output.scenes[0].on_screen_text = "The dry plant"
    result = align_opening_hook(output)
    assert result.hook == "The dry plant" and result.scenes == output.scenes
    output.scenes[0].on_screen_text = ""
    result = align_opening_hook(output)
    assert result.hook == output.hook == result.scenes[0].on_screen_text
    assert result.scenes[0].action == output.scenes[0].action
    assert result.duration_seconds == output.duration_seconds
    assert output.scenes[0].on_screen_text == ""


@pytest.mark.asyncio
async def test_russian_repair_separates_rules_from_diagnostics_and_rejects_policy_copy() -> None:
    output = wire_output()
    output.update(
        title="Проверка цветка",
        concept="Смешная постановка с цветком",
        hook="Где цветок?",
        camera="Крупный план, чтобы увидеть листья",
        lighting="Свет на листья, чтобы видеть детали",
        sound="Тишина, чтобы слышать реплику",
        editing="Склейка на жесте, чтобы показать реакцию",
        cta="",
        checklist=["No medical/legal/financial advice", "Safe ordinary actions"],
        creative_assumptions=[],
        reference_change_reason="",
    )
    output["scenes"][0].update(
        action="Рука указывает на цветок",
        voiceover="Где цветок?",
        shot="Крупный план",
        on_screen_text="Где цветок?",
    )
    output["intent_coverage"][0]["quote"] = "Рука указывает на цветок"
    output["reference_uses"][0]["application"] = "Крупный план показывает действие с цветком"
    requests: list[dict[str, Any]] = []
    model = OllamaStudio("http://localhost:11434", transport=transport([output], requests))
    with pytest.raises(StudioGenerationError, match="model_language_mismatch"):
        await model.script({**context(), "language": "ru"})
    repair_instruction, diagnostic = requests[1]["messages"][-2:]
    assert repair_instruction["role"] == "system"
    assert "по-русски" in repair_instruction["content"]
    assert "Regenerate" not in repair_instruction["content"]
    assert diagnostic["role"] == "user"
    assert (
        json.loads(diagnostic["content"])["validation_errors"]["code"] == "model_language_mismatch"
    )
    assert "No medical" not in diagnostic["content"]
    assert "checklist.0" in diagnostic["content"]
    assert len(requests) == 2
