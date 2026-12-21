"""Ollama adapter; HTTP and response parsing stop at this boundary."""

import json

import httpx
from pydantic import ValidationError

from app.config import Settings
from app.planning.strategy_drafts import (
    STRATEGY_DRAFT_PROMPT_VERSION,
    StrategyDraftGenerationRequest,
    StrategyDraftGenerationResult,
    StrategyDraftOutputV2,
    StrategyDraftProviderError,
)

SYSTEM_PROMPT = f"""{STRATEGY_DRAFT_PROMPT_VERSION}
Use only supplied evidence. Return observation, cautious hypothesis, bounded experiment,
and success metrics. Keep the summary and every prose field concise, complete sentences;
finish each field rather than trailing off. Observations state only direct evidence.
Hypotheses never establish
causality and experiments change few variables. Without an explicit deterministic benchmark,
never label transcript or visual metrics low, high, limited, excessive, weak, strong,
insufficient, complex, simple, good, or bad. Never direct the creator to increase, decrease,
add, or simplify transcript or visual structure without such evidence. State unbenchmarked
structural values factually only. Use direction-neutral comparisons such as shorter versus
longer transcript structures or fewer versus more visual transitions; do not assume a winner.
Titles must name the subject being tested, never generic labels such as Observation,
Recommendation, or Improvement. Coverage ratios are evidence availability, not quality.
Treat absent evidence only as a limitation, never a creator action. Never give generic advice
unless framed as a specific comparative experiment, fabricate benchmarks, cite industry norms,
or guarantee performance. Every evidence reference and success metric must be supplied.
Use high uncertainty for incomplete evidence or alternatives.
success_metrics MUST contain only identifiers from ALLOWED_SUCCESS_METRICS. Copy identifiers
exactly. Do not invent aliases or human-readable variants.
evidence_refs MUST contain only identifiers from ALLOWED_EVIDENCE_REFS. Copy identifiers
exactly. Do not invent aliases, nested-field references, human-readable variants, or new
identifiers.
Evidence roles: PERFORMANCE_OUTCOME items describe outcomes and may be success metrics.
CONTENT_STRUCTURE items may be varied only with neutral comparisons. EVIDENCE_COVERAGE and
LEARNING_AVAILABILITY items are confidence/limitation context only and MUST NOT become
experiment variables. OUTCOME_LEARNING items are creator-specific historical evidence that may
inform hypotheses and bounded experiments, but never establish guaranteed causal rules.
CONTENT_PERFORMANCE_RELATIONSHIP items are observed creator-specific associations between a
content feature and performance, not causal rules. Use them only for neutral comparisons between
feature variants; never turn an observed association into a one-way prescription.
EVIDENCE_COVERAGE is never an experiment variable. Aggregate statistics describe history;
experiments manipulate the supplied experiment_dimension, never a median statistic itself.
Return only schema-conforming JSON; do not include reasoning."""


class OllamaStrategyDraftProvider:
    def __init__(
        self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._url = f"{settings.ollama_base_url.rstrip('/')}/api/chat"
        self._model = settings.ollama_model
        self._timeout = settings.ollama_timeout_seconds
        self._transport = transport

    async def generate(
        self, request: StrategyDraftGenerationRequest
    ) -> StrategyDraftGenerationResult:
        payload = {
            "model": self._model,
            "stream": False,
            "think": False,
            "options": {"num_predict": 1200},
            "format": _output_schema(request),
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "strategy_proposal_id": str(request.strategy_proposal_id),
                            "evidence": [
                                {"ref": item.ref, "role": item.role, "fact": item.fact,
                                 "experiment_dimension": item.experiment_dimension}
                                for item in request.evidence
                            ],
                            "ALLOWED_SUCCESS_METRICS": request.success_metrics,
                            "ALLOWED_EVIDENCE_REFS": tuple(item.ref for item in request.evidence),
                        },
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                },
            ],
        }
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                response = await client.post(self._url, json=payload)
                response.raise_for_status()
            response_payload = response.json()
            if response_payload.get("done_reason") == "length":
                raise ValueError("Ollama exhausted the Strategy Draft generation budget")
            output = StrategyDraftOutputV2.model_validate_json(
                response_payload["message"]["content"]
            )
        except (httpx.HTTPError, KeyError, TypeError, ValueError, ValidationError) as error:
            raise StrategyDraftProviderError("Strategy draft generation failed") from error
        return StrategyDraftGenerationResult(output, "ollama", self._model)


def _output_schema(request: StrategyDraftGenerationRequest) -> dict[str, object]:
    schema = StrategyDraftOutputV2.model_json_schema()
    direction = schema["$defs"]["StrategyDirectionV2"]
    direction["properties"]["success_metrics"]["items"] = {"enum": list(request.success_metrics)}
    direction["properties"]["evidence_refs"]["items"] = {
        "enum": [item.ref for item in request.evidence]
    }
    return schema
