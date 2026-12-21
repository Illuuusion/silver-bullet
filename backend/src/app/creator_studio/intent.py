"""Conservative intent checks. Literal pointers are NOT semantic proof."""

import re
from dataclasses import asdict, dataclass
from typing import Any

from app.creator_studio.contracts import Script, StudioGenerationError
from app.creator_studio.evidence import evidence_projection

INTENT_POLICY = "note-intent-v2-informational"
COPY_WINDOW = 8


@dataclass(frozen=True)
class Requirement:
    id: str
    source: str
    quote: str
    # Classification is a navigation aid, not an understanding of arbitrary prose.
    kind: str


def requirements(context: dict[str, Any]) -> list[Requirement]:
    """Keep EVERY clause, including unknown wording. Never silently drop a condition."""
    result: list[Requirement] = []
    for source in ("note", "feedback"):
        text = str(context.get(source) or "")
        for part in re.split(r"[,;:\n]|(?<=[.!?])\s+", text):
            quote = part.strip()
            if not quote:
                continue
            kind = "action_or_topic"
            for category, pattern in (
                ("restriction", r"\b(без|не|нельзя|no|without|never|do not)\b"),
                ("materials", r"архив|материал|старых|archive|footage|old video"),
                (
                    "props",
                    r"реквизит|есть только|имеется|на один телефон|only have|available|props"
                    r"|one phone|single phone",
                ),
                ("actors", r"акт[её]р|actor|performer"),
                ("ending", r"финал|закончил|заверш|результат|завтрак|end|finish|result"),
            ):
                if re.search(pattern, quote, re.I):
                    kind = category
            if re.fullmatch(
                r"(?:секунд\w*\s+(?:на\s+)?\d+|(?:примерно\s+|около\s+|about\s+)?"
                r"\d+\s*(?:секунд\w*|seconds?))[.!?]?",
                quote,
                re.I,
            ):
                kind = "duration"
            result.append(Requirement(f"R{len(result) + 1}", source, quote, kind))
    if len(result) > 40 or any(len(item.quote) > 6000 for item in result):
        # Dense valid notes must not acquire a new generation gate. Keep the
        # original text intact when clause-level navigation exceeds its budget.
        return [
            Requirement(f"R{index + 1}", source, str(context[source]).strip(), "action_or_topic")
            for index, source in enumerate(("note", "feedback"))
            if str(context.get(source) or "").strip()
        ]
    return result


def duration_bounds(context: dict[str, Any]) -> tuple[int, int] | None:
    """Only supported explicit numeric seconds. Other wording remains semantic review."""
    bounds: tuple[int, int] | None = None
    for source in ("note", "feedback"):
        text = str(context.get(source) or "")
        found: list[tuple[int, int]] = []
        pattern = (
            r"(?P<prefix>(?:примерно|около|about|around|approximately|roughly)\s+"
            r"(?:на\s+)?|~\s*)?"
            r"(?P<n>\d{1,4})\s*(?:-\s*)?(?:секунд\w*|сек\.?|seconds?|secs?|с\b|s\b)"
            r"|секунд\w*\s+(?:на\s+)?(?P<post>\d{1,4})"
        )
        for match in re.finditer(pattern, text, re.I):
            number = int(match.group("n") or match.group("post"))
            approximate = bool(match.group("prefix") or match.group("post"))
            tolerance = max(1, round(number * 0.1)) if approximate else 0
            found.append((number - tolerance, number + tolerance))
        if len(set(found)) > 1:
            # Ranges/multiple time instructions need interpretation, never pick one silently.
            raise StudioGenerationError("intent_duration_ambiguous", fields=[source])
        if found:
            bounds = found[0]  # Explicit edit duration replaces the original duration only.
    return bounds


