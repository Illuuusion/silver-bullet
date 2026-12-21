"""Bounded discovery, provenance, rights, deduplication and transparent ranking."""

import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit

from app.trends.categories import CATEGORIES, classify
from app.trends.contracts import IdeaWorkspace, Language, Mode, Source, TrendItem, TrendProvider


def original_link(value: str | None, platform: str = "instagram") -> str | None:
    if not value:
        return None
    url = urlsplit(value)
    if platform == "youtube":
        return (
            value
            if (
                url.scheme == "https"
                and url.netloc == "www.youtube.com"
                and url.path == "/watch"
                and re.fullmatch(r"v=[A-Za-z0-9_-]{11}", url.query)
                and not url.fragment
            )
            else None
        )
    if (
        url.scheme == "https"
        and url.netloc in {"instagram.com", "www.instagram.com"}
        and re.fullmatch(r"/(?:reel|p)/[A-Za-z0-9_-]+/?", url.path)
        and not url.query
        and not url.fragment
    ):
        return value
    return None


def latest(item: TrendItem, name: str) -> int | None:
    series = next((series for series in item.metrics if series.name == name), None)
    return (
        max(series.observations, key=lambda point: point.at).value
        if series and series.observations
        else None
    )


def growth(item: TrendItem, now: datetime) -> float | None:
    if item.platform == "youtube":
        return None
    series = next((series for series in item.metrics if series.name == "views"), None)
    points = sorted(series.observations, key=lambda point: point.at) if series else []
    if (
        len(points) < 3
        or len({point.at for point in points}) != len(points)
        or points[0].at < now - timedelta(hours=24)
        or points[-1].at - points[0].at < timedelta(hours=6)
        or points[-1].at < now - timedelta(hours=2)
        or any(b.value < a.value for a, b in zip(points, points[1:], strict=False))
    ):
        return None
    delta = points[-1].value - points[0].value
    return delta / ((points[-1].at - points[0].at).total_seconds() / 3600) if delta > 0 else None


