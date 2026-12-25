"""Task status update + completion handlers — share row+alert pipeline."""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cod_doc.api.deps import get_project, get_project_db
from cod_doc.api.web.errors import (
    NotFoundWebError,
    ValidationWebError,
    _safe_back_url,
    set_flash_cookie,
)
from cod_doc.config import Config
from cod_doc.domain.entities import Task, TaskStatus
from cod_doc.services import checkout_service
from cod_doc.services import task_service as tasks
from cod_doc.services.checkout_service import CheckoutConflictError, CheckoutStatusError
from cod_doc.services.revision_service import RevisionConflictError
from cod_doc.services.sync_service.errors import SyncError
from cod_doc.services.task_service import TaskAlreadyDoneError, TaskBlockedError
from cod_doc.services.task_status_machine import (
    BlockReasonRequiredError,
    StatusTransitionError,
    normalise,
    validate_transition,
)

from ._shared import (
    _is_htmx,
    _log_write_failure,
    _render_overview_ready_row,
    _render_task_head,
    _render_task_row,
)

router = APIRouter()
logger = logging.getLogger("cod_doc.api")

# Текст для баннера, когда сбой не доменный. str() от IntegrityError несёт
# SQL и параметры запроса — схему БД пользователю показывать незачем; в лог
# сервера уходят тип исключения и имя ограничения.
_GENERIC_SAVE_ERROR = "Не удалось сохранить изменения."

# `view=detail` шлют контролы шапки задачи (страница и шторка, WUI-001): им
# нужна обновлённая шапка, а не строка таблицы. Без поля — прежний ответ.
_VIEW_DETAIL = "detail"

# `view=overview` шлёт кнопка «✓ Закрыть» в «Готовы к старту» на Overview (WUI-014):
# htmx заменяет строку `#ready-{id}`, а не строку таблицы задач.
_VIEW_OVERVIEW = "overview"

# ADO-148: sha коммита закрытия — от короткого (7) до полного (40, SHA-1;
# 64 — SHA-256), только hex. Номер PR — положительное целое.
_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")


_PR_RE = re.compile(r"[0-9]{1,9}")


def _closing_refs(commit_sha: str, pr: str) -> tuple[str | None, int | None]:
    """sha и номер PR из формы «Mark done»; мусор — 400 с текстом, а не тихий пропуск."""
    sha = commit_sha.strip().lower() or None
    if sha is not None and not _SHA_RE.match(sha):
        raise ValidationWebError(f"Не похоже на sha коммита: {commit_sha.strip()!r}")
    # `#261` и `# 261` — тот же номер.
    raw_pr = pr.strip().lstrip("#").strip()
    if not raw_pr:
        return sha, None
    # Только ASCII-цифры: `isdigit()` пропускает «²», на котором `int()`
    # падает 500-й вместо внятного 400.
    if not _PR_RE.fullmatch(raw_pr) or int(raw_pr) <= 0:
        raise ValidationWebError(f"Номер PR — положительное число: {pr.strip()!r}")
    return sha, int(raw_pr)


def _generic_save_error(exc: Exception, *, task_id: str) -> tuple[str, str]:
    _log_write_failure(logger, "web task write", task_id, exc)
    return ("error", _GENERIC_SAVE_ERROR)


@dataclass(frozen=True, slots=True)
class BlockForm:
    """Причина блокировки из формы карточки (WRK-004): кого ждём и что должно произойти."""

    blocked_by: str = ""
    waiting_for: str = ""
    reason: str = ""

    @property
    def filled(self) -> bool:
        return any(v.strip() for v in (self.blocked_by, self.waiting_for, self.reason))

    def explain(self, refusal: str) -> str:
        """Отказ словами формы: имён полей сервиса человек на экране не видит."""
        if not self.task_ids and not self.waiting_for.strip():
            return "Укажите задачу или человека (событие), которых ждёт эта задача."
        if not self.reason.strip():
            return "Напишите, что должно произойти, чтобы продолжить."
        return refusal[:1].upper() + refusal[1:]

    @property
    def task_ids(self) -> list[str]:
        return [ref for ref in re.split(r"[\s,;]+", self.blocked_by) if ref]


