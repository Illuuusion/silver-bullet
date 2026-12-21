import io
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest

from app.config import Settings
from app.dev import tunnel, tunnel_probe_check


@pytest.fixture(autouse=True)
def isolate_ownership(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    original = tunnel.Ownership
    owners: list[tunnel.Ownership] = []

    def ownership() -> tunnel.Ownership:
        owner = original(tmp_path / str(len(owners)))
        owners.append(owner)
        return owner

    monkeypatch.setattr(tunnel, "Ownership", ownership)
    yield
    for owner in owners:
        owner.close()


@pytest.mark.parametrize("host", ["first-fresh", "second-fresh"])
def test_rotating_hostname_runtime_only(host: str) -> None:
    origin = f"https://{host}.trycloudflare.com"
    assert tunnel.extract_origin(f"INF | {origin} |") == origin
    backend, frontend = tunnel.runtime_env(origin, {"APP_PRIVATE": "secret", "PROBE": "true"})
    assert frontend["NEXT_DEV_ALLOWED_ORIGIN"] == origin
    assert frontend["DECISION_API_URL"] == "http://127.0.0.1:8000"
    assert backend["APP_WEB_ORIGIN"] == origin
    assert backend["APP_INSTAGRAM_REDIRECT_URI"] == origin + "/connect/instagram/callback"
    assert backend["APP_SESSION_DEV_COOKIE_ENABLED"] == "false"
    assert backend["APP_DEV_AUTH_BYPASS_ENABLED"] == "true"
    assert backend["APP_PRIVATE"] == "secret"
    assert backend["PROBE"] == "true"


def test_default_instagram_flags_unchanged() -> None:
    base = {"APP_INSTAGRAM_INTEGRATION_MODE": "mock", "APP_INSTAGRAM_AUTH_ENABLED": "true"}
    backend, _ = tunnel.runtime_env("https://dev.example.com", base)
    assert all(backend[key] == value for key, value in base.items())
    assert "APP_INSTAGRAM_EXPERIMENTAL_CONTRACT_PROBE_ENABLED" not in backend


@pytest.mark.parametrize("host", ["first-fresh", "second-fresh"])
def test_probe_flags_override_auth_and_rotating_callback(host: str) -> None:
    origin = f"https://{host}.trycloudflare.com"
    base = {
        "APP_ENVIRONMENT": "production",
        "APP_INSTAGRAM_AUTH_ENABLED": "true",
        "APP_INSTAGRAM_AUTH_SIGNUP_ENABLED": "true",
        "APP_INSTAGRAM_LOGIN_SUBJECT_VERIFIED": "true",
        "APP_INSTAGRAM_CONTRACT_VERIFIED": "true",
        "APP_INSTAGRAM_APP_ID": "private-id",
        "APP_INSTAGRAM_APP_SECRET": "private-secret",
        "APP_INSTAGRAM_AUTHORIZATION_URL": "private-url",
    }
    backend, frontend = tunnel.runtime_env(origin, base, instagram_contract_probe=True)
    assert backend["APP_ENVIRONMENT"] == "development"
    assert backend["APP_INSTAGRAM_INTEGRATION_MODE"] == "real"
    assert backend["APP_INSTAGRAM_EXPERIMENTAL_CONTRACT_PROBE_ENABLED"] == "true"
    for flag in (
        "AUTH_ENABLED",
        "AUTH_SIGNUP_ENABLED",
        "LOGIN_SUBJECT_VERIFIED",
        "CONTRACT_VERIFIED",
    ):
        assert backend["APP_INSTAGRAM_" + flag] == "false"
    assert backend["APP_INSTAGRAM_REDIRECT_URI"] == origin + "/connect/instagram/callback"
    assert backend["APP_WEB_ORIGIN"] == frontend["NEXT_DEV_ALLOWED_ORIGIN"] == origin
    assert backend["APP_SESSION_DEV_COOKIE_ENABLED"] == "false"
    assert backend["APP_DEV_AUTH_BYPASS_ENABLED"] == "true"
    for key in (
        "APP_INSTAGRAM_APP_ID",
        "APP_INSTAGRAM_APP_SECRET",
        "APP_INSTAGRAM_AUTHORIZATION_URL",
    ):
        assert backend[key] == base[key]


def probe_settings() -> Settings:
    callback = "https://dev.example.com/connect/instagram/callback"
    values: dict[str, Any] = dict(
        _env_file=None,
        environment="development",
        web_origin="https://dev.example.com",
        instagram_redirect_uri=callback,
        instagram_integration_mode="real",
        instagram_experimental_contract_probe_enabled=True,
        instagram_app_id="synthetic-id",
        instagram_app_secret="synthetic-secret",
        instagram_authorization_url="https://www.instagram.com/oauth/authorize?"
        + urlencode(
            {
                "client_id": "synthetic-id",
                "redirect_uri": callback,
                "response_type": "code",
                "scope": "instagram_business_basic,instagram_business_manage_insights",
            }
        ),
    )
    return Settings(**values)


@pytest.mark.asyncio
async def test_probe_offline_authorization_check() -> None:
    assert await tunnel_probe_check.check(probe_settings()) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        "https://evil.test/?secret=synthetic-secret",
        "https://www.instagram.com/oauth/authorize?",
        "https://www.instagram.com/wrong-path",
    ],
)
async def test_probe_invalid_authorization_configuration(value: str) -> None:
    settings = probe_settings().model_copy(update={"instagram_authorization_url": value})
    assert await tunnel_probe_check.check(settings) == 3


