"""Strict parsing, bounded repair and exact model-visible source provenance."""

import json
from typing import Any
from uuid import UUID

import httpx
import pytest

from app.creator_studio.contracts import StudioGenerationError, validate_references
from app.creator_studio.evidence import evidence_projection, validate_source_support
from app.creator_studio.quality import validate_delivery
from app.infrastructure.ollama_studio import MODEL, OllamaStudio
from test_creator_studio import script

CONTENT = "10000000-0000-4000-8000-000000000001"
PROFILE = "20000000-0000-4000-8000-000000000001"


def context() -> dict[str, Any]:
    return {
        "note": "Show watering a plant with a fixed camera",
        "language": "en",
        "sources": [
            {
                "id": PROFILE,
                "content_id": CONTENT,
                "profile": {
                    "source": {"caption": "A fixed camera beside the window", "transcript": None},
                    "observations": {"frames": [{"ocr_text": "Water the plant"}]},
                    "readiness": "partial",
                    "ai_hypotheses": {},
                    "statistical_facts": [],
                    "missing": ["transcript"],
                },
            }
        ],
    }


def wire_output() -> dict[str, Any]:
    return {
        **script().model_dump(mode="json"),
        "hook": "Oops!",
        "request_status": "ready",
        "reference_ids": ["E1"],
        "reference_uses": [
            {
                "content_id": "E1",
                "field": "caption",
                "quote": "fixed camera beside the window",
                "scene_index": 0,
                "application": "Use a fixed camera to show the watering in one shot",
            }
        ],
    }


def transport(outputs: list[object], requests: list[dict[str, Any]]) -> httpx.MockTransport:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": MODEL, "digest": "a" * 64}]})
        requests.append(json.loads(request.content))
        output = outputs[min(len(requests) - 1, len(outputs) - 1)]
        return httpx.Response(
            200,
            json={
                "done": True,
                "done_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": output if isinstance(output, str) else json.dumps(output),
                },
            },
        )

    return httpx.MockTransport(respond)


@pytest.mark.asyncio
async def test_short_labels_map_to_owned_ids_and_exact_projected_quotes() -> None:
    requests: list[dict[str, Any]] = []
    model = OllamaStudio("http://localhost:11434", transport=transport([wire_output()], requests))
    result, _ = await model.script(context())
    assert result.reference_ids == [UUID(CONTENT)]
    assert result.reference_uses[0].content_id == UUID(CONTENT)
    validate_source_support(result, context())
    sent = json.dumps(requests)
    assert CONTENT not in sent and PROFILE not in sent
    assert requests[0]["format"]["properties"]["reference_ids"]["items"]["enum"] == ["E1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [PROFILE, CONTENT, "E2", "a fabricated UUID"])
async def test_one_repair_for_fabricated_or_wrong_identity_namespace(bad: str) -> None:
    requests: list[dict[str, Any]] = []
    invalid = {**wire_output(), "reference_ids": [bad]}
    model = OllamaStudio(
        "http://localhost:11434", transport=transport([invalid, wire_output()], requests)
    )
    result, _ = await model.script(context())
    assert result.reference_ids == [UUID(CONTENT)] and len(requests) == 2
    assert "invalid_source_reference" in requests[1]["messages"][-1]["content"]
    assert model.last_metrics["repair_attempts"] == 1


@pytest.mark.asyncio
async def test_reference_list_mismatch_has_actionable_bounded_repair_fields() -> None:
    requests: list[dict[str, Any]] = []
    invalid: dict[str, Any] = {**wire_output(), "reference_ids": []}
    model = OllamaStudio(
        "http://localhost:11434", transport=transport([invalid, wire_output()], requests)
    )
    await model.script(context())
    diagnostics = json.loads(requests[1]["messages"][-1]["content"])["validation_errors"]
    assert diagnostics["errors"] == [
        {"field": "reference_ids", "type": "insufficient_evidence"},
        {"field": "reference_uses", "type": "insufficient_evidence"},
    ]


@pytest.mark.asyncio
async def test_merely_listed_source_is_omitted_without_inventing_its_application() -> None:
    data = context()
    second = {**data["sources"][0], "content_id": "10000000-0000-4000-8000-000000000002"}
    data["sources"].append(second)
    output = {**wire_output(), "reference_ids": ["E1", "E2"]}
    requests: list[dict[str, Any]] = []
    model = OllamaStudio("http://localhost:11434", transport=transport([output], requests))
    result, _ = await model.script(data)
    assert result.reference_ids == [UUID(CONTENT)]
    assert len(result.reference_uses) == 1
    assert len(requests) == 1
    assert model.last_metrics["reference_list_normalized"] == 1


@pytest.mark.asyncio
async def test_unused_previous_source_still_requires_removal_reason() -> None:
    data = context()
    other = "10000000-0000-4000-8000-000000000002"
    data["sources"].append({**data["sources"][0], "content_id": other})
    data["previous"] = {"reference_ids": [other]}
    output = {**wire_output(), "reference_ids": ["E1", "E2"], "reference_change_reason": ""}
    requests: list[dict[str, Any]] = []
    model = OllamaStudio("http://localhost:11434", transport=transport([output], requests))
    with pytest.raises(StudioGenerationError, match="reference_change_reason_required"):
        await model.script(data)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"duration_seconds": "20"}, "model_schema_invalid"),
        ({"duration_seconds": True}, "model_schema_invalid"),
        ({"duration_seconds": 21}, "model_schema_invalid"),
        ({"views": 123}, "model_schema_invalid"),
        ({"reference_ids": ["E2"]}, "invalid_source_reference"),
        ({"reference_uses": []}, "insufficient_evidence"),
    ],
)
async def test_second_invalid_result_is_typed_and_not_success(
    change: dict[str, Any], code: str
) -> None:
    requests: list[dict[str, Any]] = []
    model = OllamaStudio(
        "http://localhost:11434", transport=transport([{**wire_output(), **change}], requests)
    )
    with pytest.raises(StudioGenerationError, match=code):
        await model.script(context())
    assert len(requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output", ["PRIVATE not json", '{"title":"PRIVATE","title":"duplicate"}', '{"title":NaN}']
)
async def test_closed_json_and_repair_do_not_expose_output(output: str) -> None:
    requests: list[dict[str, Any]] = []
    model = OllamaStudio("http://localhost:11434", transport=transport([output], requests))
    with pytest.raises(StudioGenerationError, match="model_json_invalid") as failure:
        await model.script({})
    assert "PRIVATE" not in str(failure.value)
    assert "PRIVATE" not in requests[1]["messages"][-1]["content"]
    assert len(requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["caption", "transcript", "ocr"])
