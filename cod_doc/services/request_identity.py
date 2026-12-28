"""Кто делает текущий запрос (RFC 29 §3.8, CLO-036).

Bearer-гейт (``api/auth.py``) резолвит токен в :class:`Identity` и привязывает
её к контексту запроса на время его обработки; сервисы читают её отсюда.
Слой services вверх не смотрит, поэтому контейнер живёт здесь, а не в ``api``.

Нет привязки — запрос локальный (CLI, stdio-MCP, loopback без хранилища
доступа): ни одна проверка не срабатывает, поведение — как до гейта.

Две проверки, обе на точках, через которые проходит каждый вызов:

- :func:`enter_project` — вход в проект (MCP ``session_factory``, маршруты
  ``/api/v1/projects/{slug}``): не участник — ``AccessDeniedError`` (SYNC-202).
- :func:`check_write` — запись (``activity_service.emit``, через него проходит
  каждый write-путь, ADO-040): роль ``reader``/``responder`` или чужой
  ``author`` — ``AccessDeniedError``; исключение рушит транзакцию мутации целиком.
- :func:`check_question_answer` — ответ на вопрос (``question_service.resolve``
  / ``add_option``): единственная запись, доступная роли ``reader`` — на вопрос,
  адресованный ему (``owner``), и роли ``responder`` — на любой вопрос проекта.
- :func:`check_assist_turn` — ход ассистента (RFC 37 §15.2): ``responder`` —
  только линза ``question``, ``reader`` — ещё и свой вопрос (``owner``).

Модуль — stdlib: его импортирует ``activity_service``, а тот — почти всё.
"""

from __future__ import annotations

import contextlib
import contextvars
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

__all__ = [
    "ROLES",
    "ROLE_ADMIN",
    "ROLE_READER",
    "ROLE_RESPONDER",
    "ROLE_WRITER",
    "UNNAMED_AUTHORS",
    "AccessDeniedError",
    "Identity",
    "allowed_authors",
    "author_allowed",
    "bind",
    "check_assist_turn",
    "check_author",
    "check_question_answer",
    "check_write",
    "check_write_role",
    "current",
    "current_role",
    "current_tools",
    "enter_project",
    "own_author",
    "owns",
    "role_at_least",
    "set_tools",
    "split_author",
    "suspended",
]

ROLE_READER: Final = "reader"
ROLE_RESPONDER: Final = "responder"
ROLE_WRITER: Final = "writer"
ROLE_ADMIN: Final = "admin"
#: По возрастанию прав: индекс — сила роли. ``responder`` — читает всё, пишет
#: только ответы на вопросы (``check_question_answer``).
ROLES: Final = (ROLE_READER, ROLE_RESPONDER, ROLE_WRITER, ROLE_ADMIN)


class AccessDeniedError(PermissionError):
    """SYNC-202: роль не позволяет; ``code`` — как у ``RemoteAuthError``."""

    code = "SYNC-202"

    def __init__(self, message: str) -> None:
        super().__init__(f"{self.code}: {message}")


def role_at_least(role: str, minimum: str) -> bool:
    """``role`` не слабее ``minimum``; незнакомая роль — слабее любой."""
    if role not in ROLES:
        return False
    return ROLES.index(role) >= ROLES.index(minimum)


@dataclass(frozen=True, slots=True)
class Identity:
    """Владелец токена: роли по ``project.uid`` и законные строки ``author``."""

    actor_uid: str
    handle: str
    kind: str
    token_label: str
    #: Законный ``author``: handle → его вид (``human``/``agent``). Свой handle и,
    #: для человека, handle его агентов.
    authors: Mapping[str, str]
    roles: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(slots=True)
class _Binding:
    identity: Identity
    #: Роль в проекте, в который вошёл запрос (``enter_project``); ``None`` — не входил.
    role: str | None = None
    project_uid: str | None = None
    #: Тулы MCP, которые зовёт запрос (``set_tools``); ``None`` — не MCP или не разобран.
    tools: frozenset[str] | None = None


_BINDING: contextvars.ContextVar[_Binding | None] = contextvars.ContextVar(
    "cod_doc_request_identity", default=None
)


@contextlib.contextmanager
def bind(identity: Identity) -> Iterator[Identity]:
    """Привязать ``identity`` к текущему контексту на время блока."""
    token = _BINDING.set(_Binding(identity))
    try:
        yield identity
    finally:
        _BINDING.reset(token)