@pytest.mark.parametrize(
    "field", ["instagram_app_id", "instagram_app_secret", "instagram_authorization_url"]
)
def test_probe_missing_private_configuration(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    values: dict[str, Any] = probe_settings().model_dump()
    values[field] = None
    values["_env_file"] = None
    monkeypatch.setattr(tunnel_probe_check, "Settings", lambda: Settings(**values))
    assert tunnel_probe_check.main() == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    ["instagram_auth_enabled", "instagram_auth_signup_enabled", "instagram_identity_probe_enabled"],
)
async def test_probe_checker_rejects_normal_auth(field: str) -> None:
    assert await tunnel_probe_check.check(probe_settings().model_copy(update={field: True})) == 2


@pytest.mark.parametrize(
    "code, message",
    [
        (2, "provider configuration unavailable or invalid"),
        (3, "authorization configuration invalid"),
        (1, "mode not ready"),
    ],
)
def test_probe_configuration_failure_is_sanitized(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], code: int, message: str
) -> None:
    run = Mock(return_value=Mock(returncode=code))
    monkeypatch.setattr(tunnel.subprocess, "run", run)
    with pytest.raises(tunnel.LaunchError, match=message):
        tunnel.verify_probe_configuration({"APP_INSTAGRAM_APP_SECRET": "synthetic-secret"})
    assert run.call_args.kwargs["stdout"] == subprocess.DEVNULL
    assert run.call_args.kwargs["stderr"] == subprocess.DEVNULL
    assert "synthetic-secret" not in capsys.readouterr().out


@pytest.mark.parametrize("probe, auth", [(True, False), (False, False), (True, True)])
def test_probe_application_availability(
    monkeypatch: pytest.MonkeyPatch, probe: bool, auth: bool
) -> None:
    urls: list[str] = []

    def open_url(url: str, **_: object) -> Mock:
        urls.append(url)
        response = Mock(status=200, url=url)
        body = (
            {"enabled": probe}
            if "contract-probe" in url
            else {"enabled": auth, "development_probe": False}
        )
        response.read.return_value = json.dumps(body).encode()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        return response

    monkeypatch.setattr(tunnel.urllib.request, "urlopen", open_url)
    check = Mock()
    monkeypatch.setattr(tunnel, "verify_probe_configuration", check)
    if probe and not auth:
        tunnel.Launcher().verify_probe({})
        check.assert_called_once()
    else:
        with pytest.raises(tunnel.LaunchError, match="mode not ready"):
            tunnel.Launcher().verify_probe({})
        check.assert_not_called()
    assert all(url.endswith("/availability") for url in urls)


