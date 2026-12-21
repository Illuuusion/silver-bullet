"""Offline generation from one sealed DecisionContext, outside any database transaction."""

from datetime import UTC, datetime
from typing import Protocol
from uuid import uuid4

from pydantic import ValidationError

from app.content.datasets import canonical_bytes
from app.decision.context import DecisionContextV1
from app.decision.decision import (
    DecisionInsertV1,
    DecisionOutputV1,
    DecisionV1,
    DecisionValidationError,
    Producer,
    validate_decision,
)
from app.decision.wire import model_context_json


class DecisionProvider(Protocol):
    producer: Producer

    async def generate(self, context_json: str, repair_error: str | None = None) -> str: ...


class DecisionRepository(Protocol):
    async def insert(self, decision: DecisionInsertV1) -> DecisionV1: ...


class DecisionGenerationError(ValueError):
    pass


class GenerateDecision:
    def __init__(self, provider: DecisionProvider, repository: DecisionRepository) -> None:
        self._provider = provider
        self._repository = repository

    async def __call__(self, context: DecisionContextV1) -> DecisionV1:
        # Reparse every field and fingerprint before exposing the supplied context.
        try:
            context = DecisionContextV1.model_validate(context.model_dump(mode="python"))
        except ValidationError as error:
            raise DecisionGenerationError("invalid DecisionContext") from error
        context_bytes = context.canonical_json()
        context_json = context_bytes.decode("utf-8")
        provider_context_json = model_context_json(context)
        error_text: str | None = None
        for attempt in (1, 2):
            try:
                raw = await self._provider.generate(provider_context_json, error_text)
                output = DecisionOutputV1.model_validate_json(raw)
                validate_decision(context, output)
            except (ValidationError, DecisionValidationError, ValueError) as error:
                error_text = str(error)[:1000]
                if attempt == 2:
                    raise DecisionGenerationError("invalid Decision output after repair") from error
                continue
            decision = DecisionInsertV1(
                decision_id=uuid4(),
                generated_at=datetime.now(UTC),
                creator_id=context.creator_scope.creator_id,
                social_account_id=context.creator_scope.social_account_id,
                context_json=context_json,
                model_context_json=provider_context_json,
                output=output,
                producer=self._provider.producer,
                attempt_count=attempt,
            )
            # One short transaction in repository.insert; no session exists during inference.
            return await self._repository.insert(decision)
        raise AssertionError("unreachable")


def output_bytes(output: DecisionOutputV1) -> bytes:
    return canonical_bytes(output.model_dump(mode="json"))
