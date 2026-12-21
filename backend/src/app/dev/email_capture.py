"""Explicit loopback-only development entry point; absent from the normal app."""

from html import escape
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse

from app.api.email_auth import capture_sender
from app.config import get_settings


def create_app() -> FastAPI:
    settings = get_settings()
    if (
        settings.environment != "development"
        or settings.mail_adapter != "capture"
        or not settings.session_dev_cookie_enabled
        or urlsplit(settings.web_origin or "").hostname not in ("localhost", "127.0.0.1", "::1")
    ):
        raise RuntimeError("Local capture requires explicit loopback development configuration")
    from app.main import app

    local_app = FastAPI(lifespan=app.router.lifespan_context)

    async def captured_mail(request: Request) -> HTMLResponse:
        port = settings.dev_mail_capture_port
        suffix = "" if port == 80 else f":{port}"
        trusted_hosts = {host + suffix for host in ("localhost", "127.0.0.1", "[::1]")}
        # Inspect only Host, never forwarded host. Reject duplicate/malformed values.
        hosts = request.headers.getlist("host")
        if (
            not request.client
            or request.client.host not in ("127.0.0.1", "::1")
            or len(hosts) != 1
            or hosts[0] not in trusted_hosts
        ):
            raise HTTPException(404)
        links = "".join(
            f'<li><a href="{escape(mail.url, quote=True)}">Open development sign-in link</a></li>'
            for mail in reversed(capture_sender().messages)
        )
        return HTMLResponse(
            "<h1>Development mail capture</h1>"
            "<p>Latest first. Complete in the requesting browser.</p>" + f"<ul>{links}</ul>",
            headers={
                "Cache-Control": "private, no-store",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    "default-src 'none'; base-uri 'none'; frame-ancestors 'none'"
                ),
            },
        )

    local_app.add_api_route("/__dev/mail", captured_mail, include_in_schema=False)
    local_app.mount("/", app)
    return local_app
