"""
FastAPI REST API для production-режима COD-DOC.
Запуск: uvicorn cod_doc.api.server:app --host 127.0.0.1 --port 8765
(SYM-003: loopback по умолчанию; 0.0.0.0 — только осознанно, COD_DOC_BIND)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from cod_doc import __version__
from cod_doc.api import deps
from cod_doc.api.auth import BearerGate, ForwardedProto, is_web_protected_path
from cod_doc.api.deps import (
    dispose_all_engines,
    set_config,
    start_daemon,
    stop_daemon,
)
from cod_doc.api.legacy_gate import LegacyApiGate, is_legacy_api_path
from cod_doc.api.routes import router as core_router
from cod_doc.api.structure import router as structure_router
from cod_doc.api.sync import router as sync_router
from cod_doc.api.sync.limits import SyncBodyCap
from cod_doc.api.v1.routes import router as v1_router
from cod_doc.api.web import fragments_router, pages_router
from cod_doc.api.web.errors import WebError, _safe_back_url, set_flash_cookie
from cod_doc.api.web.templates_env import STATIC_DIR, templates
from cod_doc.api.web_session import SessionGate, is_web_session_path
from cod_doc.api.webhooks import router as webhook_router
from cod_doc.api.websocket import router as websocket_router
from cod_doc.config import Config
from cod_doc.logging_config import setup_logging
from cod_doc.services import event_bus, event_wiring
from cod_doc.services.assist_service import background
from cod_doc.services.request_identity import AccessDeniedError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

setup_logging()
logger = logging.getLogger("cod_doc.api")
# SVC-007: подписчики событий документов — до первого запроса, который пишет.
event_wiring.install()


#: Период восстановления зависших ходов ассистента (ASI-047). Только старта мало:
#: ход, убитый быстрым рестартом, ещё со свежим heartbeat и иначе заблокировал бы
#: сессию навсегда; так он закрывается не позже ``heartbeat_stale_s`` + период.
ASSIST_RECOVERY_INTERVAL_S = 60.0


async def _recover_assist_turns() -> None:
    """Сбой восстановления не роняет ни старт сервера, ни петлю."""
    try:
        await asyncio.to_thread(deps.recover_assist_turns)
    except Exception:
        logger.exception("Восстановление ходов ассистента не удалось")


async def _recovery_loop() -> None:
    while True:
        await asyncio.sleep(ASSIST_RECOVERY_INTERVAL_S)
        await _recover_assist_turns()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    cfg = Config.load()
    set_config(cfg)
    projects = cfg.list_projects()
    logger.info(f"COD-DOC API запущен. Проектов: {len(projects)}")
    if cfg.is_configured and cfg.agent_enabled:
        started = start_daemon(log_callback=lambda m: logger.info(m))
        if not started:
            logger.warning("Daemon не запущен (agent_enabled=False или нет api_key)")
    else:
        logger.info("Автономный агент отключён (agent_enabled=False)")
    await _recover_assist_turns()
    recovery = asyncio.create_task(_recovery_loop())
    yield
    recovery.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await recovery
    await background.shutdown()  # отменённый ход останется running — его закроет восстановление
    stop_daemon()
    dispose_all_engines()
    event_bus.dispose()  # STB-022: clear WebSocket subscriber registry on shutdown


app = FastAPI(
    title="COD-DOC API",
    description="Context Orchestrator for Documentation — REST API",
    # Один источник версии на весь проект — `cod_doc.__version__` из метаданных
    # дистрибутива. Литерал здесь жил своей жизнью: его забывали двигать, и
    # `/docs` обещал версию, к коду отношения не имеющую.
    version=__version__,
    lifespan=lifespan,
)

# DEBT-108: остальной /api/* — Bearer или кукисессия; наборы путей двух гейтов не пересекаются.
app.add_middleware(LegacyApiGate, protected=is_legacy_api_path)
# CLO-036: Bearer-гейт на /api/v1 и /api/sync/v1. Без хранилища доступа оба
# гейта пропускают всё (api/auth.py).
app.add_middleware(BearerGate, protected=is_web_protected_path)
# CLO-035: потолок тела /api/sync/v1 снаружи гейта — до разбора JSON и проверки роли.
app.add_middleware(SyncBodyCap)
# 0056: веб-сессия за OIDC-логином (Pocket ID); выключена без COD_DOC_OIDC_ISSUER.
# Снаружи гейтов: до SyncBodyCap и до BearerGate (пути не пересекаются).
app.add_middleware(SessionGate, protected=is_web_session_path)
# WRK-007: снаружи всех — схема запроса от доверенного прокси, до гейтов и страниц.
app.add_middleware(ForwardedProto)

app.include_router(core_router)
app.include_router(v1_router)  # SYM-006C: /api/v1 — под Bearer-гейтом (CLO-036)
app.include_router(sync_router)  # CLO-035: /api/sync/v1 — умный remote, тот же гейт
app.include_router(structure_router)
app.include_router(webhook_router)
app.include_router(websocket_router)
app.include_router(fragments_router)
app.include_router(pages_router)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# Коды, на которые браузер получает страницу с котом вместо голого JSON.
_CAT_PAGE_CODES: frozenset[int] = frozenset({403, 404, 415})
# Машинные поверхности: их клиенты разбирают JSON ``{"detail": ...}``.
_JSON_PREFIXES: tuple[str, ...] = ("/api", "/ws", "/static")


def _wants_html_error(request: Request) -> bool:
    """Навигация браузера, а не API-клиент и не HTMX-подгрузка фрагмента."""
    if request.url.path.startswith(_JSON_PREFIXES):
        return False
    if request.headers.get("HX-Request", "").lower() == "true":
        return False
    return "text/html" in request.headers.get("accept", "")


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException) -> Response:
    """403/404/415 в браузере — страница с котом у двери; остальное — как у FastAPI."""
    if exc.status_code not in _CAT_PAGE_CODES or not _wants_html_error(request):
        return await http_exception_handler(request, exc)
    # Дефолтная фраза статуса («Not Found») ничего не добавляет к заголовку страницы.
    detail: str | None = exc.detail if isinstance(exc.detail, str) else None
    if detail in {"Not Found", "Forbidden", "Unsupported Media Type"}:
        detail = None
    return templates.TemplateResponse(
        request,
        "error_cat.html",
        {"status_code": exc.status_code, "detail": detail},
        status_code=exc.status_code,
        headers=exc.headers,
    )


@app.exception_handler(AccessDeniedError)
async def access_denied_handler(request: Request, exc: AccessDeniedError) -> Response:
    """Отказ сервиса по роли или автору — 403, а не 500 (DEBT-109).

    На ``/api`` тело — как у отказа Bearer-гейта, в браузере — обычная 403-страница.
    """
    if not request.url.path.startswith("/api/"):
        return await http_error_handler(request, StarletteHTTPException(403, str(exc)))
    return JSONResponse(
        {"error": {"code": exc.code, "message": str(exc), "details": {}}}, status_code=403
    )


@app.exception_handler(WebError)
async def web_error_handler(request: Request, exc: WebError) -> Response:
    """Render WebError as alert fragment (HTMX) or cookie-flash + redirect (form)."""
    # Operational visibility: every web-error event lands in the same logger
    # as the rest of the API surface. INFO level — these are user-facing
    # 4xx, not server bugs.
    logger.info(
        "WebError %s %d severity=%s msg=%s",
        request.url.path,
        exc.status_code,
        exc.severity,
        exc.message,
    )
    htmx = request.headers.get("HX-Request", "").lower() == "true"
    if htmx:
        alert_html = templates.get_template("_frag/alert.html").render(
            severity=exc.severity, message=exc.message, oob=True
        )
        # HX-Reswap: none — suppress main-target swap so only the OOB #alerts
        # update lands. The handler that raised this WebError didn't render
        # any meaningful main-target HTML.
        return HTMLResponse(
            alert_html,
            status_code=exc.status_code,
            headers={"HX-Reswap": "none"},
        )
    # DEBT-003: ``Referer`` задаёт клиент — чужой хост в ``Location`` не идёт.
    response = RedirectResponse(url=_safe_back_url(request, "/"), status_code=303)
    set_flash_cookie(response, request, severity=exc.severity, message=exc.message)
    return response
