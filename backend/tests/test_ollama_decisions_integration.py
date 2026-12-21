"""Explicit opt-in local model smoke test; never downloads or calls cloud services."""

import os

import pytest

from app.config import get_settings
from app.decision.decision import validate_decision
from app.decision.generate import GenerateDecision
from app.infrastructure.ollama_decisions import OllamaDecisionProvider
from test_decision_v1 import FakeRepository, context


@pytest.mark.asyncio
async def test_local_ollama_decision_output() -> None:
    if os.environ.get("RUN_LOCAL_OLLAMA_DECISION_TEST") != "1":
        pytest.skip("set RUN_LOCAL_OLLAMA_DECISION_TEST=1 with a configured local model")
    ctx = context()
    provider = await OllamaDecisionProvider.from_local_runtime(get_settings())
    repository = FakeRepository()
    decision = await GenerateDecision(provider, repository)(ctx)
    validate_decision(ctx, decision.output)
    assert repository.rows == [decision]
    assert 1 <= decision.attempt_count <= 2