@pytest.mark.parametrize("probe_mode", [False, True])
def test_probe_run_verification_and_ready_message(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    probe_mode: bool,
) -> None:
    launcher = tunnel.Launcher()
    origin = "https://fresh.trycloudflare.com"
    events: list[str] = []

    def start(name: str, *_: object) -> None:
        events.append(name)

    def ready(name: str, _: str) -> None:
        events.append(name + "-ready")

    def config(_: object) -> None:
        events.append("config")

    def verified(_: object) -> None:
        events.append("verified")

    monkeypatch.setattr(tunnel, "preflight", lambda: None)
    monkeypatch.setattr(launcher, "start", start)
    monkeypatch.setattr(launcher, "wait_http", ready)
    monkeypatch.setattr(tunnel, "verify_probe_configuration", config)
    monkeypatch.setattr(tunnel, "prepare_probe_configuration", Mock())
    monkeypatch.setattr(launcher, "verify_probe", verified)
    monkeypatch.setattr(launcher, "check_children", Mock(side_effect=[None, KeyboardInterrupt]))
    with pytest.raises(KeyboardInterrupt):
        launcher.run(origin, instagram_contract_probe=probe_mode)
    assert events == (["config"] if probe_mode else []) + [
        "backend",
        "frontend",
        "backend-ready",
        "frontend-ready",
        "public-ready",
    ] + (["verified"] if probe_mode else [])
    output = capsys.readouterr().out
    assert ("Instagram contract probe mode is ready" in output) == probe_mode
    assert ("Open the Public URL and click:\nRun Instagram contract probe" in output) == probe_mode
    assert f"Public URL:\n{origin}" in output
    assert f"Meta callback:\n{origin}/connect/instagram/callback" in output


