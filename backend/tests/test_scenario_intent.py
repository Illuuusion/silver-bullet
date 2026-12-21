"""Objective gates stay strict; optional model self-reports never prove semantics."""

import json
from copy import deepcopy
from typing import Any

import pytest

from app.creator_studio.contracts import IntentCoverage, StudioGenerationError
from app.creator_studio.intent import duration_bounds, requirements, validate_intent
from app.infrastructure.ollama_studio import OllamaStudio
from test_creator_studio import script
from test_generation_reliability import context, transport, wire_output


@pytest.mark.parametrize(
    ("note", "bounds"),
    [
        ("Снять секунд на 30.", (27, 33)),
        ("Хочу за 45 секунд объяснить пример", (45, 45)),
        ("примерно 30 секунд", (27, 33)),
        ("примерно на 30 секунд", (27, 33)),
        ("about 30 seconds", (27, 33)),
        ("approximately 30 seconds", (27, 33)),
        ("a 30-second story", (30, 30)),
        ("снять сегодня на один телефон", None),
    ],
)
def test_explicit_numeric_duration(note: str, bounds: tuple[int, int] | None) -> None:
    assert duration_bounds({"note": note}) == bounds


def test_edit_duration_overrides_original_but_conflicting_durations_abstain() -> None:
    assert duration_bounds({"note": "45 seconds", "feedback": "Make it 30 seconds"}) == (30, 30)
    with pytest.raises(StudioGenerationError, match="intent_duration_ambiguous"):
        duration_bounds({"note": "30 seconds or 45 seconds"})


def test_all_notification_actions_and_limits_survive_extraction() -> None:
    note = (
        "За 45 секунд: уведомление отвлекло, вернулся и забыл мысль, выключил звук, "
        "записал следующий шаг, закончил маленькую задачу. "
        "Один актёр, без научных обещаний и сложной графики."
    )
    extracted = requirements({"note": note})
    assert [item.quote for item in extracted][1:6] == [
        "уведомление отвлекло",
        "вернулся и забыл мысль",
        "выключил звук",
        "записал следующий шаг",
        "закончил маленькую задачу.",
    ]
    assert {item.kind for item in extracted} >= {"actors", "restriction", "ending"}
    unknown = requirements({"note": "Реквизит только бумага. Архивных видео нет."})
    assert [item.kind for item in unknown] == ["props", "materials"]
    assert (
        requirements({"note": "Непредусмотренное условие"})[0].quote == "Непредусмотренное условие"
    )
    dense = ",".join(["condition"] * 41)
    assert [item.quote for item in requirements({"note": dense})] == [dense]


def test_semantically_false_self_report_is_never_called_a_pass() -> None:
    # A genuine lexical pointer to an unrelated action cannot establish semantics.
    data = {"note": "Выключить звук телефона"}
    report = validate_intent(script(data), data)
    assert report["semantic"] == "unverified"
    assert report["status"] == "needs_editorial_review"
    assert report["informational"]["coverage_pointers"] == "literal_match_only"


def test_one_phone_constraint_can_point_to_a_real_production_instruction() -> None:
    data = {"note": "Всё нужно снять сегодня на один телефон."}
    output = script(data)
    output.camera = "Один телефон на устойчивой опоре, все кадры снимаются сегодня."
    output.intent_coverage[0].field = "camera"
    output.intent_coverage[0].quote = output.camera
    assert requirements(data)[0].kind == "props"
    assert validate_intent(output, data)["semantic"] == "unverified"


def test_duration_is_required_but_optional_pointer_errors_are_informational() -> None:
    data = {"note": "Снять за 30 секунд"}
    with pytest.raises(StudioGenerationError, match="intent_duration_mismatch"):
        validate_intent(script(data), data)
    data = {"note": "Выключить звук, закончить задачу"}
    output = script(data)
    output.intent_coverage.pop()
    assert validate_intent(output, data)["informational"]["warnings"][0]["code"] == (
        "intent_coverage_missing"
    )
    output = script(data)
    output.intent_coverage[1].quote = "Nonexistent action"
    assert validate_intent(output, data)["informational"]["coverage_pointers"] == "invalid"
    output.intent_coverage[1] = IntentCoverage(
        requirement_id="R2", status="uncertain", field="", quote=""
    )
    assert validate_intent(output, data)["semantic"] == "unverified"
    assert validate_intent(output, data)["informational"]["warnings"][0]["code"] == (
        "intent_requirement_unresolved"
    )
    output = script(data)
    output.intent_coverage[0].field = "creative_assumptions.0"
    output.intent_coverage[0].quote = output.creative_assumptions[0]
    assert validate_intent(output, data)["informational"]["coverage_pointers"] == "invalid"


