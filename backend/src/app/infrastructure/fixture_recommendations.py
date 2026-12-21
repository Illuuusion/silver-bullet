"""Offline fixture using the same backend-owned safe rendering contract."""

from app.recommendations.contracts import GeneratedIdea, GenerationRequest, Producer
from app.recommendations.rendering import render_idea


class FixtureGenerator:
    producer = Producer()

    async def generate(self, request: GenerationRequest) -> GeneratedIdea:
        return render_idea(request)