def test_probe_failure_never_prints_ready(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    launcher = tunnel.Launcher()
    monkeypatch.setattr(tunnel, "preflight", lambda: None)
    monkeypatch.setattr(tunnel, "verify_probe_configuration", Mock())
    monkeypatch.setattr(tunnel, "prepare_probe_configuration", Mock())
    monkeypatch.setattr(launcher, "start", Mock())
    monkeypatch.setattr(launcher, "wait_http", Mock())
    monkeypatch.setattr(
        launcher, "verify_probe", Mock(side_effect=tunnel.LaunchError("mode not ready"))
    )
    with pytest.raises(tunnel.LaunchError, match="mode not ready"):
        launcher.run("https://dev.example.com", instagram_contract_probe=True)
    assert "is ready" not in capsys.readouterr().out


def test_probe_consecutive_runs_reconstruct_stale_settings_only_for_backend(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    source = probe_settings().model_dump()
    old_callback = "https://old-host.trycloudflare.com/connect/instagram/callback"
    source["instagram_authorization_url"] = (
        "https://www.instagram.com/oauth/authorize?"
        + urlencode(
            {
                "client_id": source["instagram_app_id"],
                "redirect_uri": old_callback,
                "response_type": "code",
                "scope": "instagram_business_basic,instagram_business_manage_insights",
                "state": "private-configured-state",
                "enable_fb_login": "1",
                "force_authentication": "1",
                "auth_type": "rerequest",
            }
        )
    )
    persisted = tmp_path / "settings-source.json"
    persisted.write_text(json.dumps(source, default=str))
    original = persisted.read_bytes()
    original_source = dict(source)
    loads: list[dict[str, Any]] = []

    def load_settings(**overrides: Any) -> Settings:
        loads.append(overrides)
        values: dict[str, Any] = source | overrides
        values["_env_file"] = None
        return Settings(**values)

    monkeypatch.setattr(tunnel_probe_check, "Settings", load_settings)
    monkeypatch.setattr(tunnel, "preflight", lambda: None)
    monkeypatch.setattr(tunnel, "verify_probe_configuration", Mock())
    base = {"PATH": os.environ.get("PATH", "")}
    monkeypatch.setattr(tunnel.os, "environ", base)
    for host in ("new-host", "next-host"):
        launcher = tunnel.Launcher()
        origin = f"https://{host}.trycloudflare.com"
        children: dict[str, dict[str, str]] = {}

        def start(
            name: str,
            _command: object,
            _cwd: object,
            env: Any,
            captured: dict[str, dict[str, str]] = children,
        ) -> None:
            captured[name] = dict(env)

        monkeypatch.setattr(launcher, "start", start)
        monkeypatch.setattr(launcher, "wait_origin", Mock(return_value=origin))
        monkeypatch.setattr(launcher, "wait_http", Mock())
        monkeypatch.setattr(launcher, "verify_probe", Mock())
        monkeypatch.setattr(launcher, "check_children", Mock(side_effect=[None, KeyboardInterrupt]))
        with pytest.raises(KeyboardInterrupt):
            launcher.run(instagram_contract_probe=True)
        runtime = children["backend"]["APP_INSTAGRAM_AUTHORIZATION_URL"]
        parts = urlsplit(runtime)
        assert (parts.scheme, parts.netloc, parts.path) == (
            "https",
            "www.instagram.com",
            "/oauth/authorize",
        )
        assert dict(parse_qsl(parts.query)) == {
            "client_id": source["instagram_app_id"],
            "redirect_uri": origin + "/connect/instagram/callback",
            "response_type": "code",
            "scope": "instagram_business_basic,instagram_business_manage_insights",
        }
        for child in ("tunnel", "frontend"):
            assert "APP_INSTAGRAM_AUTHORIZATION_URL" not in children[child]
        assert source == original_source
        assert persisted.read_bytes() == original
        assert base == {"PATH": base["PATH"]}
        output = capsys.readouterr()
        assert "Instagram contract probe mode is ready" in output.out
        for private in (
            "synthetic-id",
            "synthetic-secret",
            "private-configured-state",
            source["instagram_authorization_url"],
            runtime,
        ):
            assert private not in output.out + output.err
    assert len(loads) == 2


@pytest.mark.parametrize(
    "change",
    [
        "host",
        "path",
        "duplicate",
        "client",
        "scope",
        "pkce",
        "force_reauth",
        "callback",
    ],
)
def test_probe_reconstruction_does_not_repair_invalid_contract(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], change: str
) -> None:
    source = probe_settings().model_dump()
    url = source["instagram_authorization_url"]
    changes = {
        "host": url.replace("www.instagram.com", "evil.test"),
        "path": url.replace("/oauth/authorize?", "/wrong?"),
        "duplicate": url + "&client_id=synthetic-id",
        "client": url.replace("synthetic-id", "wrong-private-id"),
        "scope": url + "%2Cextra_scope",
        "pkce": url + "&code_challenge=private-challenge",
        "force_reauth": url + "&force_reauth=true",
        "callback": url.replace("https%3A%2F%2Fdev.example.com", "http%3A%2F%2Fdev.example.com"),
    }
    source["instagram_authorization_url"] = changes[change]

    def load_settings(**overrides: Any) -> Settings:
        values: dict[str, Any] = source | overrides
        values["_env_file"] = None
        return Settings(**values)

    monkeypatch.setattr(tunnel_probe_check, "Settings", load_settings)
    backend, _ = tunnel.runtime_env(
        "https://new-host.trycloudflare.com", {}, instagram_contract_probe=True
    )
    original = dict(backend)
    with pytest.raises(tunnel.LaunchError, match="configuration unavailable or invalid"):
        tunnel.prepare_probe_configuration(backend)
    assert backend == original
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "value",
    [
        "http://a.trycloudflare.com",
        "https://a.trycloudflare.com/path",
        "https://a.trycloudflare.com?code=secret",
        "https://a.trycloudflare.com#secret",
        "https://a.trycloudflare.com.evil.test",
        "https://user@a.trycloudflare.com",
        "https://a.trycloudflare.com:443",
        "https://-a.trycloudflare.com",
        "https://a.trycloudflare.com https://b.trycloudflare.com",
    ],
)
def test_malformed_tunnel_output(value: str) -> None:
    with pytest.raises(tunnel.LaunchError):
        tunnel.extract_origin(value)