def _block_form(
    blocked_by: str = Form(""), waiting_for: str = Form(""), reason: str = Form("")
) -> BlockForm:
    return BlockForm(blocked_by, waiting_for, reason)


def _set_status(
    session: Session,
    project_db_id: int,
    existing: Task,
    new_status: TaskStatus,
    block: BlockForm,
) -> Task:
    """Сменить статус по таблице переходов — те же правила, что у ``task status`` (WRK-011).

    ``todo → in_progress`` идёт через checkout (ADO-039), переход в ``done`` — через
    ``complete()``: только он проверяет блокеры и ставит дату закрытия. ``blocked``
    принимает причину из формы карточки.
    """
    task_id = existing.task_id
    current, target = normalise(existing.status.value), normalise(new_status.value)
    if target == "done" and current != "done":
        # complete() сам начинает задачу из todo; из списка статусов такой прыжок запрещён.
        validate_transition(current, target)
        return tasks.complete(
            session,
            project_id=project_db_id,
            task_id=task_id,
            author="human:web",
            reason="web inline status",
        )
    if (current, target) == ("todo", "in_progress"):
        checkout_service.checkout(
            session, task_id=task_id, project_id=project_db_id, agent="human:web"
        )
        checked = tasks.get(session, task_id, project_id=project_db_id)
        assert checked is not None
        return checked
    if target == "blocked":
        return tasks.update_status(
            session,
            project_id=project_db_id,
            task_id=task_id,
            new_status=new_status,
            author="human:web",
            reason=block.reason.strip() or None,
            blocked_by=block.task_ids,
            waiting_for=block.waiting_for.strip() or None,
        )
    return tasks.update_status(
        session,
        project_id=project_db_id,
        task_id=task_id,
        new_status=new_status,
        author="human:web",
        reason="web inline status",
    )


@router.post("/p/{slug}/tasks/{task_id}/status", response_class=HTMLResponse)
def task_status_update(
    request: Request,
    slug: str,
    task_id: str,
    db: Annotated[tuple[Session, int], Depends(get_project_db)],
    block: Annotated[BlockForm, Depends(_block_form)],
    status: str = Form(...),
    view: str = Form(""),
) -> Response:
    proj = get_project(slug)

    try:
        new_status = TaskStatus(status)
    except ValueError as exc:
        raise ValidationWebError(f"Неизвестное значение status: {status}") from exc

    session, project_db_id = db

    existing = tasks.get(session, task_id, project_id=project_db_id)
    if existing is None:
        raise NotFoundWebError(f"Задача не найдена: {task_id}")

    inline_alert: tuple[str, str] | None = None
    ask_block: dict[str, str] | None = None
    try:
        updated = _set_status(session, project_db_id, existing, new_status, block)
        session.commit()
    except BlockReasonRequiredError as exc:
        # Не ошибка ввода, а недостающий вопрос: карточка раскрывает форму причины.
        session.rollback()
        updated = existing
        if _is_htmx(request) and view == _VIEW_DETAIL:
            ask_block = {
                **asdict(block),
                "error": block.explain(exc.reason) if block.filled else "",
            }
        else:
            inline_alert = ("error", block.explain(exc.reason))
    except TaskBlockedError as exc:
        session.rollback()
        updated = existing
        inline_alert = ("warning", f"blocked: {exc}")
    except (CheckoutConflictError, CheckoutStatusError, SyncError) as exc:
        # SyncError — аренда замка на remote (SYNC-109/110, CLO-031).
        session.rollback()
        updated = existing
        inline_alert = ("error", str(exc))
    except RevisionConflictError as exc:
        session.rollback()
        updated = existing
        inline_alert = ("warning", f"conflict: {exc}")
    except StatusTransitionError as exc:
        # Доменный отказ статус-машины: текст наш и осмысленный.
        session.rollback()
        updated = existing
        inline_alert = ("error", str(exc))
    except (IntegrityError, ValueError) as exc:
        session.rollback()
        updated = existing
        inline_alert = _generic_save_error(exc, task_id=task_id)

    if _is_htmx(request) and view == _VIEW_DETAIL:
        return _render_task_head(
            request,
            session=session,
            project_db_id=project_db_id,
            project_name=proj.entry.name,
            task=updated,
            inline_alert=inline_alert,
            ask_block=ask_block,
            repo_url=Config.project_repo_url(proj.entry.name),
        )
    if _is_htmx(request):
        return _render_task_row(
            request,
            project_name=proj.entry.name,
            task=updated,
            inline_alert=inline_alert,
        )
    # Non-HTMX form post: redirect to the list page (303 See Other) so a
    # browser refresh doesn't re-submit the form. Surface inline_alert via
    # cookie-flash when present.
    redirect = RedirectResponse(url=f"/p/{proj.entry.name}/tasks", status_code=303)
    if inline_alert is not None:
        severity, message = inline_alert
        set_flash_cookie(redirect, request, severity=severity, message=message)
    return redirect


