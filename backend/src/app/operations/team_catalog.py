"""Pre-claim filter for explicit catalog commands; never accepts media or old work."""

from datetime import datetime

from sqlalchemy import String, and_, cast, select
from sqlalchemy.sql.elements import ColumnElement

from app.infrastructure.persistence.runtime_state import OutboxEvent
from app.social.import_models import RecentContentImport


def fresh_catalog_events(not_before: datetime) -> ColumnElement[bool]:
    imports = select(cast(RecentContentImport.id, String)).where(
        RecentContentImport.created_at >= not_before,
        RecentContentImport.catalog_only.is_(True),
        RecentContentImport.full_history.is_(False),
        RecentContentImport.max_items <= 20,
    )
    return and_(
        OutboxEvent.event_type == "social.recent_import.requested",
        OutboxEvent.created_at >= not_before,
        OutboxEvent.payload["import_id"].as_string().in_(imports),
    )
