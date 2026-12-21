"""Extensible, deterministic tag taxonomy; no model inference or keyword scraping."""

from app.trends.contracts import Category, Text

CATEGORIES = tuple(
    Category(id=key, label=Text(ru=ru, en=en), hashtags=tags)
    for key, ru, en, tags in (
        ("study", "Учёба", "Study", ("studygram", "studytips", "learning")),
        ("work", "Работа", "Work", ("worklife", "career", "productivity")),
        ("humor", "Юмор", "Humor", ("comedy", "relatable", "sketch")),
        ("technology", "Технологии", "Technology", ("tech", "aitools", "gadgets")),
        ("business", "Бизнес", "Business", ("business", "entrepreneur", "smallbusiness")),
        ("sport", "Спорт", "Sport", ("fitness", "running", "workout")),
        ("lifestyle", "Лайфстайл", "Lifestyle", ("lifestyle", "dailyrituals", "slowliving")),
    )
)


def classify(tags: tuple[str, ...]) -> list[str]:
    normalized = {tag.lower().lstrip("#") for tag in tags}
    return [category.id for category in CATEGORIES if normalized.intersection(category.hashtags)]