@router.post("/p/{slug}/tasks/{task_id}/complete", response_class=HTMLResponse)
def task_complete(
    request: Request,
    slug: str,
    task_id: str,
    db: Annotated[tuple[Session, int], Depends(get_project_db)],
    view: str = Form(""),
    commit_sha: str = Form(""),
    pr: str = Form(""),
    summary: str = Form(""),
) -> Response:
    """Mark a task done — endpoint for the Ready-block ✓ button (WEB-014).

    ADO-148: необязательные `commit_sha`, `pr` и `summary` (итог) из формы
    «Mark done» карточки — без них закрытие с веба оставалось без ссылки на
    коммит и без итога. Пустые поля — как раньше.

    Errors get the same alert pipeline as `task_status_update`:
    - HTMX → returns the row plus an OOB alert,
    - Form post → 303 with cookie-flash.
    """
    proj = get_project(slug)
    session, project_db_id = db

    existing = tasks.get(session, task_id, project_id=project_db_id)
    if existing is None:
        raise NotFoundWebError(f"Задача не найдена: {task_id}")

    sha, pr_number = _closing_refs(commit_sha, pr)
    inline_alert: tuple[str, str] | None = None
    try:
        updated = tasks.complete(
            session,
            project_id=project_db_id,
            task_id=task_id,
            author="human:web",
            reason=summary.strip() or "web ready-block complete",
            commit_sha=sha,
            pr=pr_number,
        )
        session.commit()
    except TaskAlreadyDoneError as exc:
        session.rollback()
        updated = existing
        inline_alert = ("info", f"already done: {exc}")
    except TaskBlockedError as exc:
        session.rollback()
        updated = existing
        inline_alert = ("warning", f"blocked: {exc}")
    except RevisionConflictError as exc:
        session.rollback()
        updated = existing
        inline_alert = ("warning", f"conflict: {exc}")
    except StatusTransitionError as exc:
        # Доменный отказ статус-машины: текст наш и осмысленный.
        session.rollback()
        updated = existing
        inline_alert = ("error", str(exc))
    except (IntegrityError, ValueError) as exc:
        session.rollback()
        updated = existing
        inline_alert = _generic_save_error(exc, task_id=task_id)

    if _is_htmx(request) and view == _VIEW_DETAIL:
        return _render_task_head(
            request,
            session=session,
            project_db_id=project_db_id,
            project_name=proj.entry.name,
            task=updated,
            inline_alert=inline_alert,
            repo_url=Config.project_repo_url(proj.entry.name),
        )
    if _is_htmx(request) and view == _VIEW_OVERVIEW:
        return _render_overview_ready_row(
            project_name=proj.entry.name,
            task=updated,
            inline_alert=inline_alert,
        )
    if _is_htmx(request):
        return _render_task_row(
            request,
            project_name=proj.entry.name,
            task=updated,
            inline_alert=inline_alert,
        )
    # Form-post: WEB-014b — return the user to where they came from when
    # possible (Referer), falling back to the project overview. The complete
    # button shows up on multiple pages (overview, plan view, tasks list)
    # and a hard-coded redirect to /p/{slug} was disorienting on the others.
    back = _safe_back_url(request, f"/p/{proj.entry.name}")
    redirect = RedirectResponse(url=back, status_code=303)
    if inline_alert is not None:
        severity, message = inline_alert
        set_flash_cookie(redirect, request, severity=severity, message=message)
    return redirect