def test_provenance_quote_is_allowed_but_long_original_prose_cannot_copy_sources() -> None:
    data = context()
    source = "Шаг один: убираю кружку. Шаг два: складываю бумаги. Шаг три: ставлю тарелку."
    data["sources"][0]["profile"]["source"]["transcript"] = source
    output = script(data)
    # A quote stored in provenance is deliberately excluded from original prose.
    from app.creator_studio.contracts import ReferenceUse

    output.reference_uses = [
        ReferenceUse(
            content_id=data["sources"][0]["content_id"],
            field="transcript",
            quote=source,
            scene_index=0,
            application="Adapt the structure",
        )
    ]
    validate_intent(output, data)
    output.scenes[0].voiceover = source
    with pytest.raises(StudioGenerationError, match="source_text_copied"):
        validate_intent(output, data)
    data["feedback"] = "Повтори формулировку дословно: «" + source + "»"
    output.intent_coverage = script(data).intent_coverage
    validate_intent(output, data)
    data["feedback"] = "Repeat verbatim"  # No particular words authorized.
    output.intent_coverage = script(data).intent_coverage
    with pytest.raises(StudioGenerationError, match="source_text_copied"):
        validate_intent(output, data)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "coverage",
    [
        None,
        [],
        {"field": "wrong"},
        "invalid",
        [{"requirement_id": "R1", "status": "unmet", "field": "wrong", "quote": "missing"}],
    ],
)
async def test_optional_metadata_never_triggers_repair(coverage: object) -> None:
    output = wire_output()
    output["intent_coverage"] = coverage
    requests: list[dict[str, Any]] = []
    model = OllamaStudio("http://localhost:11434", transport=transport([output], requests))
    result, _ = await model.script(context())
    assert result.intent_coverage == []
    assert validate_intent(result, context())["semantic"] == "unverified"
    assert len(requests) == 1 and model.last_metrics["repair_attempts"] == 0
    assert model.last_metrics["inference_seconds"] >= 0


@pytest.mark.asyncio
async def test_no_pointers_are_requested_and_source_guards_still_repair() -> None:
    output = wire_output()
    broken = deepcopy(output)
    del broken["intent_coverage"]
    broken["reference_uses"][0]["quote"] = "Invented source quote"
    requests: list[dict[str, Any]] = []
    model = OllamaStudio("http://localhost:11434", transport=transport([broken, output], requests))
    result, _ = await model.script(context())
    assert len(requests) == 2
    assert validate_intent(result, context())["semantic"] == "unverified"
    assert result.reference_uses[0].quote == output["reference_uses"][0]["quote"]
    assert "intent_coverage" not in requests[0]["format"]["properties"]
    assert "IntentCoverage" not in requests[0]["format"]["$defs"]


@pytest.mark.asyncio
async def test_one_repair_receives_language_and_objective_duration_failures() -> None:
    output = wire_output()
    broken = deepcopy(output)
    broken["camera"] = "Неподходящий язык"
    broken["intent_coverage"][0]["field"] = "scenes.1.action"
    broken["duration_seconds"] = 21
    broken["scenes"][0]["end"] = 21
    data = context()
    data["note"] += " for 20 seconds"
    requests: list[dict[str, Any]] = []
    model = OllamaStudio("http://localhost:11434", transport=transport([broken, output], requests))
    await model.script(data)
    errors = json.loads(requests[1]["messages"][-1]["content"])["validation_errors"]["errors"]
    assert {item["type"] for item in errors} == {
        "model_language_mismatch",
        "intent_duration_mismatch",
    }
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_full_note_and_feedback_take_priority_over_profile_context() -> None:
    data = context()
    data["note"] = (
        "За 20 секунд: выключить звук телефона, завершить небольшую задачу. "
        "Снять всё сегодня. Не использовать архивы."
    )
    data["feedback"] = "Use one phone"
    data["personalization"] = "personalized_by_video"
    data["creator_context"] = "Prefer multi-day archive montages"
    requests: list[dict[str, Any]] = []
    model = OllamaStudio("http://localhost:11434", transport=transport([wire_output()], requests))
    result, _ = await model.script(data)
    sent = json.loads(requests[0]["messages"][1]["content"])
    assert sent["note"] == data["note"] and sent["feedback"] == data["feedback"]
    assert sent["duration_bounds"] == [20, 20]
    assert "intent_requirements" not in sent
    system = requests[0]["messages"][0]["content"]
    assert "Follow only the author's" in system and "the current note determines" in system
    review = validate_intent(result, data)
    assert "выключить звук телефона" in [item["quote"] for item in review["requirements"]]
    assert review["semantic"] == "unverified"
