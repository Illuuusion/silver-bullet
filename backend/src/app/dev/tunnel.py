"""Local process supervisor. Private configuration stays application-owned."""

import argparse
import atexit
import json
import math
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

from app.dev.tunnel_owner import Ownership, OwnershipError

ROOT = Path(__file__).resolve().parents[4]
URL = re.compile(r"https?://[^\s<>\"']+")


class LaunchError(Exception):
    """Safe, fixed-text operator diagnostics only."""


def validate_origin(value: str, *, quick: bool = False) -> str:
    parsed = urlsplit(value)
    hostname = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or parsed.netloc != hostname
        or parsed.path
        or parsed.query
        or parsed.fragment
        or len(hostname) > 253
        or any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", p)
            for p in hostname.split(".")
        )
        or (quick and not re.fullmatch(r"[a-z0-9-]+\.trycloudflare\.com", hostname))
    ):
        raise LaunchError("Public origin must be one exact HTTPS DNS origin without a path.")
    return value


def extract_origin(line: str) -> str | None:
    candidates = [value for value in URL.findall(line) if "trycloudflare.com" in value]
    if not candidates:
        return None
    if len(candidates) != 1:
        raise LaunchError("Tunnel emitted ambiguous public origins.")
    return validate_origin(candidates[0], quick=True)


def runtime_env(
    origin: str, base: Mapping[str, str], *, instagram_contract_probe: bool = False
) -> tuple[dict[str, str], dict[str, str]]:
    origin = validate_origin(origin)
    backend = dict(
        base,
        APP_ENVIRONMENT="development",
        APP_WEB_ORIGIN=origin,
        APP_INSTAGRAM_REDIRECT_URI=origin + "/connect/instagram/callback",
        APP_SESSION_DEV_COOKIE_ENABLED="false",
        APP_DEV_AUTH_BYPASS_ENABLED="true",
    )
    if instagram_contract_probe:
        backend.update(
            APP_INSTAGRAM_INTEGRATION_MODE="real",
            APP_INSTAGRAM_CONTRACT_VERIFIED="false",
            APP_INSTAGRAM_EXPERIMENTAL_CONTRACT_PROBE_ENABLED="true",
            APP_INSTAGRAM_AUTH_ENABLED="false",
            APP_INSTAGRAM_AUTH_SIGNUP_ENABLED="false",
            APP_INSTAGRAM_LOGIN_SUBJECT_VERIFIED="false",
        )
    frontend = dict(
        base,
        NODE_ENV="development",
        DECISION_API_URL="http://127.0.0.1:8000",
        NEXT_DEV_ALLOWED_ORIGIN=origin,
    )
    return backend, frontend