class TrendDiscoveryService:
    def __init__(self, provider: TrendProvider, *others: TrendProvider) -> None:
        self.provider = provider
        self.providers = (provider, *others)

    async def eligible(self, now: datetime) -> list[TrendItem]:
        items: list[TrendItem] = []
        for provider in self.providers:
            info = provider.info()
            if info.active:
                items.extend(
                    item
                    for item in (await provider.discover(now))[:2000]
                    if item.provider == info.id and item.platform == info.platform
                )
        infos = {provider.info().id: provider.info() for provider in self.providers}
        unique: dict[str, TrendItem] = {}
        identities: set[str] = set()
        for item in sorted(
            items,
            key=lambda item: item.updated_at,
            reverse=True,
        ):
            if (
                not item.rights.display
                or item.rights.expires_at <= now
                or item.updated_at > now
                or item.updated_at < now - timedelta(hours=infos[item.provider].max_age_hours)
                or item.published_at is not None
                and item.published_at > item.updated_at
                or any(
                    point.at > item.updated_at
                    or item.published_at is not None
                    and point.at < item.published_at
                    for series in item.metrics
                    for point in series.observations
                )
            ):
                continue
            identity = f"{item.platform}:{item.source_id}"
            link = original_link(item.permalink, item.platform)
            aliases = {identity}
            if link:
                aliases.add(
                    link.replace("https://www.instagram.com/", "https://instagram.com/").rstrip("/")
                )
            if not aliases.intersection(identities) and item.id not in unique:
                unique[item.id] = item
                identities.update(aliases)
        return list(unique.values())

    async def feed(
        self,
        now: datetime,
        *,
        category: str = "all",
        tag: str = "",
        mode: Mode = "fresh",
        days: int = 30,
        metrics_only: bool = False,
        source: Source = "all",
        youtube_consent: bool = False,
    ) -> dict[str, object]:
        if (
            days not in (0, 1, 7, 30)
            or category != "all"
            and category not in {item.id for item in CATEGORIES}
        ):
            raise ValueError("Unknown category")
        items = await self.eligible(now)
        items = [
            item
            for item in items
            if (source == "all" or item.platform == source)
            and (item.platform != "youtube" or youtube_consent)
        ]
        providers = [
            provider.info()
            for provider in self.providers
            if source == "all" or provider.info().platform == source
        ]
        active = [info for info in providers if info.active]
        info = (active or providers or [self.provider.info()])[0]
        comparable = len({provider.platform for provider in active}) <= 1
        popular_metric = info.popular_metric if comparable else None
        tags = sorted({tag for item in items for tag in item.hashtags})
        tag = tag.strip().lower().lstrip("#")
        selected = [
            item
            for item in items
            if (category == "all" or category in (*classify(item.hashtags), *item.topic_ids))
            and (
                not tag
                or any(
                    tag in candidate.lower()
                    for candidate in (
                        *item.hashtags,
                        item.title.ru,
                        item.title.en,
                        item.channel_title or "",
                    )
                )
            )
            and (
                days == 0
                or item.published_at is not None
                and item.published_at >= now - timedelta(days=days)
            )
            and (
                not metrics_only
                or any(latest(item, name) is not None for name in ("views", "likes", "comments"))
            )
        ]
        supported = {
            "fresh": any(item.published_at is not None for item in items),
            "popular": popular_metric is not None
            and any(latest(item, popular_metric) is not None for item in items),
            "rising": comparable
            and info.growth_allowed
            and any(growth(item, now) is not None for item in items),
        }
        if mode == "fresh":
            selected = [item for item in selected if item.published_at is not None]
            selected.sort(
                key=lambda item: (item.published_at or item.updated_at, item.id), reverse=True
            )
        elif mode == "popular":
            selected = [item for item in selected if latest(item, popular_metric or "") is not None]
            selected.sort(
                key=lambda item: (latest(item, popular_metric or "") or 0, item.id),
                reverse=True,
            )
        else:
            selected = [
                item for item in selected if supported["rising"] and growth(item, now) is not None
            ]
            selected.sort(key=lambda item: (growth(item, now) or 0, item.id), reverse=True)
        return {
            "provider": info.model_copy(update={"popular_metric": popular_metric}).model_dump(),
            "providers": [provider.model_dump() for provider in providers],
            "source": source,
            "last_success_at": max(
                (provider.last_success_at for provider in providers if provider.last_success_at),
                default=None,
            ),
            "categories": [item.model_dump() for item in CATEGORIES],
            "tags": tags,
            "modes": supported,
            "mode": mode,
            "as_of": now,
            "items": [self.view(item, now) for item in selected[:200]],
        }

    def view(self, item: TrendItem, now: datetime) -> dict[str, object]:
        cover = item.cover_path
        # Local synthetic stills and separately validated provider-bound YouTube thumbnails.
        safe_cover = (
            cover
            if cover
            and re.fullmatch(r"/trends/[a-z0-9_-]+\.(?:svg|png|webp|jpg)", cover)
            and item.rights.cover
            else None
        )
        if item.platform == "youtube":
            synthetic = any(
                provider.info().synthetic and provider.info().id == item.provider
                for provider in self.providers
            )
            safe_cover = (
                safe_cover
                if synthetic
                else cover
                if (
                    cover
                    and item.rights.cover
                    and re.fullmatch(
                        rf"https://i\.ytimg\.com/vi(?:_webp)?/{re.escape(item.source_id)}/"
                        r"[A-Za-z0-9_-]+\.(?:jpg|webp)",
                        cover,
                    )
                )
                else None
            )
        return {
            "id": item.id,
            "title": item.title.model_dump(),
            "description": item.description.model_dump(),
            "categories": sorted(set((*classify(item.hashtags), *item.topic_ids))),
            "hashtags": item.hashtags,
            "published_at": item.published_at,
            "updated_at": item.updated_at,
            "provider": item.provider,
            "platform": item.platform,
            "channel_title": item.channel_title,
            "channel_url": f"https://www.youtube.com/channel/{item.channel_id}"
            if item.platform == "youtube"
            and item.channel_id
            and re.fullmatch(r"UC[A-Za-z0-9_-]{22}", item.channel_id)
            else None,
            "duration_seconds": item.duration_seconds,
            "api_version": item.api_version,
            "metric_definition": item.metric_definition,
            "expires_at": item.rights.expires_at,
            "cover": safe_cover,
            "permalink": original_link(item.permalink, item.platform) if item.rights.link else None,
            "can_save": item.rights.creative_summary or item.platform == "youtube",
            "metrics": {
                name: {
                    "value": latest(item, name),
                    "observed_at": max(
                        (
                            point.at
                            for series in item.metrics
                            if series.name == name
                            for point in series.observations
                        ),
                        default=None,
                    ),
                }
                for name in ("views", "likes", "comments")
            },
            "growth_per_hour": growth(item, now),
        }

    async def save_idea(
        self,
        item_id: str,
        language: Language,
        now: datetime,
        workspace: IdeaWorkspace,
        *,
        youtube_consent: bool = False,
    ) -> dict[str, object]:
        item = next((item for item in await self.eligible(now) if item.id == item_id), None)
        if item is None:
            raise ValueError("Idea unavailable")
        if item.platform == "youtube":
            if not youtube_consent:
                raise ValueError("YouTube consent required")
            category = next(
                (category for category in CATEGORIES if category.id in item.topic_ids), None
            )
            theme = (
                getattr(category.label, language)
                if category
                else ("Моя новая тема" if language == "ru" else "My new topic")
            )
            # Only our own search folder prompt. Never summarize/copy YouTube API data.
            note = (
                f"Тема: {theme}\nМой ракурс и примеры: "
                if language == "ru"
                else f"Topic: {theme}\nMy angle and examples: "
            )
            return await workspace.save(note, language)
        if not item.rights.creative_summary:
            raise ValueError("Idea unavailable")
        theme, technique = getattr(item.theme, language), getattr(item.technique, language)
        note = (
            (
                f"Тема: {theme}\nТворческий приём: {technique}\n\n"
                "Создай оригинальный сценарий на эту тему с моими примерами и собственной подачей. "
                "Не воспроизводи чужие реплики или последовательность сцен.\n"
                "Мой ракурс и детали: "
            )
            if language == "ru"
            else (
                f"Topic: {theme}\nCreative approach: {technique}\n\n"
                "Create an original script on this topic with my own examples and delivery. "
                "Do not reproduce someone else's lines or sequence of scenes.\n"
                "My angle and details: "
            )
        )
        # No URL, caption, transcript, image, metrics, or external source identity enters Gemma.
        return await workspace.save(note, language)
