"""COR-052: ``truncated`` говорит только о бюджете, не о политике выдержки."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.domain.entities import DocumentStatus, DocumentType
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ProjectModel
from cod_doc.services import context_service, doc_service
from cod_doc.services.context_service import _Budget, _take_bodies

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

CAP = 100


@pytest.mark.parametrize(
    ("limit", "length", "truncated"),
    [
        (1000, 50, False),
        (1000, 5000, False),  # текст длиннее бюджета, но нужна только выдержка
        (CAP, 5000, False),  # выдержка занимает остаток ровно
        (CAP - 1, 5000, True),
        (30, 50, True),
        (0, 50, True),
    ],
)
def test_take_with_cap_flags_only_budget_cuts(limit: int, length: int, truncated: bool) -> None:
    budget = _Budget(limit)
    budget.take("x" * length, CAP)
    assert budget.truncated is truncated


def test_take_without_cap_flags_cut_text() -> None:
    budget = _Budget(CAP)
    assert budget.take("x" * CAP) == "x" * CAP
    assert budget.truncated is False
    assert budget.take("y") is None
    assert budget.truncated is True


@pytest.mark.parametrize(("limit", "truncated"), [(150, False), (149, True), (110, True)])
def test_share_is_a_budget_cut(limit: int, truncated: bool) -> None:
    """Доля в ``_take_bodies`` — часть бюджета: обрезка под неё видна во флаге."""
    budget = _Budget(limit)
    taken = _take_bodies(budget, (("a", "x" * 60), ("b", "y" * 90)))
    assert budget.truncated is truncated
    assert (taken == {"a": "x" * 60, "b": "y" * 90}) is not truncated


@pytest.fixture
def seeded(engine_with_schema: Any) -> Iterator[tuple[Session, int]]:
    with transactional(make_session_factory(engine_with_schema)) as session:
        proj = ProjectModel(slug="p", title="P", root_path="/tmp/p", config_json={})
        session.add(proj)
        session.flush()
        doc_service.create(
            session,
            project_id=proj.row_id,
            doc_key="d/one",
            type=DocumentType.MODULE_SPEC,
            status=DocumentStatus.ACTIVE,
            title="One",
            author="human:test",
            owner="human:test",
            path="docs/d/one.md",
            reindex=False,
        )
        yield session, proj.row_id


@pytest.mark.parametrize(("token_budget", "truncated"), [(1000, False), (250, True)])
def test_long_master_does_not_mark_packet_truncated(
    seeded: tuple[Session, ProjectId], token_budget: int, truncated: bool
) -> None:
    """Выдержка MASTER — 1200 символов; файл в 24 000 больше обоих бюджетов."""
    session, pid = seeded
    meta = context_service.context_get(
        session,
        pid,
        "document",
        "d/one",
        token_budget=token_budget,
        master_content="м" * 24_000,
    )["meta"]
    assert meta["truncated"] is truncated
