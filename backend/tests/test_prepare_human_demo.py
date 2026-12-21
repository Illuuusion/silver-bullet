"""Safety gates run before a demo command touches any database or model."""

import sys

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy.dialects.postgresql.asyncpg import PGDialect_asyncpg
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine

from app.config import Settings
from app.operations import prepare_human_demo

MALFORMED_LOCAL_URLS = (
    "postgresql+asyncpg://localhost/demo#",
    "postgresql+asyncpg://localhost/demo#anything",
    "postgresql+asyncpg://localhost/demo?",
    "postgresql+asyncpg://localhost:-1/demo",
    "postgresql+asyncpg://localhost:0/demo",
    "postgresql+asyncpg://localhost:65536/demo",
    "postgresql+asyncpg://localhost:notaport/demo",
    "postgresql+asyncpg://localhost:/demo",
    "postgresql+asyncpg://localhost:+5432/demo",
    "postgresql+asyncpg://localhost:54.32/demo",
    "postgresql+asyncpg://localhost:999999999999999999999999999/demo",
)


@pytest.fixture(autouse=True)
def local_mock_model_config(monkeypatch: pytest.MonkeyPatch) -> None:
    # Проверяется профиль demo; эти тесты не вызывают настоящий model provider.
    monkeypatch.setenv("APP_LLM_PROVIDER", "ollama")


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ("decision", "publications", "completed"))
@pytest.mark.parametrize("database_url", MALFORMED_LOCAL_URLS)
async def test_malformed_url_refused_before_engine_connect(
    phase: str, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(_env_file=None, database_url=database_url)  # pyright: ignore[reportCallIssue]

    def forbidden_connection(_: object) -> None:
        pytest.fail("Malformed URL reached AsyncEngine.connect")

    monkeypatch.setattr(AsyncEngine, "connect", forbidden_connection)
    with pytest.raises(ValueError, match="requires a loopback PostgreSQL target") as error:
        await prepare_human_demo.PrepareHumanDemo(settings).run(phase)
    assert str(error.value) == "Local human demo preparation requires a loopback PostgreSQL target."


def test_percent_encoded_markers_are_not_delimiters() -> None:
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        database_url="postgresql+asyncpg://localhost/demo%23%3F",
    )
    prepare_human_demo.require_local(settings)


@pytest.mark.parametrize(
    "database_url",
    (
        "postgresql+asyncpg://localhost/demo?host=remote.example",
        "postgresql+asyncpg://localhost/demo?hostaddr=203.0.113.10",
        "postgresql+asyncpg://remote.example/demo",
        "postgresql+asyncpg://localhost/demo?host=localhost&host=remote.example",
        "postgresql+asyncpg://localhost/demo?host=remote.example&host=localhost",
        "postgresql+asyncpg://localhost/demo?%68ost=%72emote.example",
        "postgresql+asyncpg://localhost/demo?host=",
        "postgresql+asyncpg://localhost/demo?host",
        "postgresql+asyncpg://localhost/demo?host=localhost,remote.example&port=5432,5432",
        "postgresql+asyncpg://localhost/demo?host=localhost:5432&host=127.0.0.1:5432",
        "postgresql+asyncpg://localhost,remote.example/demo",
        "postgresql+asyncpg://localhost/demo?dsn=postgresql%3A%2F%2Fremote.example%2Fdemo",
        "postgresql+asyncpg://localhost/demo?service=remote",
        "postgresql+asyncpg://localhost/demo?servicefile=/tmp/pg_service.conf",
        "postgresql+asyncpg:///demo?host=/tmp",
        "postgresql+asyncpg:///demo",
        "postgresql+asyncpg://localhost/demo?options=anything",
        "postgresql+asyncpg://localhost/demo#advanced-form",
        "postgresql+psycopg://localhost/demo",
        "postgresql+asyncpg://localhost:invalid/demo",
        "not-a-database-url",
    ),
)
def test_postgresql_target_fails_closed(database_url: str) -> None:
    settings = Settings(_env_file=None, database_url=database_url)  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValueError, match="requires a loopback PostgreSQL target"):
        prepare_human_demo.require_local(settings)