def verify_probe_configuration(backend: Mapping[str, str]) -> None:
    # Only the application helper loads Settings; never forward its output/errors.
    try:
        result = subprocess.run(
            ["uv", "run", "python", "-m", "app.dev.tunnel_probe_check"],
            cwd=ROOT / "backend",
            env=dict(backend, PYTHONPATH="src"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise LaunchError("Instagram contract probe configuration check failed.") from None
    if result.returncode == 2:
        raise LaunchError(
            "Instagram contract probe provider configuration unavailable or invalid; "
            "check normal application Settings (app ID, app secret, authorization URL)."
        )
    if result.returncode == 3:
        raise LaunchError(
            "Instagram contract probe authorization configuration invalid; "
            "check the configured authorization URL and current Meta callback."
        )
    if result.returncode != 0:
        raise LaunchError("Instagram contract probe configuration check failed; mode not ready.")


def prepare_probe_configuration(backend: dict[str, str]) -> None:
    # Probe-only import: Settings owns private sources, with no dotenv handling here.
    try:
        from app.dev.tunnel_probe_check import runtime_authorization_url

        authorization_url = runtime_authorization_url(backend)
    except Exception:
        raise LaunchError(
            "Instagram contract probe provider configuration unavailable or invalid; "
            "check normal application Settings (app ID, app secret, authorization URL)."
        ) from None
    backend["APP_INSTAGRAM_AUTHORIZATION_URL"] = authorization_url


def log(component: str, message: str) -> None:
    print(f"[{component}] {message}", flush=True)


def preflight() -> None:
    for binary in ("uv", "npm", "cloudflared"):
        if shutil.which(binary) is None:
            raise LaunchError(f"Required binary unavailable: {binary}.")
    for port in (8000, 3000):
        with socket.socket() as listener:
            # Match server bind semantics: TIME_WAIT from the previous run is not a listener.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                listener.bind(("127.0.0.1", port))
            except OSError:
                raise LaunchError(
                    f"Port {port} is occupied. Stop its owner (including stale dev servers) "
                    "and retry; no existing process was killed."
                ) from None
    # Explicit non-secret endpoint overrides; private Settings remain application-owned.
    for name, default_port, request, replies in (
        ("PostgreSQL", 5432, struct.pack("!II", 8, 80877103), (b"S", b"N")),
        ("Redis", 6379, b"*1\r\n$4\r\nPING\r\n", (b"+PONG\r\n",)),
    ):
        prefix = "APP_DEV_" + name.upper()
        try:
            port = int(os.environ.get(prefix + "_PORT", str(default_port)))
            with socket.create_connection(
                (os.environ.get(prefix + "_HOST", "127.0.0.1"), port), timeout=3
            ) as connection:
                connection.sendall(request)
                if connection.recv(64) not in replies:
                    raise OSError
        except (OSError, ValueError):
            raise LaunchError(f"{name} preflight failed; check its local endpoint.") from None


class Launcher:
    def __init__(self, timeout: float = 120) -> None:
        self.timeout = timeout
        self.children: list[tuple[str, subprocess.Popen[str]]] = []
        self.readers: list[threading.Thread] = []
        self.origin: str | None = None
        self.tunnel_error: LaunchError | None = None
        self.stop_requested = False
        self.parent_pid = os.getppid()
        self.ownership = Ownership()

    def start(self, name: str, command: list[str], cwd: Path, env: Mapping[str, str]) -> None:
        self.check_children()
        try:
            child = subprocess.Popen(
                self.ownership.command(command),
                cwd=cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                start_new_session=True,
            )
        except (OSError, OwnershipError):
            raise LaunchError(f"{name} could not start.") from None
        self.children.append((name, child))
        reader = threading.Thread(target=self.read_output, args=(name, child), daemon=True)
        self.readers.append(reader)
        reader.start()
        log(name, "started; raw output suppressed to protect private configuration and auth URLs")
        self.check_children()

    def read_output(self, name: str, child: subprocess.Popen[str]) -> None:
        assert child.stdout is not None
        # Drain bounded chunks, including unterminated lines, without retaining arbitrary logs.
        while line := child.stdout.readline(8192):
            if name == "tunnel":
                try:
                    origin = extract_origin(line)
                    if origin:
                        if self.origin and self.origin != origin:
                            raise LaunchError(
                                "Tunnel changed origin during this run; restart launcher."
                            )
                        self.origin = origin
                except (LaunchError, ValueError):
                    self.tunnel_error = LaunchError(
                        "Tunnel emitted an invalid or conflicting origin."
                    )
        child.stdout.close()

    def check_children(self) -> None:
        # Some IDEs kill uv/the invoking shell without signaling its Python child.
        # Reparenting is loss of this launcher's original lifetime owner.
        if os.getppid() != self.parent_pid:
            self.stop_requested = True
        if self.stop_requested:
            raise KeyboardInterrupt
        if self.tunnel_error:
            raise self.tunnel_error
        for name, child in self.children:
            if child.poll() is not None:
                raise LaunchError(f"{name} exited before shutdown (status {child.returncode}).")

    def wait_origin(self) -> str:
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            self.check_children()
            if self.origin:
                return self.origin
            time.sleep(0.1)
        raise LaunchError("Tunnel URL discovery timed out.")

    def wait_http(self, name: str, url: str) -> None:
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            self.check_children()
            try:
                # Do not accept a redirect as readiness for the requested exact origin.
                with urllib.request.urlopen(
                    url, timeout=min(3, max(0.01, deadline - time.monotonic()))
                ) as response:
                    if response.status == 200 and response.url == url:
                        log("launcher", f"{name} HTTP readiness passed")
                        return
            except (OSError, urllib.error.URLError):
                pass
            time.sleep(0.2)
        raise LaunchError(f"{name} HTTP readiness timed out.")

    def verify_probe(self, backend: Mapping[str, str]) -> None:
        for path, expected in (
            ("instagram-contract-probe", {"enabled": True}),
            ("instagram", {"enabled": False, "development_probe": False}),
        ):
            url = f"http://127.0.0.1:8000/api/v1/auth/{path}/availability"
            try:
                with urllib.request.urlopen(url, timeout=3) as response:
                    if (
                        response.status != 200
                        or response.url != url
                        or json.loads(response.read(4096)) != expected
                    ):
                        raise ValueError
            except (OSError, ValueError, urllib.error.URLError):
                raise LaunchError(
                    "Instagram contract probe availability verification failed; mode not ready."
                ) from None
        verify_probe_configuration(backend)
        log("launcher", "Contract probe available; login/signup disabled; authorization URL valid")

    def run(
        self,
        stable: str | None = None,
        *,
        verify_browser: bool = False,
        instagram_contract_probe: bool = False,
    ) -> None:
        try:
            self.ownership.acquire()
        except OwnershipError as error:
            raise LaunchError(str(error)) from None
        preflight()
        if stable:
            origin = validate_origin(stable)
        else:
            self.start(
                "tunnel",
                ["cloudflared", "tunnel", "--url", "http://127.0.0.1:3000"],
                ROOT,
                os.environ,
            )
            origin = self.wait_origin()
        backend, frontend = runtime_env(
            origin, os.environ, instagram_contract_probe=instagram_contract_probe
        )
        if instagram_contract_probe:
            prepare_probe_configuration(backend)
            verify_probe_configuration(backend)
        self.start(
            "backend",
            [
                "uv",
                "run",
                "uvicorn",
                "app.main:app",
                "--app-dir",
                "src",
                "--host",
                "127.0.0.1",
                "--port",
                "8000",
                "--no-proxy-headers",
                "--no-access-log",
            ],
            ROOT / "backend",
            backend,
        )
        self.start(
            "frontend",
            ["npm", "run", "dev", "--", "--hostname", "127.0.0.1", "--port", "3000"],
            ROOT / "apps/web",
            frontend,
        )
        for name, url in (
            ("backend", "http://127.0.0.1:8000/health"),
            ("frontend", "http://127.0.0.1:3000/"),
            ("public", origin + "/"),
        ):
            self.wait_http(name, url)
        if instagram_contract_probe:
            self.verify_probe(backend)
        if verify_browser:
            self.start(
                "browser",
                ["node", "scripts/dev-tunnel-smoke.mjs", origin],
                ROOT / "apps/web",
                frontend,
            )
            child = self.children[-1][1]
            deadline = time.monotonic() + 100
            while child.poll() is None and time.monotonic() < deadline:
                if self.stop_requested:
                    raise KeyboardInterrupt
                if self.tunnel_error:
                    raise self.tunnel_error
                for name, service in self.children[:-1]:
                    if service.poll() is not None:
                        raise LaunchError(f"{name} exited during browser smoke.")
                time.sleep(0.1)
            if child.poll() != 0:
                raise LaunchError(
                    "Browser smoke failed or timed out; check optional Playwright setup."
                )
            self.children.pop()
            log("launcher", "Public browser smoke passed (hydration, session, dev login, HMR)")
        self.check_children()
        ready_message = (
            "Instagram contract probe mode is ready"
            if instagram_contract_probe
            else "SilverBullet development environment is ready"
        )
        probe_instruction = (
            "Open the Public URL and click:\nRun Instagram contract probe\n\n"
            if instagram_contract_probe
            else ""
        )
        print(
            f"\n{ready_message}\n\n"
            f"Public URL:\n{origin}\n\nMeta callback:\n{origin}/connect/instagram/callback\n\n"
            f"{probe_instruction}"
            "Backend:\nhttp://127.0.0.1:8000\n\nFrontend:\nhttp://127.0.0.1:3000\n\n"
            "Meta Dashboard must match the Meta callback above.\n\nPress Ctrl+C to stop.",
            flush=True,
        )
        while True:
            self.check_children()
            time.sleep(0.2)

    def cleanup(self) -> None:
        # EOF also reaches guardians when this launcher dies without running cleanup.
        for _name, child in reversed(self.children):
            if child.stdin is not None:
                child.stdin.close()
        for name, child in reversed(self.children):
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                # Escalation requires persisted identity, never a bare child PID.
                self.ownership.close()
                child.wait(timeout=3)
            log(name, "stopped")
        self.ownership.close()
        for reader in self.readers:
            reader.join(timeout=1)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--verify-browser", action="store_true")
    parser.add_argument("--instagram-contract-probe", action="store_true")
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("timeout must be finite and positive")
    launcher = Launcher(args.timeout)
    atexit.register(launcher.cleanup)

    def stop(_signum: int, _frame: object) -> None:
        # Do not interrupt Popen before its returned child is registered for cleanup.
        launcher.stop_requested = True

    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        signals.append(signal.SIGHUP)
    previous = {sig: signal.signal(sig, stop) for sig in signals}
    try:
        launcher.run(
            os.environ.get("APP_DEV_PUBLIC_ORIGIN"),
            verify_browser=args.verify_browser,
            instagram_contract_probe=args.instagram_contract_probe,
        )
    except KeyboardInterrupt:
        log("launcher", "shutdown requested")
        return 0
    except (LaunchError, ValueError) as error:
        # ValueError (e.g. malformed URL) must not echo untrusted input.
        log("launcher", str(error) if isinstance(error, LaunchError) else "Invalid public origin.")
        return 1
    finally:
        for sig in previous:
            signal.signal(sig, signal.SIG_IGN)
        try:
            launcher.cleanup()
        finally:
            atexit.unregister(launcher.cleanup)
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
