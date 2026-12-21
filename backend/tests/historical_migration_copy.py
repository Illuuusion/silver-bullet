"""Populate an independent historical schema from explicitly synthetic fixtures.

Never downgrade a populated current schema through newer retention guards just to
exercise an older migration. Copy only columns that existed at the tested revision.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

from alembic import command
from sqlalchemy import JSON, MetaData, create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from test_media_analysis_artifacts_integration import (
    MigrationDatabase,
    alembic_config,
    migration_url,
)


@asynccontextmanager
async def historical_copy(
    source: MigrationDatabase, revision: str
) -> AsyncGenerator[MigrationDatabase]:
    source_url = make_url(source.url)
    if not (source_url.database or "").startswith("stage85a_"):
        raise ValueError("Only isolated synthetic migration fixtures may be copied")
    database_name = f"history_{uuid4().hex}"
    target_url = source_url.set(database=database_name).render_as_string(hide_password=False)
    admin = create_engine(
        source_url.set(drivername="postgresql+psycopg", database="postgres"),
        isolation_level="AUTOCOMMIT",
    )
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{database_name}"'))
    target_engine = create_async_engine(target_url)
    try:
        with migration_url(target_url):
            command.upgrade(alembic_config(), revision)
        reader = create_engine(source_url.set(drivername="postgresql+psycopg"))
        writer = create_engine(make_url(target_url).set(drivername="postgresql+psycopg"))
        try:
            old, current = MetaData(), MetaData()
            old.reflect(writer)
            current.reflect(reader)
            with reader.connect() as read, writer.begin() as write:
                write.execute(text("SET CONSTRAINTS ALL DEFERRED"))
                pending: dict[str, list[dict[str, Any]]] = {}
                frozen: dict[str, list[Any]] = {}
                for table in old.tables.values():
                    if table.name == "alembic_version":
                        continue
                    present = current.tables.get(table.name)
                    if present is None:
                        continue
                    columns = [present.c[c.name] for c in table.columns if c.name in present.c]
                    json_columns = [c for c in table.columns if isinstance(c.type, JSON)]
                    for column in json_columns:
                        if isinstance(column.type, JSON):
                            column.type.none_as_null = True
                    null_flags = [
                        present.c[c.name].is_(None).label(f"__sql_null_{c.name}")
                        for c in json_columns
                        if c.name in present.c
                    ]
                    rows = [
                        dict(row) for row in read.execute(select(*columns, *null_flags)).mappings()
                    ]
                    for row in rows:
                        for column in json_columns:
                            flag = f"__sql_null_{column.name}"
                            if flag in row:
                                sql_null = row.pop(flag)
                                if row[column.name] is None and not sql_null:
                                    row[column.name] = JSON.NULL
                    if rows:
                        if "is_frozen" in table.c:
                            frozen[table.name] = [r["id"] for r in rows if r["is_frozen"]]
                            for row in rows:
                                row["is_frozen"] = False
                        pending[table.name] = rows
                # Cyclic historical FKs and trigger-checked provenance need
                # dependency order based on populated rows, not table names.
                # Savepoints defer a table until its dependencies are inserted;
                # every trigger stays enabled throughout fixture construction.
                membership = {
                    "content_dataset_members": "content_datasets",
                    "comparable_performance_evidence_members": "comparable_performance_evidence",
                    "content_performance_association_members": "content_performance_associations",
                }
                while pending:
                    progress = False
                    last_error: DBAPIError | None = None
                    for name, rows in list(pending.items()):
                        try:
                            with write.begin_nested():
                                write.execute(old.tables[name].insert(), rows)
                                parent = membership.get(name)
                                if parent and frozen.get(parent):
                                    table = old.tables[parent]
                                    write.execute(
                                        table.update()
                                        .where(table.c.id.in_(frozen[parent]))
                                        .values(is_frozen=True)
                                    )
                        except DBAPIError as error:
                            last_error = error
                            continue
                        del pending[name]
                        progress = True
                    if not progress:
                        raise RuntimeError(
                            f"Historical fixture dependencies unresolved: {list(pending)}"
                        ) from last_error
        finally:
            reader.dispose()
            writer.dispose()
        yield MigrationDatabase(
            target_url,
            async_sessionmaker(target_engine, expire_on_commit=False),
            target_engine,
        )
    finally:
        await target_engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{database_name}" WITH (FORCE)'))
        admin.dispose()
