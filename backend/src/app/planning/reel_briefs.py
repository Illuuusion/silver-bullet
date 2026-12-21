"""Bounded, deterministic creative assistance. Creator statements are not evidence."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ReelReference(BaseModel):
    """Draft-specific creator attribution, never a publication or semantic annotation."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["creator_reel_reference"] = "creator_reel_reference"
    content_item_id: UUID
    reference_identity: str = Field(pattern="^[0-9a-f]{64}$")
    published_at: datetime
    topic: str = Field(default="", max_length=200)
    topic_confirmed: bool = False

    @model_validator(mode="after")
    def confirmed_topic_required(self) -> "ReelReference":
        if self.topic_confirmed and not self.topic:
            raise ValueError("A confirmed subject must be supplied by the creator")
        return self


class ReelReferenceCandidate(BaseModel):
    caption: str | None = None
    content_item_id: UUID
    reference_identity: str
    published_at: datetime
    permalink: str | None


class CreatorContext(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    topic: str = Field(default="", max_length=200)
    audience: str = Field(default="", max_length=200)
    goal: str = Field(default="", max_length=300)
    recording_format: Literal["", "talking", "hands", "screen"] = ""
    message: str = Field(default="", max_length=400)
    example: str = Field(default="", max_length=800)
    cta: str = Field(default="", max_length=400)
    reel_reference: ReelReference | None = None

    def effective_topic(self) -> str:
        if self.reel_reference is not None:
            return self.reel_reference.topic if self.reel_reference.topic_confirmed else ""
        return self.topic


class ProductionPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    sequence: str = Field(default="", max_length=2000)
    visual_plan: str = Field(default="", max_length=1000)
    filming_instructions: str = Field(default="", max_length=1000)
    ending: str = Field(default="", max_length=500)
    cta: str = Field(default="", max_length=500)
    creator_reviewed: bool = False


class Readiness(BaseModel):
    state: Literal["INCOMPLETE", "READY_TO_FILM"] = "INCOMPLETE"
    unresolved: tuple[str, ...] = ()


class PreparedBrief(BaseModel):
    concept: str
    objective: str
    hook: str
    intended_content_format: str
    creator_context: CreatorContext
    production_plan: ProductionPlan
    readiness: Readiness


class PrepareBrief(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=1)
    language: Literal["ru", "en"]
    creator_context: CreatorContext


def specific(value: str) -> bool:
    """Conservative lexical guard, complemented by explicit human review, not NLP certainty."""
    normalized = value.strip().casefold()
    return (
        len(normalized) >= 8
        and len(set(normalized.split())) >= 2
        and not any(
            marker in normalized
            for marker in (
                "[",
                "]",
                "tbd",
                "todo",
                "уточнить",
                "not decided",
                "unknown",
                "not sure",
                "undecided",
                "to be decided",
                "не знаю",
                "пока не",
                "не решено",
                "не определен",
                "не определён",
                "make the hook engaging",
                "create valuable content",
                "add a call to action",
                "explain a common process",
                "объясните привычный процесс",
                "сделайте хук интересным",
                "создайте полезный контент",
                "добавьте призыв к действию",
            )
        )
        and normalized
        not in {"explain a common process", "объясните привычный процесс", "short video"}
    )


def evaluate_readiness(
    context: CreatorContext,
    plan: ProductionPlan | None,
    *,
    concept: str,
    objective: str,
    hook: str,
    intended_content_format: str,
) -> Readiness:
    unresolved = [
        field
        for field in ("topic", "audience", "goal", "message", "example")
        if not specific(context.effective_topic() if field == "topic" else getattr(context, field))
    ]
    if not context.recording_format:
        unresolved.append("recording_format")
    for key, value in (
        ("concept", concept),
        ("objective", objective),
        ("hook", hook),
        ("intended_content_format", intended_content_format),
    ):
        if not specific(value):
            unresolved.append(key)
    if plan is None:
        unresolved.append("production_plan")
    else:
        for field in ("sequence", "visual_plan", "filming_instructions", "ending"):
            if not specific(getattr(plan, field)):
                unresolved.append(field)
        if (
            len([line for line in plan.sequence.splitlines() if specific(line)]) < 3
            and "sequence" not in unresolved
        ):
            unresolved.append("sequence")
        if not plan.creator_reviewed:
            unresolved.append("creator_review")
    return Readiness(
        state="INCOMPLETE" if unresolved else "READY_TO_FILM", unresolved=tuple(unresolved)
    )


def prepare_brief(context: CreatorContext, language: Literal["ru", "en"]) -> PreparedBrief:
    """No invented explanation, benefit, facts, resource or CTA. No gateway/provider calls."""
    ru = language == "ru"
    topic = context.effective_topic() or (
        "[Укажите конкретную тему]" if ru else "[Choose a specific topic]"
    )
    audience = context.audience or ("[Укажите аудиторию]" if ru else "[Choose an audience]")
    message = context.message or (
        "[Запишите основную мысль своими словами]" if ru else "[Write your own core message]"
    )
    example = context.example or (
        "[Опишите реальный пример или шаги, которые покажете]"
        if ru
        else "[Describe an actual example or steps you can show]"
    )
    formats = {
        "talking": ("В кадре: вы рассказываете", "Talking to camera"),
        "hands": ("Демонстрация руками", "Hands-only demonstration"),
        "screen": ("Запись экрана", "Screen recording"),
        "": ("[Выберите способ съёмки]", "[Choose a recording format]"),
    }
    visuals = {
        "talking": (
            (
                "Один неподвижный кадр. Произнесите хук, затем объясните свой пример "
                "и завершите основной мыслью. Между тремя частями можно сделать "
                "склейки."
            ),
            (
                "Use one fixed shot. Say the hook, explain your example, then close "
                "with your core message. Cut between these three takes if needed."
            ),
        ),
        "hands": (
            (
                "Снимите руки крупным планом: исходное состояние, ваши действия, "
                "итог. Добавьте хук и основную мысль текстом на экране."
            ),
            (
                "Frame your hands closely: the starting state, your actions, then "
                "the result. Put the hook and core message on screen as text."
            ),
        ),
        "screen": (
            (
                "Запишите экран: исходное состояние, действия из вашего примера, "
                "итог. Скрывайте личные данные. Добавьте хук и основную мысль "
                "текстом."
            ),
            (
                "Record the screen: the starting state, the actions in your example, "
                "then the result. Hide private information. Add the hook and core "
                "message as text."
            ),
        ),
        "": (
            "[Выберите способ съёмки, чтобы составить план кадров]",
            "[Choose a recording format to plan the shots]",
        ),
    }
    hook = (
        f"{audience}: {topic} — вот мой пример."
        if ru
        else f"{audience}: {topic} — here is my example."
    )
    plan = ProductionPlan(
        sequence=(
            (
                f"1. Начало: {hook}\n2. Середина — покажите или расскажите: "
                f"{example}\n3. Финал — произнесите или покажите: {message}"
            )
            if ru
            else (
                f"1. Opening: {hook}\n2. Middle — show or explain: {example}\n3. "
                f"Ending — say or display: {message}"
            )
        ),
        visual_plan=visuals[context.recording_format][0 if ru else 1],
        filming_instructions=(
            (
                "Запишите три коротких фрагмента по порядку выше. Сначала проверьте, "
                "что выбранный пример можно показать этим способом; подготовьте "
                "только то, что он требует. Просмотрите запись: текст должен "
                "читаться, речь — быть слышна. Уберите паузы между частями."
            )
            if ru
            else (
                "Record three short takes in the order above. First check that your "
                "example can be shown in this format; prepare only what it requires. "
                "Replay the recording to check readable text and audible speech. "
                "Trim pauses between sections."
            )
        ),
        ending=message,
        # A free-form goal does not authorize inventing a product, promise or requested action.
        cta=context.cta,
    )
    if context.goal:
        plan.filming_instructions += (
            (
                " Проверьте, что ваш пример помогает зрителю достичь указанной вами цели: "
                f"{context.goal}."
            )
            if ru
            else f" Check that your example serves the viewer goal you supplied: {context.goal}."
        )
    return PreparedBrief(
        concept=topic,
        objective=message,
        hook=hook,
        intended_content_format=formats[context.recording_format][0 if ru else 1],
        creator_context=context,
        production_plan=plan,
        readiness=evaluate_readiness(
            context,
            plan,
            concept=topic,
            objective=message,
            hook=hook,
            intended_content_format=formats[context.recording_format][0 if ru else 1],
        ),
    )