def test_no_tunnel_url() -> None:
    assert tunnel.extract_origin("Starting connection; no hostname yet") is None


@pytest.mark.parametrize("stable", [None, "https://dev.example.com"])
def test_start_order_and_stable_mode(monkeypatch: pytest.MonkeyPatch, stable: str | None) -> None:
    monkeypatch.setattr(tunnel, "preflight", lambda: None)
    launcher = tunnel.Launcher()
    starts: list[str] = []
    readiness: list[str] = []

    def start(name: str, *_: object) -> None:
        starts.append(name)

    def ready(name: str, _: str) -> None:
        readiness.append(name)

    monkeypatch.setattr(launcher, "start", start)
    monkeypatch.setattr(launcher, "wait_origin", lambda: "https://fresh.trycloudflare.com")
    monkeypatch.setattr(launcher, "wait_http", ready)
    monkeypatch.setattr(launcher, "check_children", Mock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        launcher.run(stable)
    assert starts == (["tunnel"] if stable is None else []) + ["backend", "frontend"]
    assert readiness == ["backend", "frontend", "public"]


def test_repository_layout() -> None:
    assert (tunnel.ROOT / "Makefile").is_file()
    assert (tunnel.ROOT / "backend/src/app/main.py").is_file()
    assert (tunnel.ROOT / "apps/web/package.json").is_file()


def test_readiness_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tunnel.urllib.request, "urlopen", Mock(side_effect=OSError))
    with pytest.raises(tunnel.LaunchError, match="backend HTTP readiness timed out"):
        tunnel.Launcher(0.01).wait_http("backend", "http://127.0.0.1:8000/health")


def test_origin_timeout() -> None:
    with pytest.raises(tunnel.LaunchError, match="Tunnel URL discovery timed out"):
        tunnel.Launcher(0.01).wait_origin()


def test_child_failure() -> None:
    child = Mock()
    child.poll.return_value = 3
    child.returncode = 3
    launcher = tunnel.Launcher()
    launcher.children.append(("backend", child))
    with pytest.raises(tunnel.LaunchError, match="backend exited"):
        launcher.check_children()


def test_no_secret_output(capsys: pytest.CaptureFixture[str]) -> None:
    launcher = tunnel.Launcher()
    child = Mock(
        stdout=io.StringIO(
            "PRIVATE_KEY=very-secret\nhttps://provider.test/callback?code=oauth-secret\n"
        )
    )
    launcher.read_output("backend", child)
    assert "secret" not in capsys.readouterr().out


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_signal_and_failure_cleanup(sig: signal.Signals, tmp_path: Path) -> None:
    # Exercise the real entrypoint with an owned descendant, without services/dotenv.
    marker = tmp_path / "pid"
    code = """
import os, signal, sys, time
from pathlib import Path
from app.dev import tunnel
marker = Path(sys.argv[1])
sys.argv = ["launcher"]

def run(self, *args, **kwargs):
    self.ownership.directory = marker.parent / "runtime"
    self.start("backend", [sys.executable, "-c",
        "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"],
        Path.cwd(), os.environ)
    marker.write_text(str(self.children[0][1].pid))
    while True:
        self.check_children()
        time.sleep(.1)
tunnel.Launcher.run = run
raise SystemExit(tunnel.main())
"""
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(marker)],
        env=dict(os.environ, PYTHONPATH="src"),
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.exists()
        owned_pid = int(marker.read_text())
        child.send_signal(sig)
        output, errors = child.communicate(timeout=15)
        assert child.returncode == 0, errors
        assert b"stopped" in output
        with pytest.raises(ProcessLookupError):
            os.killpg(owned_pid, 0)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_entrypoint_failure_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["launcher"])
    monkeypatch.setattr(
        tunnel.Launcher, "run", Mock(side_effect=tunnel.LaunchError("frontend failed"))
    )
    cleanup = Mock()
    monkeypatch.setattr(tunnel.Launcher, "cleanup", cleanup)
    assert tunnel.main() == 1
    cleanup.assert_called_once()