@contextlib.contextmanager
def suspended() -> Iterator[None]:
    """Снять привязку на время блока: запись делает сервер, а не владелец токена.

    Три места, все — запись, которую делает не вызывающий:

    - служебный журнал хранилища доступа (``access_service``): право на само
      действие — роль admin — проверено до блока, а ``check_write`` спрашивал
      бы роль в проекте, которого у хранилища нет;
    - прогон рутины (``routine_service.run_now``): её события пишутся от
      ``routine:<name>``, а не от владельца токена; право запустить —
      роль writer+ — проверено до блока (:func:`check_write_role`);
    - события ассистента страницы (``assist_service.audit``): пишутся от
      ``agent:assist``, который не принадлежит ни одному токену; право на
      сам ход проверено до блока (``assist_service.policy``). Применение
      предложений под блоком не выполняется никогда.

    Список закрыт AST-гейтом ``tests/services/test_suspended_call_sites.py``.
    """
    token = _BINDING.set(None)
    try:
        yield
    finally:
        _BINDING.reset(token)


def current() -> Identity | None:
    """Владелец текущего запроса; ``None`` — запрос локальный."""
    binding = _BINDING.get()
    return binding.identity if binding is not None else None


def current_role() -> str | None:
    """Роль привязки в проекте, куда вошёл запрос; ``None`` — привязки или входа нет."""
    binding = _BINDING.get()
    return binding.role if binding is not None else None


def owns(handle: str | None) -> bool:
    """``handle`` — голый handle владельца токена или его агента; нет привязки — ``False``."""
    binding = _BINDING.get()
    return binding is not None and bool(handle) and handle in binding.identity.authors


#: Автор по умолчанию у MCP-тулов: вызывающий себя не назвал.
UNNAMED_AUTHORS: Final = frozenset({"", "mcp", "agent", "human"})


def own_author(author: str) -> str:
    """Автор записи под токеном, когда вызывающий назвал себя не полностью (CLO-054).

    Автор по умолчанию (``UNNAMED_AUTHORS``, ``mcp:<тул>``) и голый handle владельца
    заменяются полным автором токена. Всё остальное возвращается как есть: чужой ``author``
    отклонит :func:`check_write`. Нет привязки — строка не меняется.
    """
    binding = _BINDING.get()
    if binding is None:
        return author
    identity = binding.identity
    if (kind := identity.authors.get(author)) is not None:
        return f"{kind}:{author}"
    unnamed = author in UNNAMED_AUTHORS or author.startswith("mcp:")
    return _token_author(identity) if unnamed else author


def _token_author(identity: Identity) -> str:
    """Кто пишет через MCP: сам агент; у человека с одним агентом — этот агент."""
    agents = [h for h, kind in identity.authors.items() if kind == "agent"]
    handle = agents[0] if len(agents) == 1 else identity.handle
    # У токена только для чтения авторов нет: имя уйдёт в отказ ``check_write``.
    return f"{identity.authors.get(handle, identity.kind)}:{handle}"


def set_tools(tools: frozenset[str]) -> None:
    """Запомнить, какие MCP-тулы зовёт запрос: роль reader пускается по списку."""
    binding = _BINDING.get()
    if binding is not None:
        binding.tools = tools


def current_tools() -> frozenset[str] | None:
    binding = _BINDING.get()
    return binding.tools if binding is not None else None


def enter_project(project_uid: str | None, slug: str) -> str | None:
    """Войти в проект; вернуть роль (``None`` — привязки нет, проверять нечего).

    Не участник, или у проекта нет ``uid`` (схема до 0049) — отказ: проект,
    который нельзя назвать в членстве, удалённому вызывающему не открывается.
    """
    binding = _BINDING.get()
    if binding is None:
        return None
    role = binding.identity.roles.get(project_uid) if project_uid else None
    if role is None:
        msg = f"{binding.identity.handle!r} не участник проекта {slug!r}"
        raise AccessDeniedError(msg)
    binding.role = role
    binding.project_uid = project_uid
    return role


def split_author(author: str | None) -> tuple[str | None, str]:
    """Строка-автор → (вид или ``None``, handle): ``human:dakh`` → ``("human", "dakh")``.

    Канонический формат автора — ``<kind>:<id>`` (``domain.entities``); у
    handle агента свой ``/`` (``dakh/claude-code``), двоеточия в нём нет.
    """
    if not author:
        return None, ""
    kind, sep, rest = author.partition(":")
    return (kind, rest) if sep else (None, author)


def check_write(author: str | None) -> None:
    """Запись под привязанным владельцем: роль не ниже writer, ``author`` — его.

    Запись без входа в проект (тул, мимо ``session_factory``) тоже отказ:
    роль неизвестна, а пускать по умолчанию — значит пускать reader'а.
    """
    binding = _BINDING.get()
    if binding is None:
        return
    check_write_role()
    _check_author(binding.identity, author)