async def test_quotes_must_exist_in_exact_field_actually_sent(field: str) -> None:
    data = context()
    data["sources"][0]["profile"]["source"]["caption"] = (
        "x" * 400 + "PRIVATE text beyond projection"
    )
    invalid = wire_output()
    invalid["reference_uses"][0].update(field=field, quote="PRIVATE text beyond projection")
    requests: list[dict[str, Any]] = []
    model = OllamaStudio("http://localhost:11434", transport=transport([invalid], requests))
    with pytest.raises(StudioGenerationError, match="invalid_source_reference"):
        await model.script(data)
    assert "PRIVATE" not in json.dumps(evidence_projection(data))


@pytest.mark.asyncio
async def test_previous_revision_has_no_uuid_on_model_wire() -> None:
    requests: list[dict[str, Any]] = []
    edit_output = wire_output()
    edit_output["intent_coverage"] = script(
        {"note": context()["note"], "feedback": "Shorten"}
    ).model_dump(mode="json")["intent_coverage"]
    model = OllamaStudio(
        "http://localhost:11434", transport=transport([wire_output(), edit_output], requests)
    )
    previous, _ = await model.script(context())
    data: dict[str, Any] = {
        **context(),
        "previous": previous.model_dump(mode="json"),
        "feedback": "Shorten",
    }
    await model.script(data)
    assert CONTENT not in json.dumps(requests[1]) and PROFILE not in json.dumps(requests[1])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "code"),
    [(httpx.ReadTimeout, "model_timeout"), (httpx.ConnectError, "ollama_unavailable")],
)
async def test_transport_errors_are_distinct_and_sanitized(
    failure: type[httpx.RequestError], code: str
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise failure("private transport details", request=request)

    model = OllamaStudio("http://localhost:11434", transport=httpx.MockTransport(respond))
    with pytest.raises(StudioGenerationError, match=code):
        await model.script({})


def test_delivery_validation_checks_language_and_spoken_budget() -> None:
    validate_delivery(script(), "en")
    with pytest.raises(StudioGenerationError, match="model_language_mismatch") as failure:
        validate_delivery(
            script().model_copy(
                update={
                    "concept": "A detailed fictional scene about watering a plant",
                }
            ),
            "ru",
        )
    assert "concept" in failure.value.fields
    output = script()
    output.scenes[0].voiceover = "word " * 61
    with pytest.raises(StudioGenerationError, match="voiceover_too_fast"):
        validate_delivery(output, "en")


@pytest.mark.asyncio
async def test_quality_repair_identifies_fields_without_private_text() -> None:
    output = wire_output()
    output["camera"] = "Частная синтетическая инструкция"
    requests: list[dict[str, Any]] = []
    model = OllamaStudio(
        "http://localhost:11434", transport=transport([output, wire_output()], requests)
    )
    await model.script(context())
    repair = requests[1]["messages"][-1]["content"]
    assert "camera" in repair and "model_language_mismatch" in repair
    assert "Частная" not in repair


@pytest.mark.asyncio
async def test_gibberish_clarification_is_not_a_script_and_is_not_repaired() -> None:
    requests: list[dict[str, Any]] = []
    model = OllamaStudio(
        "http://localhost:11434",
        transport=transport([{"request_status": "needs_clarification"}], requests),
    )
    with pytest.raises(StudioGenerationError, match="note_needs_clarification"):
        await model.script({"note": "ываыва 123 ???", "language": "ru"})
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_unavailable_fields_allow_honest_unpersonalized_script() -> None:
    data = context()
    data["sources"][0]["profile"]["source"] = {"caption": None, "transcript": None}
    data["sources"][0]["profile"]["observations"] = {}
    output = {**script().model_dump(mode="json"), "hook": "Oops!", "request_status": "ready"}
    requests: list[dict[str, Any]] = []
    model = OllamaStudio("http://localhost:11434", transport=transport([output], requests))
    result, _ = await model.script(data)
    assert not result.reference_ids


@pytest.mark.parametrize("reason", ["None", "null", "n/a", "нет"])
def test_placeholder_is_not_a_reason_for_removing_sources(reason: str) -> None:
    with pytest.raises(StudioGenerationError, match="reference_change_reason_required"):
        validate_references(
            script().model_copy(update={"reference_change_reason": reason}),
            {UUID(CONTENT)},
            {UUID(CONTENT)},
        )


@pytest.mark.asyncio
async def test_repair_reports_all_delivery_failures_and_numeric_budgets(caplog: Any) -> None:
    output = wire_output()
    output["scenes"][0]["voiceover"] = "PRIVATE_SYNTHETIC " * 61
    output["reference_change_reason"] = "No previous references provided."
    requests: list[dict[str, Any]] = []
    model = OllamaStudio("http://localhost:11434", transport=transport([output], requests))
    with pytest.raises(StudioGenerationError, match="voiceover_too_fast"):
        await model.script({**context(), "language": "ru"})
    diagnostic = json.loads(requests[1]["messages"][-1]["content"])["validation_errors"]
    assert {entry["type"] for entry in diagnostic["errors"]} == {
        "voiceover_too_fast",
        "model_language_mismatch",
    }
    assert {"field": "reference_change_reason", "type": "model_language_mismatch"} in diagnostic[
        "errors"
    ]
    assert diagnostic["speech_budgets"] == [
        {"field": "scenes.0.voiceover", "seconds": 20, "max_words": 60, "actual_words": 122}
    ]
    assert "PRIVATE_SYNTHETIC" not in json.dumps(diagnostic) + caplog.text
    assert "No previous references" not in json.dumps(diagnostic) + caplog.text
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_language_only_repair_also_receives_speech_limits() -> None:
    output = wire_output()
    output["camera"] = "Частная синтетическая инструкция"
    requests: list[dict[str, Any]] = []
    model = OllamaStudio(
        "http://localhost:11434", transport=transport([output, wire_output()], requests)
    )
    result, _ = await model.script(context())
    diagnostic = json.loads(requests[1]["messages"][-1]["content"])["validation_errors"]
    assert diagnostic["speech_budgets"][0]["max_words"] == 60
    assert result.duration_seconds == 20
    assert "reference_change_reason_instruction" in json.loads(
        requests[0]["messages"][1]["content"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("scenes", [None, {}, "PRIVATE", [None]])
async def test_malformed_scene_diagnostics_still_use_single_repair(scenes: Any) -> None:
    requests: list[dict[str, Any]] = []
    model = OllamaStudio(
        "http://localhost:11434",
        transport=transport([{**wire_output(), "scenes": scenes}, wire_output()], requests),
    )
    await model.script(context())
    diagnostic = json.loads(requests[1]["messages"][-1]["content"])["validation_errors"]
    assert diagnostic["speech_budgets"] == []
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_interpretation_repair_does_not_receive_script_specific_diagnostics() -> None:
    requests: list[dict[str, Any]] = []
    output = {
        field: None
        for field in (
            "visual_description",
            "theme",
            "hook",
            "story_structure",
            "filming_style",
            "editing_characteristics",
            "cta",
        )
    }
    model = OllamaStudio(
        "http://localhost:11434",
        transport=transport(["invalid", {**output, "unknown_fields": []}], requests),
    )
    await model.interpret({"language": "ru"}, [])
    assert len(requests) == 2
    assert "Сокращай" not in requests[1]["messages"][-2]["content"]
    assert "reference_change_reason" not in requests[1]["messages"][-2]["content"]
    assert "speech_budgets" not in requests[1]["messages"][-1]["content"]
