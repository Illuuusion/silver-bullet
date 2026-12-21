"""Separate private operator ASGI app. Never mounted on the user API/router."""

import hashlib
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from string import Template
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.security.utils import get_authorization_scheme_param
from pydantic import Field, SecretStr, field_validator
from starlette.middleware.base import RequestResponseEndpoint

from app.infrastructure.instagram_service_auth import ServiceAuthError, ServiceSettings
from app.infrastructure.instagram_service_operator import InstagramServiceOperator

PREFIX = "/operator/instagram-service"
COOKIE = "sb_service_operator_browser"
TEMPLATE_DIR = Path(__file__).with_name("operator_templates")

LABELS = {
    "active": "Подключено",
    "expiring_soon": "Скоро истекает",
    "reconnect_required": "Требует повторной авторизации",
    "access_revoked": "Доступ отозван",
    "token_expired": "Срок токена истёк",
    "not_connected": "Не подключено",
}
RESULTS = {
    "connected": "Служебное подключение сохранено в зашифрованном vault.",
    "checked": "Проверка подключения завершена.",
    "disconnected": "Служебное подключение отключено.",
    "invalid_state": (
        "Callback отклонён: state истёк, уже использован или принадлежит другому браузеру."
    ),
    "consent_denied": "Владелец отменил авторизацию. Для повтора начните новый вход.",
    "wrong_app_id": "Meta вернула токен другого приложения. Подключение заблокировано.",
    "resource_mismatch": "Не подтверждена связь ожидаемой Page и Instagram Business Account.",
    "permissions_denied": "Не предоставлены необходимые разрешения. Требуется новый вход.",
    "reconnect_required": "Токен недействителен или истёк. Требуется новый вход.",
    "token_expired": "Срок токена или доступа к данным истёк. Требуется новый вход.",
    "access_revoked": "Meta подтвердила отзыв доступа. Служебный токен удалён.",
    "vault_unavailable": "Не удалось прочитать токен из vault. Проверьте vault и ключ шифрования.",
    "transport_error": "Meta временно недоступна. Автоматического повтора нет.",
    "meta_rate_limit": (
        "Meta ограничила частоту запросов. Токен сохранён, автоматического повтора нет."
    ),
    "meta_unavailable": "Временный отказ Meta. Токен сохранён, автоматического повтора нет.",
    "meta_rejected": "Meta отклонила запрос.",
    "invalid_response": "Meta вернула неподтверждённый ответ.",
    "long_lived_token_required": "Не получен действующий долгосрочный токен.",
    "operation_in_progress": "Другая служебная операция уже выполняется.",
    "disabled": "Подключение не начато: сервер заблокировал OAuth. Причины указаны ниже.",
    "operator_browser_required": "Тестовый OAuth доступен только в защищённой консоли оператора.",
    "public_content_disabled": "Доступ к публичным Instagram-данным не одобрен. Сбор запрещён.",
}


def oauth_readiness(config: ServiceSettings, attempted: bool) -> str:
    requirements = [
        (
            config.enabled,
            "SB_IG_SERVICE_ENABLED=false",
            "Служебный OAuth не включён в окружении receiver.",
        ),
        (
            config.owner_approved,
            "SB_IG_SERVICE_OWNER_APPROVED=false",
            "Нет отдельного разрешения владельца на реальный OAuth и обмен токенов.",
        ),
        (
            bool(config.app_id),
            "SB_IG_SERVICE_APP_ID / PAGE_ID / IG_USER_ID отсутствуют",
            "Укажите идентификаторы приложения, страницы и Instagram-аккаунта receiver.",
        ),
        (
            bool(config.app_secret),
            "SB_IG_SERVICE_APP_SECRET отсутствует",
            "App Secret не загружен в процесс receiver.",
        ),
    ]
    if not config.policy_approved:
        requirements.extend(
            [
                (
                    config.owner_test_enabled,
                    "SB_IG_SERVICE_OWNER_TEST_ENABLED=false",
                    "Режим тестового подключения владельца не включён.",
                ),
                (
                    config.meta_app_role_confirmed,
                    "SB_IG_SERVICE_META_APP_ROLE_CONFIRMED=false",
                    "Не подтверждена роль владельца в этом Meta App.",
                ),
                (
                    config.meta_development_access_confirmed,
                    "SB_IG_SERVICE_META_DEVELOPMENT_ACCESS_CONFIRMED=false",
                    "Не подтверждены разрешённый режим разработки Meta и уровень доступа.",
                ),
                (
                    config.owner_test_terms_approved,
                    "SB_IG_SERVICE_OWNER_TEST_TERMS_APPROVED=false",
                    "Не подтверждены применимые условия Meta для owner-only OAuth "
                    "и хранения служебного токена. Это не разрешение публичного сбора.",
                ),
            ]
        )
    missing = [(flag, reason) for ready, flag, reason in requirements if not ready]
    if not missing:
        return (
            '<section id="oauth-readiness" class="oauth-readiness ready" '
            'aria-labelledby="oauth-readiness-title">'
            '<h3 id="oauth-readiness-title">Конфигурация OAuth готова</h3>'
            "<p>Кнопка откроет Facebook Login. Возвращайтесь в этот же браузер. "
            "Подключение и сохранение токена не разрешают сбор публичных публикаций.</p></section>"
        )
    title = "Подключение не начато" if attempted else "OAuth пока заблокирован"
    return (
        '<section id="oauth-readiness" class="oauth-readiness blocked'
        + (' attempted" role="alert"' if attempted else '"')
        + ' aria-labelledby="oauth-readiness-title"><h3 id="oauth-readiness-title">'
        + title
        + "</h3><ul>"
        + "".join(
            "<li><code>" + escape(flag) + "</code><br>" + escape(reason) + "</li>"
            for flag, reason in missing
        )
        + "</ul><p>App Secret: "
        + ("загружен в receiver." if config.app_secret else "не загружен в receiver.")
        + " При этой блокировке Facebook не открывается, обмен токенов не выполняется. "
        "После отдельного разрешения оператор обновляет deployment и перезапускает receiver. "
        "Сбор каталога и расписание требуют отдельного разрешения.</p></section>"
    )