def check_write_role() -> Identity | None:
    """Половина ``check_write``: роль не ниже writer, без сверки ``author``.

    Для записи, которую по просьбе владельца делает сервер от своего имени
    (прогон рутины): кто зовёт — проверяется здесь, а сама запись идёт под
    :func:`suspended`. Возвращает владельца (``None`` — привязки нет).
    """
    binding = _BINDING.get()
    if binding is None:
        return None
    identity = binding.identity
    if binding.role is None or not role_at_least(binding.role, ROLE_WRITER):
        msg = f"{identity.handle!r}: роль {binding.role or 'нет'!r} не позволяет запись"
        raise AccessDeniedError(msg)
    return identity


def check_author(author: str | None) -> None:
    """Половина ``check_write``: только сверка ``author`` с владельцем токена.

    Для пути ``preauthorized`` (``activity_service.emit``): роль уже проверена
    на уровне объекта (``check_question_answer``), а author сверяется всегда —
    поблажка снимает требование к роли, но не к тому, кто её зовёт.
    """
    binding = _BINDING.get()
    if binding is None:
        return
    _check_author(binding.identity, author)


def _check_author(identity: Identity, author: str | None) -> None:
    if not author_allowed(identity, author):
        msg = (
            f"author {author!r} не принадлежит токену {identity.handle!r}; "
            f"допустимо: {allowed_authors(identity)}"
        )
        raise AccessDeniedError(msg)


def author_allowed(identity: Identity, author: str | None) -> bool:
    """``author`` — handle владельца токена или его агента, с совпадающим видом.

    Вид в префиксе обязан совпасть с видом handle: иначе ``system:alice`` или
    ``routine:alice`` легли бы в журнал чужой ролью (``actor_kind_for_author``).
    Общая проверка MCP-записи и push'а на умный remote (CLO-037).
    """
    kind, handle = split_author(author)
    expected = identity.authors.get(handle)
    # Без префикса принимается только handle человека (legacy-форма): агент обязан
    # назвать себя ``agent:``.
    return expected is not None and (kind or "human") == expected


def check_question_answer(author: str | None, owner: str | None, question_id: str) -> bool:
    """Ответ на вопрос: чья запись разрешена и нужна ли ``emit`` поблажка.

    Возвращает ``preauthorized`` для ``activity_service.emit``: ``True`` —
    объектная проверка здесь пройдена и общий ``check_write`` (роль ≥ writer)
    для этой мутации пропускается; ``False`` — обычный путь, ``emit`` проверит
    как всегда. Отказ — ``AccessDeniedError`` (SYNC-202).

    - нет привязки или роль неизвестна — ``False``: локальный путь как у
      ``check_write``, а «запись без входа в проект» отклонит ``emit``;
    - роль ≥ writer — ``False``: отвечает как всякая запись;
    - роль ``responder`` — ``True``: может отвечить на любой вопрос проекта;
    - роль ``reader`` — ``True`` только если вопрос адресован ему: ``owner``
      непуст и совпадает с handle владельца токена или его агента (ключи
      ``identity.authors`` — голые handle, без префикса вида).
    """
    binding = _BINDING.get()
    if binding is None or binding.role is None:
        return False
    identity = binding.identity
    if role_at_least(binding.role, ROLE_WRITER):
        return False
    if not author_allowed(identity, author):
        msg = (
            f"author {author!r} не принадлежит токену {identity.handle!r}; "
            f"допустимо: {allowed_authors(identity)}"
        )
        raise AccessDeniedError(msg)
    if binding.role == ROLE_RESPONDER:
        return True
    if owner and owner in identity.authors:
        return True
    msg = (
        f"роль 'reader': вопрос {question_id!r} не адресован {identity.handle!r} "
        f"(owner={owner!r}); ответить может только владелец, на кого вопрос заведён"
    )
    raise AccessDeniedError(msg)


def check_assist_turn(*, lens: str, mode: str, question_owner: str | None) -> None:
    """Ход ассистента: ``responder`` — только линза ``question``, ``reader`` — и свой вопрос.

    Нет привязки или роль ≥ writer — пропуск. ``mode`` в решении не участвует
    (операции по режиму отсекает ``assist_service.policy``), он только в тексте отказа.
    """
    binding = _BINDING.get()
    if binding is None or (binding.role and role_at_least(binding.role, ROLE_WRITER)):
        return
    role = binding.role
    allowed = lens == "question" and (
        role == ROLE_RESPONDER or (role == ROLE_READER and owns(question_owner))
    )
    if not allowed:
        msg = (
            f"{binding.identity.handle!r}: роль {role or 'нет'!r} не позволяет ход "
            f"{mode!r} на линзе {lens!r} (вопрос {question_owner!r})"
        )
        raise AccessDeniedError(msg)


def allowed_authors(identity: Identity) -> str:
    return ", ".join(f"{k}:{h}" for h, k in sorted(identity.authors.items()))
