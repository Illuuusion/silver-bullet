"""Repeated app lifespans own and cancel exactly one mail dispatcher."""

import asyncio

import pytest

from app import main
from app.api import dependencies, email_auth
from app.api.email_auth import capture_sender
from app.config import Settings
from app.identity.email import SignInMail


def test_dispatcher_and_capture_do_not_survive_app_lifespans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        pilot_email_allowlist=["pilot@example.com"],
        token_vault_master_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
    )  # pyright: ignore[reportCallIssue]
    class Dispatcher:
        def __init__(self) -> None:
            self.running = asyncio.Event()

        async def run(self) -> None:
            started.append(self)
            self.running.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.append(self)

    started: list[Dispatcher] = []
    stopped: list[Dispatcher] = []

    async def no_resources() -> None:
        pass

    monkeypatch.setattr(main, "get_settings", lambda: config)
    monkeypatch.setattr(main, "close_database", no_resources)
    monkeypatch.setattr(dependencies, "close_oauth_resources", no_resources)

    async def lifespan() -> None:
        dispatcher = Dispatcher()

        def dispatcher_for_settings(settings: Settings) -> Dispatcher:
            assert settings == config
            return dispatcher

        monkeypatch.setattr(email_auth, "email_dispatcher", dispatcher_for_settings)
        sender = capture_sender()
        assert not sender.messages
        async with main.lifespan(main.app):
            await asyncio.wait_for(dispatcher.running.wait(), timeout=1)
            await sender.send(SignInMail("pilot@example.com", "https://app.test/confirmation"))
            assert len(started) == len(stopped) + 1
        assert started == stopped
        assert not sender.messages
        assert not capture_sender.cache_info().currsize

    # Separate event loops, as used by repeated tests and process app lifespans.
    asyncio.run(lifespan())
    asyncio.run(lifespan())
    assert len(started) == len(stopped) == 2