def test_preflight_port_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tunnel.shutil, "which", Mock(return_value="/bin/tool"))
    listener = Mock()
    listener.__enter__ = Mock(return_value=listener)
    listener.__exit__ = Mock(return_value=False)
    listener.bind.side_effect = OSError
    monkeypatch.setattr(tunnel.socket, "socket", lambda: listener)
    with pytest.raises(tunnel.LaunchError, match="Port 8000 is occupied"):
        tunnel.preflight()


def test_spawn_signal_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = tunnel.Launcher()
    original = subprocess.Popen

    def spawn(*args: object, **kwargs: object) -> subprocess.Popen[str]:
        # Simulate signal delivery after OS spawn, before Launcher records the child.
        child = original(*args, **kwargs)  # type: ignore[arg-type]
        launcher.stop_requested = True
        return child

    monkeypatch.setattr(tunnel.subprocess, "Popen", spawn)
    try:
        with pytest.raises(KeyboardInterrupt):
            launcher.start(
                "backend",
                [sys.executable, "-c", "import time; time.sleep(60)"],
                Path.cwd(),
                os.environ,
            )
        assert len(launcher.children) == 1
    finally:
        launcher.cleanup()
    assert launcher.children[0][1].poll() is not None


def test_real_start_failure_cleanup() -> None:
    launcher = tunnel.Launcher()
    try:
        launcher.start(
            "tunnel", [sys.executable, "-c", "import time; time.sleep(60)"], Path.cwd(), os.environ
        )
        launcher.start("frontend", ["/nonexistent-silverbullet-executable"], Path.cwd(), os.environ)
        launcher.children[-1][1].wait(timeout=5)
        with pytest.raises(tunnel.LaunchError, match="frontend exited"):
            launcher.check_children()
    finally:
        launcher.cleanup()
    with pytest.raises(ProcessLookupError):
        os.killpg(launcher.children[0][1].pid, 0)


def test_conflicting_origin_prevents_ready(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    launcher = tunnel.Launcher()
    monkeypatch.setattr(tunnel, "preflight", lambda: None)
    monkeypatch.setattr(launcher, "start", Mock())
    monkeypatch.setattr(launcher, "wait_origin", lambda: "https://first.trycloudflare.com")

    def ready(name: str, _: str) -> None:
        if name == "public":
            launcher.tunnel_error = tunnel.LaunchError("Tunnel emitted conflicting origins.")

    monkeypatch.setattr(launcher, "wait_http", ready)
    with pytest.raises(tunnel.LaunchError, match="conflicting"):
        launcher.run()
    assert "environment is ready" not in capsys.readouterr().out


def test_grandchild_cleanup_after_leader_exit(tmp_path: Path) -> None:
    marker = tmp_path / "grandchild-pid"
    code = (
        "import subprocess,sys; from pathlib import Path; "
        "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
        "Path(sys.argv[1]).write_text(str(p.pid))"
    )
    launcher = tunnel.Launcher()
    try:
        launcher.start("backend", [sys.executable, "-c", code, str(marker)], Path.cwd(), os.environ)
        launcher.children[0][1].wait(timeout=5)
        assert marker.exists()
        launcher.cleanup()
        # The detached grandchild inherits the dedicated process group.
        with pytest.raises(ProcessLookupError):
            os.killpg(launcher.children[0][1].pid, 0)
    finally:
        launcher.cleanup()
