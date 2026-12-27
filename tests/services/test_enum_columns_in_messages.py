"""Enum из колонки не протекает наружу: ни repr в тексте ошибки, ни падение на чужом значении.

``StrEnumType`` отдаёт член перечисления, а незнакомое значение (пришло синхронизацией от
более новой версии) — обычной строкой. ``f"{status!r}"`` печатал бы ``<TaskStatus.TODO: 'todo'>``,
``status.value`` на строке — AttributeError.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text

from cod_doc.domain.entities import PersonaKind, Priority, TaskStatus, TaskType
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import PlanModel, PlanSectionModel, ProjectModel
from cod_doc.services import context_service, task_service
from cod_doc.services.checkout_service import CheckoutStatusError, checkout
from cod_doc.services.task_status_machine import BlockReasonRequiredError, StatusTransitionError

if TYPE_CHECKING:
    from sqlalchemy import Engine
    from sqlalchemy.orm import Session, sessionmaker


@pytest.fixture
def factory(engine_with_schema: Engine) -> sessionmaker[Session]:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project = ProjectModel(slug="p", title="P", root_path="/tmp/p", config_json={})
        session.add(project)
        session.flush()
        plan = PlanModel(project_id=project.row_id, scope="t")
        session.add(plan)
        session.flush()
        section = PlanSectionModel(plan_id=plan.row_id, letter="A", title="A", slug="a", position=0)
        session.add(section)
        session.flush()
        task_service.create(
            session,
            project_id=project.row_id,
            plan_id=plan.row_id,
            section_id=section.row_id,
            title="t",
            type=TaskType.FEATURE,
            priority=Priority.LOW,
            author="human:t",
            task_id="TST-001",
        )
    return factory


@pytest.mark.parametrize(
    ("new_status", "error"),
    [
        (TaskStatus.IN_PROGRESS, StatusTransitionError),
        (TaskStatus.BLOCKED, BlockReasonRequiredError),
    ],
)
def test_transition_error_names_plain_statuses(
    factory: sessionmaker[Session], new_status: TaskStatus, error: type[StatusTransitionError]
) -> None:
    with factory() as session, pytest.raises(error) as caught:
        task_service.update_status(
            session,
            project_id=ProjectId(1),
            task_id="TST-001",
            new_status=new_status,
            author="human:t",
        )
    assert f"'todo' → '{new_status.value}'" in str(caught.value)
    assert "TaskStatus." not in str(caught.value)


def test_checkout_error_names_plain_status(factory: sessionmaker[Session]) -> None:
    with factory() as session, pytest.raises(CheckoutStatusError, match="is in 'todo', not in"):
        checkout(
            session,
            project_id=ProjectId(1),
            task_id="TST-001",
            agent="agent:t",
            expected_statuses=["backlog"],
        )


def test_task_summary_counts_unknown_stored_values(factory: sessionmaker[Session]) -> None:
    with transactional(factory) as session:
        session.execute(text("update task set status = 'paused', priority = 'p1'"))
    with factory() as session:
        summary = task_service.summarize_for_project(session, project_id=ProjectId(1))
    assert summary == {"total": 1, "by_status": {"paused": 1}, "by_priority": {"p1": 1}}


def test_context_budget_charges_an_enum_as_its_string() -> None:
    """Иначе каждая ссылка на роль стоит на ``<PersonaKind.…: …>`` дороже, и пакет урезается раньше."""
    typed = {"acted_by": [{"key": "dev", "kind": PersonaKind.HUMAN}]}
    plain = {"acted_by": [{"key": "dev", "kind": "human"}]}
    assert context_service._entries_cost([typed]) == context_service._entries_cost([plain])
