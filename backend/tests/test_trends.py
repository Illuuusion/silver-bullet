"""Discovery policy tests without network, database, tokens or model execution."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.infrastructure.synthetic_trends import SyntheticTrendProvider
from app.trends.contracts import Language, MetricSeries, Observation, ProviderInfo, TrendItem
from app.trends.service import TrendDiscoveryService, growth, original_link

NOW = datetime(2026, 11, 6, 12, tzinfo=UTC)


class Provider:
    def __init__(self, items: tuple[TrendItem, ...], active: bool = True) -> None:
        self.items, self.active = items, active

    def info(self) -> ProviderInfo:
        return SyntheticTrendProvider().info().model_copy(update={"active": self.active})

    async def discover(self, now: datetime) -> tuple[TrendItem, ...]:
        return self.items


@pytest.mark.asyncio
async def test_categories_search_dates_and_metric_missingness() -> None:
    service = TrendDiscoveryService(SyntheticTrendProvider())
    fresh: Any = await service.feed(NOW, category="study", days=7)
    assert [row["id"] for row in fresh["items"]] == ["synthetic-01", "synthetic-03", "synthetic-10"]
    assert fresh["items"][0]["metrics"]["views"]["value"] is None
    assert fresh["items"][0]["metrics"]["comments"]["value"] == 0
    work: Any = await service.feed(NOW, category="work", tag="#career", days=1)
    assert len(work["items"]) == 1 and work["items"][0]["cover"] is None
    assert work["items"][0]["permalink"] is None
    assert not (await service.feed(NOW, tag="unknown"))["items"]
    assert not (await service.feed(NOW, category="work", tag="career", metrics_only=True))["items"]
    with pytest.raises(ValueError):
        await service.feed(NOW, category="unknown")


@pytest.mark.asyncio
async def test_ranking_requires_comparable_history_and_preserves_zero() -> None:
    service = TrendDiscoveryService(SyntheticTrendProvider())
    rising: Any = await service.feed(NOW, mode="rising", days=30)
    assert rising["modes"]["rising"] and len(rising["items"]) == 4
    values = [row["growth_per_hour"] for row in rising["items"]]
    assert values == sorted(values, reverse=True)
    popular: Any = await service.feed(NOW, mode="popular", days=30)
    assert all(row["metrics"]["likes"]["value"] is not None for row in popular["items"])
    items = await service.eligible(NOW)
    no_metrics = next(item for item in items if not item.metrics)
    unavailable: Any = await TrendDiscoveryService(Provider((no_metrics,))).feed(NOW, mode="rising")
    assert not unavailable["items"] and not unavailable["modes"]["rising"]
    growing = next(item for item in items if growth(item, NOW) is not None)
    reset = growing.model_copy(
        update={
            "metrics": (
                MetricSeries(
                    name="views",
                    observations=(
                        Observation(at=NOW - timedelta(hours=8), value=100),
                        Observation(at=NOW - timedelta(hours=4), value=90),
                        Observation(at=NOW, value=120),
                    ),
                ),
            )
        }
    )
    assert growth(reset, NOW) is None
    assert growth(growing, NOW + timedelta(hours=3)) is None


@pytest.mark.asyncio
async def test_expiry_revocation_dedup_and_rights_fail_closed() -> None:
    item = (await SyntheticTrendProvider().discover(NOW))[0]
    old = item.model_copy(update={"id": "old", "updated_at": NOW - timedelta(hours=25)})
    expired = item.model_copy(
        update={"id": "expired", "rights": item.rights.model_copy(update={"expires_at": NOW})}
    )
    hidden = item.model_copy(
        update={"id": "hidden", "rights": item.rights.model_copy(update={"display": False})}
    )
    duplicate = item.model_copy(update={"id": "duplicate"})
    service = TrendDiscoveryService(Provider((item, duplicate, old, expired, hidden)))
    assert len(await service.eligible(NOW)) == 1
    assert not await TrendDiscoveryService(Provider((item,), active=False)).eligible(NOW)
    item = item.model_copy(
        update={
            "cover_path": "https://invalid.test/picture.jpg",
            "permalink": "https://instagram.com.evil.test/reel/abc",
        }
    )
    view = service.view(item, NOW)
    assert view["cover"] is None and view["permalink"] is None
    assert original_link("https://www.instagram.com/reel/abc_123/")
    assert not original_link("https://www.instagram.com/reel/abc?token=secret")


@pytest.mark.asyncio
async def test_only_approved_creative_summary_enters_editable_note() -> None:
    notes: list[str] = []

    class Workspace:
        async def save(self, note: str, language: Language) -> dict[str, object]:
            notes.append(note)
            return {"id": "saved", "note": note, "language": language}

    provider = SyntheticTrendProvider()
    item = (await provider.discover(NOW))[0]
    service = TrendDiscoveryService(provider)
    for language in ("ru", "en"):
        result = await service.save_idea(item.id, language, NOW, Workspace())
        assert result["language"] == language
        assert getattr(item.theme, language) in notes[-1]
        assert getattr(item.description, language) not in notes[-1]
        assert item.id not in notes[-1] and "http" not in notes[-1]
    denied = item.model_copy(
        update={"rights": item.rights.model_copy(update={"creative_summary": False})}
    )
    with pytest.raises(ValueError):
        await TrendDiscoveryService(Provider((denied,))).save_idea(item.id, "ru", NOW, Workspace())
    assert len(notes) == 2
