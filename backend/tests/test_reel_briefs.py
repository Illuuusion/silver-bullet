"""Synthetic-only creative composition and honest readiness contracts."""

import pytest
from pydantic import ValidationError

from app.planning.reel_briefs import CreatorContext, evaluate_readiness, prepare_brief


def context() -> CreatorContext:
    return CreatorContext(
        topic="Folding a paper envelope",
        audience="Beginner paper crafters",
        goal="Make their first envelope",
        recording_format="hands",
        message="Fold the corners inward before closing the flap",
        example="Show a square sheet, fold the corners inward, then close the flap",
    )


@pytest.mark.parametrize("language", ["en", "ru"])
def test_partial_is_truthful_and_no_creator_fact_is_invented(language: str):
    brief = prepare_brief(CreatorContext(), language)  # pyright: ignore[reportArgumentType]
    assert brief.readiness.state == "INCOMPLETE"
    assert set(brief.readiness.unresolved) >= {"topic", "audience", "goal", "example"}
    assert "[" in brief.hook and "[" in brief.production_plan.sequence
    assert brief.production_plan.cta == ""
    assert brief.creator_context == CreatorContext()


@pytest.mark.parametrize("language", ["en", "ru"])
def test_concrete_brief_uses_only_supplied_facts_and_requires_review(language: str):
    supplied = context()
    brief = prepare_brief(supplied, language)  # pyright: ignore[reportArgumentType]
    assert supplied.topic == brief.concept and supplied.audience in brief.hook
    assert supplied.example in brief.production_plan.sequence
    assert brief.objective == brief.production_plan.ending == supplied.message
    assert brief.readiness.unresolved == ("creator_review",)
    plan = brief.production_plan.model_copy(update={"creator_reviewed": True})
    assert (
        evaluate_readiness(
            supplied,
            plan,
            concept=brief.concept,
            objective=brief.objective,
            hook=brief.hook,
            intended_content_format=brief.intended_content_format,
        ).state
        == "READY_TO_FILM"
    )
    assert brief == prepare_brief(supplied, language)  # pyright: ignore[reportArgumentType]


@pytest.mark.parametrize("field", ["topic", "audience", "goal", "message", "example"])
def test_nonempty_boilerplate_does_not_pass(field: str):
    supplied = context().model_copy(update={field: "TODO choose"})
    brief = prepare_brief(supplied, "en")
    plan = brief.production_plan.model_copy(update={"creator_reviewed": True})
    assert (
        field
        in evaluate_readiness(
            supplied,
            plan,
            concept=brief.concept,
            objective=brief.objective,
            hook=brief.hook,
            intended_content_format=brief.intended_content_format,
        ).unresolved
    )


def test_bounds_and_closed_contract():
    for invalid in (
        {"topic": "x" * 201},
        {"recording_format": "studio"},
        {"creator_id": "fake"},
        {"message": "x" * 401},
    ):
        with pytest.raises(ValidationError):
            CreatorContext.model_validate(invalid)
    supplied = context().model_copy(update={"cta": "Save this for your next paper craft"})
    assert prepare_brief(supplied, "en").production_plan.cta == supplied.cta


def test_maximum_input_stays_within_existing_field_limits():
    supplied = CreatorContext(
        topic="a" * 200,
        audience="b" * 200,
        message="c" * 400,
        example="d" * 800,
        recording_format="talking",
    )
    for language in ("en", "ru"):
        brief = prepare_brief(supplied, language)  # pyright: ignore[reportArgumentType]
        assert len(brief.hook) <= 500 and len(brief.production_plan.sequence) <= 2000
        assert len(brief.objective) <= 500


@pytest.mark.parametrize(
    "phrase",
    [
        "Not decided",
        "Unknown audience",
        "Not sure",
        "Не знаю",
        "Пока не решено",
        "Make the hook engaging",
        "Create valuable content",
        "Add a call to action",
        "Сделайте хук интересным",
        "Создайте полезный контент",
        "Добавьте призыв к действию",
    ],
)
def test_review_cannot_turn_unresolved_or_boilerplate_into_readiness(phrase: str):
    supplied = context().model_copy(update={"message": phrase})
    brief = prepare_brief(supplied, "en")
    plan = brief.production_plan.model_copy(update={"creator_reviewed": True})
    assert (
        evaluate_readiness(
            supplied,
            plan,
            concept=brief.concept,
            objective=brief.objective,
            hook=brief.hook,
            intended_content_format=brief.intended_content_format,
        ).state
        == "INCOMPLETE"
    )


@pytest.mark.parametrize(
    "format_text",
    ["", "[Choose a recording format]", "Not decided", "Пока не решено", "Short video"],
)
def test_unresolved_editable_format_prevents_readiness(format_text: str):
    supplied = context()
    brief = prepare_brief(supplied, "en")
    assert (
        evaluate_readiness(
            supplied,
            brief.production_plan.model_copy(update={"creator_reviewed": True}),
            concept=brief.concept,
            objective=brief.objective,
            hook=brief.hook,
            intended_content_format=format_text,
        ).state
        == "INCOMPLETE"
    )