def script_fields(script: Script) -> dict[str, str]:
    fields = {
        name: getattr(script, name)
        for name in ("title", "concept", "hook", "camera", "lighting", "sound", "editing", "cta")
    }
    fields["duration_seconds"] = str(script.duration_seconds)
    for index, scene in enumerate(script.scenes):
        for name in ("action", "shot", "voiceover", "on_screen_text"):
            fields[f"scenes.{index}.{name}"] = getattr(scene, name)
    for name in ("checklist", "creative_assumptions"):
        for index, value in enumerate(getattr(script, name)):
            fields[f"{name}.{index}"] = value
    return fields


def words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


def validate_originality(script: Script, context: dict[str, Any]) -> None:
    """Reject long literal reuse; exact provenance excerpts remain untouched."""
    source_windows: set[tuple[str, ...]] = set()
    for source in evidence_projection(context):
        for field in ("caption", "transcript", "ocr"):
            tokens = words(source[field])
            source_windows.update(
                tuple(tokens[i : i + COPY_WINDOW]) for i in range(len(tokens) - COPY_WINDOW + 1)
            )
    directions = " ".join(str(context.get(key) or "") for key in ("note", "feedback"))
    may_quote = bool(
        re.search(
            r"дословно|точную цитату|повтори формулировку|verbatim|exact wording", directions, re.I
        )
    )
    direction_words = " ".join(words(directions))
    # Join adjacent speech across scene boundaries so cuts cannot hide copied paragraphs.
    fields = script_fields(script)
    fields["voiceover"] = " ".join(scene.voiceover for scene in script.scenes)
    for field, text in fields.items():
        tokens = words(text)
        for i in range(len(tokens) - COPY_WINDOW + 1):
            window = tuple(tokens[i : i + COPY_WINDOW])
            if window in source_windows and not (may_quote and " ".join(window) in direction_words):
                raise StudioGenerationError("source_text_copied", fields=[field])


def validate_intent(script: Script, context: dict[str, Any]) -> dict[str, Any]:
    required = requirements(context)
    bounds = duration_bounds(context)
    failures: list[tuple[str, list[str]]] = []
    if bounds and not bounds[0] <= script.duration_seconds <= bounds[1]:
        failures.append(("intent_duration_mismatch", ["duration_seconds"]))
    expected = {item.id: item for item in required}
    coverage = script.intent_coverage
    warnings: list[tuple[str, list[str]]] = []
    if {item.requirement_id for item in coverage} != set(expected) or len(coverage) != len(
        expected
    ):
        warnings.append(("intent_coverage_missing", ["intent_coverage"]))
    fields = script_fields(script)
    for item in coverage:
        if item.status != "addressed":
            warnings.append(("intent_requirement_unresolved", [item.requirement_id]))
            continue
        if not item.quote or item.quote not in fields.get(item.field, ""):
            warnings.append(("intent_evidence_invalid", [item.requirement_id]))
        # Actions/results must point to delivered scenes, never an assumption or summary.
        requirement = expected.get(item.requirement_id)
        if (
            requirement
            and requirement.kind in {"action_or_topic", "ending"}
            and not item.field.startswith("scenes.")
        ):
            warnings.append(("intent_evidence_invalid", [item.requirement_id]))
    try:
        validate_originality(script, context)
    except StudioGenerationError as error:
        failures.extend(error.checks)
    if failures:
        raise StudioGenerationError(failures[0][0], fields=failures[0][1], checks=failures)
    return {
        "policy": INTENT_POLICY,
        "status": "needs_editorial_review",
        "deterministic": {
            "duration": "passed" if bounds else "not_extracted",
            "duration_bounds": list(bounds) if bounds else None,
            "literal_copy_guard": "passed",
        },
        "informational": {
            "coverage_pointers": "not_provided"
            if not coverage
            else ("invalid" if warnings else "literal_match_only"),
            "warnings": [{"code": code, "fields": fields} for code, fields in warnings],
        },
        "semantic": "unverified",  # Never turn model self-report into a passed check.
        "requirements": [asdict(item) for item in required],
    }
