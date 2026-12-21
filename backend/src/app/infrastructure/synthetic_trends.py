"""Entirely fictional fixtures and original local vector covers. No network I/O."""

from datetime import datetime, timedelta

from app.trends.contracts import (
    Metric,
    MetricSeries,
    Observation,
    ProviderInfo,
    Rights,
    Text,
    TrendItem,
)

# Topic, title, description and abstract technique are authored for this preview.
CATALOG = (
    (
        "study",
        "studygram",
        "Учиться меньше. Помнить больше.",
        "Study less. Remember more.",
        "Три коротких подхода вместо одной бесконечной сессии.",
        "Three short sessions instead of one endless study night.",
        "Осознанная подготовка к учёбе",
        "A mindful study routine",
    ),
    (
        "work",
        "worklife",
        "Рабочий день с чистого листа",
        "A fresh start to the workday",
        "Один стол, один список и место для главного.",
        "One desk, one list and room for what matters.",
        "Планирование рабочего дня",
        "Planning a workday",
    ),
    (
        "study",
        "studytips",
        "Конспект, который хочется открыть",
        "Notes you want to come back to",
        "Превращаем сложную тему в понятную визуальную карту.",
        "Turn a complex topic into a simple visual map.",
        "Наглядные учебные заметки",
        "Visual study notes",
    ),
    (
        "work",
        "career",
        "Когда встреча могла быть письмом",
        "When the meeting could be an email",
        "Знакомая офисная ситуация через смену двух ролей.",
        "A familiar office moment told through two different roles.",
        "Повседневные рабочие ситуации",
        "Everyday work situations",
    ),
    (
        "technology",
        "tech",
        "Маленький инструмент, большой порядок",
        "Small tool. Clearer space.",
        "Практичный цифровой ритуал без сложных настроек.",
        "A practical digital ritual without a complicated setup.",
        "Цифровая организация",
        "Digital organization",
    ),
    (
        "humor",
        "comedy",
        "Я до кофе / я после кофе",
        "Me before coffee / me after coffee",
        "Контраст настроений и один неожиданный финал.",
        "Contrasting moods and one unexpected ending.",
        "Комичный бытовой контраст",
        "A funny everyday contrast",
    ),
    (
        "business",
        "smallbusiness",
        "За кадром маленького дела",
        "Behind a small business",
        "От первой заметки до аккуратно собранного заказа.",
        "From the first note to a carefully packed order.",
        "Повседневная жизнь небольшого бизнеса",
        "Daily life in a small business",
    ),
    (
        "sport",
        "running",
        "Первые десять минут — уже начало",
        "The first ten minutes count",
        "Простой ритуал подготовки к короткой пробежке.",
        "A simple ritual before a short run.",
        "Подготовка к пробежке",
        "Getting ready for a run",
    ),
    (
        "lifestyle",
        "slowliving",
        "Утро без спешки",
        "A slower kind of morning",
        "Свет, тишина и три небольших действия для себя.",
        "Light, quiet and three small moments for yourself.",
        "Спокойный утренний ритуал",
        "A quiet morning ritual",
    ),
    (
        "study",
        "learning",
        "Объясни это за минуту",
        "Explain it in a minute",
        "Один вопрос, простой предмет и понятное объяснение.",
        "One question, a simple prop and a clear explanation.",
        "Объяснение новой темы",
        "Explaining a new topic",
    ),
    (
        "work",
        "productivity",
        "Закрыть ноутбук вовремя",
        "Close the laptop on time",
        "Небольшой ритуал завершения рабочего дня.",
        "A small ritual to finish the workday.",
        "Завершение рабочего дня",
        "Finishing the workday",
    ),
    (
        "technology",
        "gadgets",
        "Что действительно нужно на столе",
        "What your desk actually needs",
        "Три предмета и объяснение роли каждого.",
        "Three objects and the purpose of each.",
        "Минималистичное рабочее пространство",
        "A minimal workspace",
    ),
)

METRIC_MULTIPLIERS: tuple[tuple[Metric, int], ...] = (("likes", 1), ("views", 24), ("comments", 0))


class SyntheticTrendProvider:
    def info(self) -> ProviderInfo:
        return ProviderInfo(
            id="synthetic",
            name="Synthetic Studio",
            synthetic=True,
            active=True,
            popular_metric="likes",
            max_age_hours=24,
        )

    async def discover(self, now: datetime) -> tuple[TrendItem, ...]:
        # Stable within each UTC hour; never masquerades as observed Instagram data.
        anchor = now.replace(minute=0, second=0, microsecond=0)
        result: list[TrendItem] = []
        for index, (category, tag, ru, en, desc_ru, desc_en, theme_ru, theme_en) in enumerate(
            CATALOG
        ):
            hours = (2, 4, 9, 18, 25, 30, 42, 52, 76, 100, 140, 192)[index]
            published = anchor - timedelta(hours=hours)
            metrics: list[MetricSeries] = []
            for name, multiplier in METRIC_MULTIPLIERS:
                if index in (3, 8) or name == "views" and index % 3 == 0 and index != 6:
                    continue
                value = (750 + index * 387) * multiplier
                history = index in (2, 4, 6, 10) and name == "views"
                observations = (
                    tuple(
                        Observation(at=anchor - timedelta(hours=age), value=int(value * fraction))
                        for age, fraction in ((8, 0.5), (4, 0.7), (0, 1.0))
                    )
                    if history
                    else (Observation(at=anchor, value=value),)
                )
                metrics.append(MetricSeries(name=name, observations=observations))
            result.append(
                TrendItem(
                    id=f"synthetic-{index + 1:02}",
                    provider="synthetic",
                    source_id=f"concept-{index + 1}",
                    title=Text(ru=ru, en=en),
                    description=Text(ru=desc_ru, en=desc_en),
                    hashtags=(tag, "reelsideas"),
                    published_at=published if index != 11 else None,
                    updated_at=anchor,
                    rights=Rights(
                        display=True,
                        creative_summary=True,
                        cover=True,
                        link=False,
                        expires_at=anchor + timedelta(hours=24),
                    ),
                    theme=Text(ru=theme_ru, en=theme_en),
                    technique=Text(
                        ru=(
                            "Короткая визуальная история, крупные планы, "
                            "контраст начала и результата."
                        ),
                        en=(
                            "A short visual story, close-up shots, "
                            "contrast between the start and the result."
                        ),
                    ),
                    cover_path=f"/trends/{category}.svg" if index not in (3, 9) else None,
                    metrics=tuple(metrics),
                )
            )
        return tuple(result)
