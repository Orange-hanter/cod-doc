"""ASI-052 (RFC 37 §16.3, §22.3): что `base.html` знает об ассистенте.

`assist_ui(slug)` — уровень доступа для кнопки, дока и скрипта на каждой странице
проекта; кэш на слаг с TTL, потому что уровень меняет и другой процесс (MCP
`assist_policy_set`), а запрос к БД на каждый рендер не нужен. `assist_target(...)` —
текущий объект страницы для `<main class="content" data-assist-*>`.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Final

from sqlalchemy.exc import SQLAlchemyError

from cod_doc.api.deps import get_config, try_open_project_db
from cod_doc.services import llm_gateway
from cod_doc.services.assist_service import policy

TTL_SECONDS: Final = 5.0
_clock = time.monotonic


@dataclass(frozen=True, slots=True)
class AssistUi:
    enabled: bool  # access_level != "off"
    level: str  # off | read | draft — действующий: min(проект, узел)
    llm_ready: bool  # LLM настроен на узле


@dataclass(frozen=True, slots=True)
class AssistTarget:
    kind: str = ""  # '' → объекта нет
    ref: str = ""
    screen: str = ""  # имя экрана для линзы project
    title: str = ""  # подпись чипа предмета


_OFF: Final = AssistUi(enabled=False, level="off", llm_ready=False)
_CACHE: dict[str, tuple[AssistUi, float]] = {}


def _load(slug: str) -> AssistUi:
    cfg = get_config()
    with try_open_project_db(slug) as (session, pid):
        if session is None or pid is None:
            return _OFF
        try:
            level = policy.policy_get(session, pid, cfg=cfg).effective_level
        except SQLAlchemyError:  # схема старше 0060: страница не падает из-за ассистента
            return _OFF
    value = level.value if level is not None else "off"
    return AssistUi(value != "off", value, llm_gateway.is_available(cfg))


def assist_ui(slug: str) -> AssistUi:
    """Jinja-глобал: уровень ассистента проекта; кэш на слаг, ``TTL_SECONDS``."""
    now = _clock()
    hit = _CACHE.get(slug)
    if hit is not None and now - hit[1] < TTL_SECONDS:
        return hit[0]
    value = _load(slug)
    _CACHE[slug] = (value, now)
    return value


def assist_ui_invalidate(slug: str) -> None:
    """Сбросить кэш слага; зовёт маршрут настроек после ``policy_set``."""
    _CACHE.pop(slug, None)


def assist_target(
    kind: str = "", ref: str = "", *, screen: str = "", title: str = ""
) -> AssistTarget:
    return AssistTarget(kind, ref, screen, title)
