"""Машина состояний истории (RFC 43 §8.3, COR-033) — единственный источник истины.

Путь: черновик → готова к работе → в работе → на приёмке → принята → доставлена;
«отложена» — в стороне от него. До COR-033 ``accepted`` значил «требование
согласовано»; теперь это ``ready``, а ``accepted`` — «человек принял результат».
"""

from __future__ import annotations

from typing import Final

from cod_doc.domain.entities import (
    STORY_INITIAL_STATUSES,
    UserStoryStatus,
)

_S = UserStoryStatus

STATUS_LABELS: Final[dict[UserStoryStatus, str]] = {
    _S.DRAFT: "черновик",
    _S.READY: "готова к работе",
    _S.IN_PROGRESS: "в работе",
    _S.IN_REVIEW: "на приёмке",
    _S.ACCEPTED: "принята",
    _S.DELIVERED: "доставлена",
    _S.DEFERRED: "отложена",
}

#: Порядок целей — порядок кнопок на странице истории: вперёд, потом назад.
ALLOWED_TRANSITIONS: Final[dict[UserStoryStatus, tuple[UserStoryStatus, ...]]] = {
    _S.DRAFT: (_S.READY, _S.DEFERRED),
    _S.READY: (_S.IN_PROGRESS, _S.DRAFT, _S.DEFERRED),
    _S.IN_PROGRESS: (_S.IN_REVIEW, _S.READY, _S.DEFERRED),
    _S.IN_REVIEW: (_S.ACCEPTED, _S.IN_PROGRESS),
    _S.ACCEPTED: (_S.DELIVERED, _S.IN_PROGRESS),
    _S.DELIVERED: (_S.ACCEPTED,),
    _S.DEFERRED: (_S.DRAFT, _S.READY),
}

#: Возвраты: без причины исполнитель не узнает, что не так.
REASON_REQUIRED: Final = frozenset(
    {
        (_S.IN_REVIEW, _S.IN_PROGRESS),
        (_S.ACCEPTED, _S.IN_PROGRESS),
        (_S.DELIVERED, _S.ACCEPTED),
    }
)


class StoryStatusError(ValueError):
    """Переход, начальное состояние или автор перехода не разрешены."""


def may_accept(author: str) -> bool:
    """Право поставить `accepted`: только явный ``human:<id>``, остальным — отказ.

    Правило авторизации, а не вывод роли: ``actor_kind_for_author`` классифицирует
    журнал и всё незнакомое относит к человеку — для права это дыра. Автор при этом
    назван самим вызывающим, поэтому MCP отказывает раньше, при любом авторе.
    """
    prefix, _, ident = author.partition(":")
    return prefix == "human" and bool(ident.strip())


def validate_transition(
    current: UserStoryStatus, target: UserStoryStatus, *, author: str, reason: str | None
) -> None:
    """``StoryStatusError``, если переход нельзя сделать. Повтор состояния сюда не доходит."""
    # Раньше таблицы: агент, ставящий `accepted` в прежнем смысле, должен узнать про `ready`.
    if target is _S.ACCEPTED and not may_accept(author):
        raise StoryStatusError(
            "`accepted` («принята») ставит только явно названный человек, автор "
            f"`human:<имя>` (в CLI — --author human:<имя>), а не {author!r}. Если история "
            "согласована и её можно брать в работу, это теперь `ready`"
        )
    allowed = ALLOWED_TRANSITIONS[current]
    if target not in allowed:
        raise StoryStatusError(
            f"переход истории `{current}` → `{target}` не разрешён; "
            f"из `{current}` («{STATUS_LABELS[current]}») можно в: {_listed(allowed)}"
        )
    if (current, target) in REASON_REQUIRED and not (reason or "").strip():
        raise StoryStatusError(f"переход истории `{current}` → `{target}` требует причины (reason)")


def validate_initial(status: UserStoryStatus) -> None:
    """История создаётся только в ``STORY_INITIAL_STATUSES``: остальное — результат работы."""
    if status not in STORY_INITIAL_STATUSES:
        raise StoryStatusError(
            f"историю нельзя создать в состоянии `{status}`; "
            f"можно: {_listed(STORY_INITIAL_STATUSES)}"
        )


def _listed(statuses: tuple[UserStoryStatus, ...]) -> str:
    return ", ".join(f"`{s}` («{STATUS_LABELS[s]}»)" for s in statuses)
