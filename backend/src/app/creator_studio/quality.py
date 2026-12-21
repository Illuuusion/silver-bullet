"""Objective delivery checks; these do not replace editorial evaluation."""

import json
import re

from app.creator_studio.contracts import Script, StudioGenerationError

OPENING_POLICY = "opening-metadata-v1"


def align_opening_hook(script: Script) -> Script:
    """Use delivered words for hook metadata, without rewriting speech or actions."""
    try:
        validate_opening_hook(script)
        return script
    except StudioGenerationError:
        pass
    opening = script.scenes[0]
    sentence = re.split(r"(?<=[.!?…])\s+", opening.voiceover.strip(), maxsplit=1)[0]
    data = script.model_dump(mode="json")
    if sentence and len(sentence) <= 500:
        data["hook"] = sentence
    elif opening.on_screen_text:
        data["hook"] = opening.on_screen_text
    else:
        # A silent opening with no title has room for the model's own hook.
        data["scenes"][0]["on_screen_text"] = script.hook
    # Normalization must still satisfy the entire bounded script contract.
    result = Script.model_validate_json(json.dumps(data), strict=True)
    validate_opening_hook(result)
    return result


def validate_opening_hook(script: Script) -> None:
    """Check delivery, not subjective hook strength; punctuation/case may differ."""

    def words(value: str) -> str:
        return " ".join(re.findall(r"[^\W_]+", value.casefold()))

    opening = script.scenes[0]
    hook = words(script.hook)
    if not hook or not any(
        hook in words(text)
        for text in (
            opening.voiceover,
            opening.on_screen_text,
        )
    ):
        raise StudioGenerationError("hook_missing_from_opening", fields=["hook", "scenes.0"])


def validate_delivery(script: Script, language: object) -> None:
    texts: dict[str, str] = {
        name: getattr(script, name)
        for name in (
            "title",
            "concept",
            "hook",
            "camera",
            "lighting",
            "sound",
            "editing",
            "cta",
            "reference_change_reason",
        )
    }
    for name in ("checklist", "creative_assumptions"):
        for index, value in enumerate(getattr(script, name)):
            texts[f"{name}.{index}"] = value
    for index, use in enumerate(script.reference_uses):
        texts[f"reference_uses.{index}.application"] = use.application
    failures: list[tuple[str, list[str]]] = []
    for index, scene in enumerate(script.scenes):
        for name in ("action", "shot", "voiceover", "on_screen_text"):
            texts[f"scenes.{index}.{name}"] = getattr(scene, name)
        words = re.findall(r"[^\W\d_]+", scene.voiceover)
        if len(words) > 3 * (scene.end - scene.start):
            failures.append(("voiceover_too_fast", [f"scenes.{index}.voiceover"]))
    invalid: list[str] = []
    for field, text in texts.items():
        cyrillic = len(re.findall(r"[а-яёА-ЯЁ]", text))
        latin = len(re.findall(r"[a-zA-Z]", text))
        if (language == "ru" and latin > 15 and latin > cyrillic) or (
            language == "en" and cyrillic > 5
        ):
            invalid.append(field)
    if invalid:
        failures.append(("model_language_mismatch", invalid[:12]))
    if failures:
        raise StudioGenerationError(failures[0][0], fields=failures[0][1], checks=failures)