def render_dashboard(
    status: dict[str, Any], csrf: str, result: str, config: ServiceSettings
) -> str:
    values = {key: escape(str(value or "—")) for key, value in status.items()}
    permissions = status["permissions"]
    values.update(
        {
            "csrf": escape(csrf),
            "prefix": PREFIX,
            "label": LABELS.get(status["state"], LABELS["not_connected"]),
            "message": RESULTS.get(
                result or str(status.get("reason") or ""),
                "Страница читает сохранённое состояние. "
                "Проверка Meta запускается только кнопкой оператора.",
            ),
            "schedule_label": "Включено" if config.schedule_enabled else "Выключено",
            "connection_label": (
                "Подключено"
                if status["state"] in {"active", "expiring_soon"}
                else "Не подключено"
                if status["state"] == "not_connected"
                else "Требуется повторный вход"
            ),
            "test_oauth_label": (
                "Разрешён" if config.owner_test_allowed and config.app_secret else "Заблокирован"
            ),
            "public_data_label": "Одобрен" if config.policy_approved else "Не одобрен",
            "automatic_collection_label": (
                "Включён" if config.collection_allowed and config.schedule_enabled else "Выключен"
            ),
            "oauth_readiness_html": oauth_readiness(config, result == "disabled"),
            "permissions_html": "".join(
                '<li><span class="permission-mark">'
                + ("✓" if scope in permissions else "○")
                + "</span>"
                + escape(scope)
                + "</li>"
                for scope in status["required_permissions"]
            ),
        }
    )
    return Template(TEMPLATE_DIR.joinpath("instagram_service.html").read_text()).substitute(values)