@pytest.mark.parametrize("host", ("localhost", "127.0.0.1", "[::1]"))
@pytest.mark.parametrize("port", ("", ":1", ":5432", ":65535"))
def test_plain_loopback_target_is_allowed(host: str, port: str) -> None:
    database_url = f"postgresql+asyncpg://{host}{port}/demo"
    settings = Settings(_env_file=None, database_url=database_url)  # pyright: ignore[reportCallIssue]
    prepare_human_demo.require_local(settings)
    _, options = PGDialect_asyncpg().create_connect_args(make_url(database_url))
    assert options["host"] in {"localhost", "127.0.0.1", "::1"}


def test_dialect_query_host_overrides_authority_without_connecting() -> None:
    url = make_url("postgresql+asyncpg://localhost/demo?host=remote.example")
    _, options = PGDialect_asyncpg().create_connect_args(url)
    assert url.host == "localhost"
    assert options["host"] == "remote.example"


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ("decision", "publications", "completed"))
@pytest.mark.parametrize("query", ("host=remote.example", "hostaddr=203.0.113.10"))
async def test_override_refused_before_operator_connection(
    phase: str, query: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        database_url=f"postgresql+asyncpg://localhost/demo?{query}",
    )

    def forbidden_connection(_: object) -> None:
        pytest.fail("Unsafe target reached the operator database connection")

    monkeypatch.setattr(prepare_human_demo.PrepareHumanDemo, "_operator_lock", forbidden_connection)
    with pytest.raises(ValueError, match="requires a loopback PostgreSQL target"):
        await prepare_human_demo.PrepareHumanDemo(settings).run(phase)


@pytest.mark.parametrize(
    "database_url",
    (
        "postgresql+asyncpg://demo:credential-sentinel@localhost/demo?host=remote.example",
        "postgresql+asyncpg://demo:credential-sentinel@localhost:invalid/demo",
        *(
            url.replace("//localhost", "//demo:credential-sentinel@localhost")
            for url in MALFORMED_LOCAL_URLS
        ),
    ),
)
def test_cli_target_error_does_not_echo_credentials(
    database_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Synthetic sentinel, never a configured credential.
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        database_url=database_url,
    )
    monkeypatch.setattr(prepare_human_demo, "get_settings", lambda: settings)
    monkeypatch.setattr(sys, "argv", ["prepare_human_demo", "decision"])
    with pytest.raises(SystemExit) as error:
        prepare_human_demo.main()
    assert error.value.code == 1
    captured = capsys.readouterr()
    assert "requires a loopback PostgreSQL target" in captured.err
    assert "credential-sentinel" not in captured.err + captured.out
    assert "postgresql" not in captured.err + captured.out


@pytest.mark.parametrize("phase", ("decision", "publications", "completed"))
def test_cli_refuses_production(
    phase: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        environment="production",
        development_auth_enabled=False,
        creator_auth_key=SecretStr(Fernet.generate_key().decode()),
        database_url=Settings.model_fields["database_url"].default,
        web_origin="https://creator.example",
        pilot_email_allowlist=["pilot@example.com"],
        token_vault_master_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        mail_adapter="ses",
        email_sender_address="signin@example.com",
        ses_region="us-east-1",
    )
    monkeypatch.setattr(prepare_human_demo, "get_settings", lambda: settings)
    monkeypatch.setattr(sys, "argv", ["prepare_human_demo", phase])
    with pytest.raises(SystemExit) as error:
        prepare_human_demo.main()
    assert error.value.code == 1
    assert "requires APP_ENVIRONMENT=development" in capsys.readouterr().err


@pytest.mark.parametrize(
    "overrides",
    (
        {"database_url": "postgresql+asyncpg://localhost.example/demo"},
        {"llm_provider": "disabled"},
        {"ollama_base_url": "https://remote.example"},
        {"ollama_base_url": "http://localhost:11434?host=remote.example"},
        {"ollama_model": "another-model"},
        {
            "environment": "staging",
            "mail_adapter": "ses",
            "email_sender_address": "signin@example.com",
            "ses_region": "us-east-1",
        },
    ),
)
def test_refuses_nonlocal_configuration(overrides: dict[str, str]) -> None:
    settings = Settings(_env_file=None, **overrides)  # pyright: ignore[reportCallIssue, reportArgumentType]
    with pytest.raises(ValueError):
        prepare_human_demo.require_local(settings)


@pytest.mark.asyncio
async def test_completed_is_deferred_without_writes() -> None:
    settings = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
    with pytest.raises(ValueError, match="COMPLETED OUTCOME DEMO DEFERRED"):
        await prepare_human_demo.PrepareHumanDemo(settings).run("completed")
