"""Личность OIDC-сессии для маршрутов ассистента (ASI-046, RFC 37 §15.2).

``SessionGate`` кладёт владельца сессии в ``request.state.web_identity``;
маршрут ассистента исполняет ход внутри :func:`identity_scope`, и сервисные
проверки (``check_write``, ``check_question_answer``, ``check_assist_turn``)
работают так же, как под Bearer-токеном.

Контекстный менеджер в теле обработчика, а не FastAPI-зависимость: генераторная
зависимость и синхронный обработчик исполняются в разных копиях контекста
(threadpool), привязка до обработчика не доехала бы.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

from cod_doc.services import access_service, request_identity

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastapi import Request

__all__ = ["identity_scope", "web_role"]


@contextlib.contextmanager
def identity_scope(request: Request, slug: str) -> Iterator[None]:
    """Привязать личность OIDC-сессии к контексту на время блока.

    Без OIDC (локальный serve) — no-op: путь как у CLI, роль не ограничена.
    Не участник проекта — ``AccessDeniedError`` из ``enter_project``.
    """
    identity = getattr(request.state, "web_identity", None)
    if identity is None:
        yield
        return
    with request_identity.bind(identity):
        request_identity.enter_project(access_service.project_uid_for_slug(slug), slug)
        yield


def web_role(request: Request, slug: str) -> str:
    """Роль владельца сессии в проекте; без OIDC — ``admin`` (локальный оператор).

    Не участник — пустая строка: ``role_at_least`` считает её слабее любой роли.
    """
    identity = getattr(request.state, "web_identity", None)
    if identity is None:
        return request_identity.ROLE_ADMIN
    uid = access_service.project_uid_for_slug(slug)
    return str(identity.roles.get(uid, "")) if uid else ""
