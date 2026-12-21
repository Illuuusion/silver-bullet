"""Deterministic catalog ranking of stored observations, never an AI performance claim."""

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel

CatalogSort = Literal["newest", "views", "likes", "comments", "engagement", "views_7d"]
CatalogPeriod = Literal["30d", "year", "all"]
ENGAGEMENT_METRICS = ("views", "likes", "comments", "shares", "saves")


class CatalogMetric(BaseModel):
    value: str
    observed_at: datetime


def engagement(metrics: dict[str, CatalogMetric | None]) -> Decimal | None:
    """Interaction events per 100 views (%), from one complete Insights observation.

    This is a descriptive lifetime ratio, not unique people, reach or an age adjustment.
    Missing inputs, mixed observation times and zero views make the ratio unavailable.
    """
    values = [metrics.get(name) for name in ENGAGEMENT_METRICS]
    if any(value is None for value in values):
        return None
    present = [value for value in values if value is not None]
    if len({value.observed_at for value in present}) != 1:
        return None
    numbers = [Decimal(value.value) for value in present]
    if any(not value.is_finite() or value < 0 for value in numbers) or numbers[0] <= 0:
        return None
    return sum(numbers[1:]) * 100 / numbers[0]
