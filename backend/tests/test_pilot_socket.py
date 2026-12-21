"""Fail-closed admission of explicit Linux disposable operator targets."""

from uuid import uuid4

import pytest

from app.operations.pilot_socket import socket_target
from test_pilot_access import pilot_settings


def test_exact_socket_database_requires_matching_explicit_target() -> None:
    settings = pilot_settings(
        database_url="postgresql+asyncpg://stage20c2@/stage20c2h?host=/run/pilot-db"
    )
    socket_target(settings, "stage20c2h", uuid4())
    with pytest.raises(ValueError, match="Exact disposable"):
        socket_target(settings, "stage20c2h_other", uuid4())


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://stage20c2@127.0.0.1/stage20c2h",
        "postgresql+asyncpg://stage20c2:secret@/stage20c2h?host=/run/pilot-db",
        "postgresql+asyncpg://stage20c2@/preserved?host=/run/pilot-db",
        "postgresql+asyncpg://stage20c2@/stage20c2h?host=/tmp",
        "postgresql+asyncpg://stage20c2@/stage20c2h?host=/run/pilot-db&port=5432",
        "postgresql+asyncpg://stage20c2@/stage20c2h?host=/run/pilot-db&host=/tmp",
        "postgresql+asyncpg://other@/stage20c2h?host=/run/pilot-db",
        "postgresql+psycopg://stage20c2@/stage20c2h?host=/run/pilot-db",
    ],
)
def test_socket_operator_rejects_tcp_credentials_preserved_and_ambiguous_urls(url: str) -> None:
    with pytest.raises(ValueError, match="Exact disposable"):
        socket_target(pilot_settings(database_url=url), "stage20c2h", uuid4())
