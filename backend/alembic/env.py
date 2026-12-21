from alembic import context
from sqlalchemy import engine_from_config, pool
from sqlalchemy.engine import make_url

import app.content.models  # noqa: F401
import app.creators.models  # noqa: F401
import app.identity.models  # noqa: F401
import app.infrastructure.persistence.analysis_execution  # noqa: F401
import app.infrastructure.persistence.decision_refresh  # noqa: F401
import app.infrastructure.persistence.decisions  # noqa: F401
import app.infrastructure.persistence.legal  # noqa: F401
import app.infrastructure.persistence.recommendations  # noqa: F401
import app.infrastructure.persistence.runtime_state  # noqa: F401
import app.infrastructure.persistence.studio_models  # noqa: F401
import app.infrastructure.persistence.trend_library  # noqa: F401
import app.planning.models  # noqa: F401
import app.social.import_models  # noqa: F401
import app.social.models  # noqa: F401
from app.config import get_settings
from app.infrastructure.database import Base

config = context.config
database_url = make_url(get_settings().database_url).set(drivername="postgresql+psycopg")
config.set_main_option(
    "sqlalchemy.url", database_url.render_as_string(hide_password=False).replace("%", "%%")
)
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(url=config.get_main_option("sqlalchemy.url"), target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section) or {},
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