class OperatorSettings(ServiceSettings):
    operator_password: SecretStr = Field(min_length=32)
    operator_expires_at: datetime

    @field_validator("operator_expires_at")
    @classmethod
    def timezone_required(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("Operator credential deadline requires timezone")
        return value


def create_operator_app(
    config: OperatorSettings,
    operator: InstagramServiceOperator,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> FastAPI:
    if urlsplit(config.redirect_uri).path != PREFIX + "/callback":
        raise ValueError("Use the exact operator callback path")
    origin = config.redirect_uri.removesuffix(PREFIX + "/callback")
    expected_host = urlsplit(origin).netloc
    credential = config.operator_password.get_secret_value()
    # A rotated operator credential invalidates outstanding browser bindings and states.
    principal = hashlib.sha256(credential.encode()).hexdigest()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def boundary(request: Request, call_next: RequestResponseEndpoint) -> Response:
        import base64
        import binascii

        try:
            if request.headers.get("host") != expected_host or request.url.scheme != "https":
                raise HTTPException(403, "operator_origin_required")
            scheme, encoded = get_authorization_scheme_param(request.headers.get("authorization"))
            try:
                supplied = base64.b64decode(encoded, validate=True).decode()
            except (ValueError, UnicodeDecodeError, binascii.Error):
                supplied = ""
            if (
                scheme.lower() != "basic"
                or not secrets.compare_digest(
                    supplied.encode(), ("operator:" + credential).encode()
                )
                or clock() >= config.operator_expires_at
            ):
                raise HTTPException(
                    401,
                    "operator_required",
                    headers={"WWW-Authenticate": 'Basic realm="Silver Bullet operator"'},
                )
            if request.method == "POST" and request.headers.get("origin") != origin:
                raise HTTPException(403, "csrf_rejected")
            if (
                request.headers.get("sec-fetch-site") == "cross-site"
                and request.url.path != PREFIX + "/callback"
            ):
                # Facebook -> callback -> console remains a cross-site redirect chain.
                # Permit only the final read in the already-bound operator browser.
                if request.method != "GET" or request.url.path != PREFIX:
                    raise HTTPException(403, "csrf_rejected")
                await browser(request)
            if len(request.scope.get("query_string", b"")) > 4096:
                raise HTTPException(400, "invalid_request")
            # Bound before parsing: no multipart dependency, no unbounded OAuth payloads.
            if request.method == "POST":
                body = bytearray()
                async for chunk in request.stream():
                    body.extend(chunk)
                    if len(body) > 4096:
                        raise HTTPException(413, "invalid_request")
                request.state.form_body = bytes(body)
            response = await call_next(request)
        except HTTPException as error:
            response = JSONResponse(
                {"detail": error.detail}, error.status_code, headers=error.headers
            )
        response.headers.update(
            {
                "Cache-Control": "private, no-store",
                "Pragma": "no-cache",
                "Referrer-Policy": (
                    "no-referrer" if request.url.path == PREFIX + "/callback" else "same-origin"
                ),
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'self'; "
                    "form-action 'self' https://www.facebook.com; "
                    "frame-ancestors 'none'; base-uri 'none'"
                ),
            }
        )
        return response

    @app.exception_handler(ServiceAuthError)
    async def service_error(_request: Request, error: ServiceAuthError) -> Response:
        # Closed codes only, no raw provider errors or query reflection.
        return RedirectResponse(PREFIX + "?result=" + str(error), status_code=303)

    async def browser(request: Request) -> str:
        value = request.cookies.get(COOKIE, "")
        if len(value) != 43:
            raise HTTPException(403, "browser_binding_required")
        binding = hashlib.sha256((principal + value).encode()).hexdigest()
        saved = await operator.store.cached("service-browser:" + binding, clock())
        if saved != {"principal": principal}:
            raise HTTPException(403, "browser_binding_expired")
        return binding

    async def csrf(request: Request) -> str:
        if (
            request.query_params
            or request.headers.get("content-type", "").split(";")[0]
            != "application/x-www-form-urlencoded"
        ):
            raise HTTPException(400, "invalid_request")
        try:
            fields = parse_qs(request.state.form_body.decode(), strict_parsing=True)
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(400, "invalid_request") from None
        if (
            set(fields) != {"csrf"}
            or len(fields["csrf"]) != 1
            or not secrets.compare_digest(
                fields["csrf"][0].encode(), request.cookies.get(COOKIE, "").encode()
            )
        ):
            raise HTTPException(403, "csrf_rejected")
        return await browser(request)

    @app.get(PREFIX, response_class=HTMLResponse)
    async def dashboard(request: Request) -> Response:
        value = request.cookies.get(COOKIE, "")
        try:
            await browser(request)
        except HTTPException:
            value = secrets.token_urlsafe(32)
            binding = hashlib.sha256((principal + value).encode()).hexdigest()
            await operator.store.cache(
                "service-browser:" + binding,
                {"principal": principal},
                min(clock() + timedelta(minutes=30), config.operator_expires_at),
            )
        status = await operator.status(clock())
        response = HTMLResponse(
            render_dashboard(status, value, request.query_params.get("result", ""), config)
        )
        response.set_cookie(
            COOKIE, value, max_age=1800, secure=True, httponly=True, samesite="lax", path=PREFIX
        )
        return response

    @app.get(PREFIX + "/style.css")
    async def stylesheet() -> Response:
        return Response(
            Path(__file__)
            .with_name("operator_templates")
            .joinpath("instagram_service.css")
            .read_text(),
            media_type="text/css",
        )

    @app.get(PREFIX + "/status")
    async def status() -> dict[str, Any]:
        return await operator.status(clock())

    @app.post(PREFIX + "/start")
    async def start(request: Request) -> Response:
        binding = await csrf(request)
        return RedirectResponse(await operator.start(clock(), binding), status_code=303)

    @app.get(PREFIX + "/callback")
    async def callback(request: Request) -> Response:
        import re

        binding = await browser(request)
        params = request.query_params
        keys = set(params)
        denied = {"state", "error"}.issubset(keys) and keys.issubset(
            {"state", "error", "error_reason", "error_description", "error_code"}
        )
        if len(params) != len(params.multi_items()) or (keys != {"state", "code"} and not denied):
            raise HTTPException(400, "invalid_callback")
        state, code = params.get("state", ""), params.get("code")
        if re.fullmatch(r"[A-Za-z0-9_-]{43}", state) is None or (
            code is not None and re.fullmatch(r"[A-Za-z0-9_.~-]{1,2048}", code) is None
        ):
            raise HTTPException(400, "invalid_callback")
        await operator.callback(state, SecretStr(code) if code else None, clock(), binding)
        return RedirectResponse(PREFIX + "?" + urlencode({"result": "connected"}), status_code=303)

    @app.post(PREFIX + "/check")
    async def check(request: Request) -> Response:
        await csrf(request)
        await operator.check(clock())
        return RedirectResponse(PREFIX + "?result=checked", status_code=303)

    @app.post(PREFIX + "/disconnect")
    async def disconnect(request: Request) -> Response:
        await csrf(request)
        await operator.disconnect(clock())
        return RedirectResponse(PREFIX + "?result=disconnected", status_code=303)

    _ = (boundary, service_error, dashboard, stylesheet, status, start, callback, check, disconnect)
    return app
