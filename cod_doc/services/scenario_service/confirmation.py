"""Подтверждение сценария человеком (COR-046, RFC 43 §8.3).

Подтверждается текст: название, предусловия, шаги и ожидаемый результат. Вид, заметки и
якорь в документ — не он. Подтверждённый текст хранится целиком, поэтому после правки
видно, что изменилось.

Действует подтверждение, пока сохранённый текст равен текущему (:func:`is_confirmed`).
Одного статуса мало: правка, пришедшая с другой реплики, меняет текст мимо сервиса, а у
сценариев, подтверждённых до COR-046, записи о подтверждении нет.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cod_doc.domain.entities import EntityKind, ScenarioStatus
from cod_doc.infra import ordering
from cod_doc.infra.models import ScenarioStepModel
from cod_doc.infra.repositories import ScenarioRepository
from cod_doc.services import activity_service
from cod_doc.services.human_decision import require_human

from ._internals import _diff, _require_scenario

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.entities import Scenario
    from cod_doc.domain.ids import ProjectId
    from cod_doc.infra.models import ScenarioModel


class ScenarioConfirmationError(ValueError):
    """Сценарий нельзя подтвердить в его состоянии."""


def text_of(model: ScenarioModel, steps: Sequence[str]) -> str:
    """Проверяемый текст сценария одной строкой JSON; равенство строк — равенство текста."""
    return json.dumps(
        {
            "title": model.title,
            "preconditions": model.preconditions,
            "steps": list(steps),
            "expected": model.expected,
        },
        ensure_ascii=False,
    )


def current_text(session: Session, model: ScenarioModel) -> str:
    rows = ordering.siblings(session, ScenarioStepModel, scenario_row_id=model.row_id)
    return text_of(model, [r.text for r in rows])


def is_confirmed(model: ScenarioModel, text: str) -> bool:
    """Подтверждение действует: статус, запись о человеке и тот же текст."""
    return model.status == ScenarioStatus.CONFIRMED.value and model.confirmed_text == text


def stamp(session: Session, model: ScenarioModel, author: str) -> None:
    """Записать подтверждение текущего текста. Право проверяет вызывающий."""
    model.status = ScenarioStatus.CONFIRMED.value
    model.confirmed_by = author
    model.confirmed_at = datetime.now(UTC)
    model.confirmed_text = current_text(session, model)


def drop_after_edit(model: ScenarioModel, text: str) -> bool:
    """Снять подтверждение, если текст ушёл от подтверждённого. ``True`` — снято."""
    if model.status != ScenarioStatus.CONFIRMED.value or model.confirmed_text == text:
        return False
    model.status = ScenarioStatus.DRAFT.value
    return True


def confirm(
    session: Session,
    *,
    project_id: ProjectId,
    scenario_id: str,
    author: str,
    reason: str | None = None,
) -> Scenario:
    """Подтвердить сценарий от имени человека. Тот же текст второй раз ничего не пишет."""
    require_human(author, "подтвердить сценарий")
    model = _require_scenario(session, project_id, scenario_id)
    if model.status == ScenarioStatus.RETIRED.value:
        raise ScenarioConfirmationError(
            f"{scenario_id} списан (retired): подтвердить можно черновик, "
            "сначала верните сценарий в draft"
        )
    repo = ScenarioRepository(session)
    if not is_confirmed(model, current_text(session, model)):
        stamp(session, model, author)
        model.last_updated = datetime.now(UTC)
        session.flush()
        activity_service.write_revision_and_emit_event(
            session,
            project_id=project_id,
            entity_kind=EntityKind.SCENARIO,
            entity_id=model.row_id,
            author=author,
            diff=_diff("confirm", scenario_id=model.scenario_id, text=model.confirmed_text),
            reason=reason or "confirm",
            activity_kind="scenario.confirmed",
            activity_scope_kind="scenario",
            activity_scope_id=model.scenario_id,
            activity_payload={},
            activity_summary=f"Scenario {model.scenario_id} confirmed",
        )
    confirmed = repo.get_by_scenario_id(project_id, model.scenario_id)
    assert confirmed is not None
    return confirmed
