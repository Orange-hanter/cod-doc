"""ASI-059 (RFC 37 §15.2, §16.1): настройки ассистента проекта — уровень и лимиты.

Routes:
- ``GET  /p/{slug}/settings/assist`` — уровень проекта, потолок узла, действующий уровень,
  лимиты и журнал ``assist.policy_changed``; форма — только роли admin.
- ``POST /p/{slug}/settings/assist`` — ``policy_set`` под ``identity_scope`` → 303 на GET.

Маршрут вне ``/p/{slug}/assist/…``: при уровне ``off`` он открыт, иначе ассистента не
включить обратно. Роль admin проверяет сервис (``authorize(action="policy")``), как у
``assist_policy_set`` на MCP и ``cod-doc ask policy set``; ``web_access`` пускает POST
только writer+.
"""

from __future__ import annotations

from typing import Annotated, Final
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from cod_doc.api.deps import get_config, get_project, get_project_db
from cod_doc.api.web._author import web_author
from cod_doc.api.web.assist_identity import identity_scope
from cod_doc.api.web.assist_ui import SCREEN_ASSIST_SETTINGS, assist_target, assist_ui_invalidate
from cod_doc.api.web.templates_env import templates
from cod_doc.domain.entities import AssistAccessLevel
from cod_doc.services import activity_service, llm_gateway
from cod_doc.services.assist_service import AssistAccessError, policy
from cod_doc.services.request_identity import AccessDeniedError

router = APIRouter()

_URL: Final = "/p/{slug}/settings/assist"
_EVENT: Final = "assist.policy_changed"
_LEVELS: Final = (
    ("off", "Выключен", None),
    ("read", "Только чтение", None),
    ("draft", "Черновики", None),
)
#: Верхняя граница лимита токенов: опечатка в порядке числа не должна снимать лимит.
MAX_TOKENS: Final = 1_000_000_000


def _limit(name: str, raw: str) -> int | None:
    """Поле лимита: пусто — ``None`` (значение узла), иначе целое 1…``MAX_TOKENS``."""
    if not raw.strip():
        return None
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if not 0 < value <= MAX_TOKENS:
        raise ValueError(f"{name}: нужно целое от 1 до {MAX_TOKENS} или пусто")
    return value


def _back(slug: str, key: str, text: str) -> RedirectResponse:
    return RedirectResponse(f"/p/{slug}/settings/assist?{key}={quote(text)}", status_code=303)


@router.get(_URL, response_class=HTMLResponse)
def assist_settings(
    request: Request,
    slug: str,
    db: Annotated[tuple[Session, int], Depends(get_project_db)],
    error: str = "",
    notice: str = "",
) -> HTMLResponse:
    proj = get_project(slug)
    session, pid = db
    cfg = get_config()
    row = policy.policy_get(session, pid, cfg=cfg)
    budget = cfg.assist.budget
    fields: list[tuple[str, str, int | None, int | str]] = [
        ("tokens_per_turn", "Токенов на ход", row.tokens_per_turn, budget.tokens_per_turn),
        ("tokens_per_day", "Токенов в сутки на проект", row.tokens_per_day, budget.tokens_per_day),
        (
            "tokens_per_member_day",
            "Токенов в сутки на участника",
            row.tokens_per_member_day,
            f"{budget.tokens_per_member_day} (reader/responder — "
            f"{budget.tokens_per_member_day_weak})",
        ),
    ]
    ctx = {
        "project": {"name": proj.entry.name},
        "level": row.access_level.value,
        "node_level": cfg.assist.max_access_level,
        "effective": (row.effective_level or AssistAccessLevel.READ).value,
        "levels": _LEVELS,
        "fields": fields,
        "max_tokens": MAX_TOKENS,
        "llm_ready": llm_gateway.is_available(cfg),
        "events": activity_service.list_events(session, pid, kind=_EVENT, limit=10)["items"],
        "error": error,
        "notice": notice,
        "assist_target": assist_target(screen=SCREEN_ASSIST_SETTINGS),
    }
    return templates.TemplateResponse(request, "project/assist_settings.html", ctx)


@router.post(_URL)
def assist_settings_save(
    request: Request,
    slug: str,
    db: Annotated[tuple[Session, int], Depends(get_project_db)],
    access_level: Annotated[str, Form()] = "",
    tokens_per_turn: Annotated[str, Form()] = "",
    tokens_per_day: Annotated[str, Form()] = "",
    tokens_per_member_day: Annotated[str, Form()] = "",
) -> RedirectResponse:
    session, pid = db
    try:
        level = AssistAccessLevel(access_level)
        with identity_scope(request, slug):
            policy.policy_set(
                session, pid, caller=policy.caller_from_request(web_author(request)),
                access_level=level,
                tokens_per_turn=_limit("tokens_per_turn", tokens_per_turn),
                tokens_per_day=_limit("tokens_per_day", tokens_per_day),
                tokens_per_member_day=_limit("tokens_per_member_day", tokens_per_member_day),
                cfg=get_config(),
            )  # fmt: skip
        session.commit()
    except (AssistAccessError, AccessDeniedError) as exc:
        session.rollback()
        raise HTTPException(403, f"Нет доступа: {exc}") from exc
    except ValueError as exc:
        session.rollback()
        return _back(slug, "error", str(exc))
    assist_ui_invalidate(slug)  # иначе кнопка в шапке отстаёт до TTL кэша
    if level is AssistAccessLevel.OFF:
        return _back(slug, "notice", "Сохранено: ассистент выключен, активные ходы отменены")
    return _back(slug, "notice", "Сохранено")
