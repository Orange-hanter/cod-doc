"""ASI-079: замечания линзы ``adr`` — статусы соседей по связям ``adr_graph``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.domain.entities import ADRStatus
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ProjectModel
from cod_doc.services import adr_service
from cod_doc.services.assist_service import TargetRef
from cod_doc.services.assist_service.checks import Remark, run_checks
from cod_doc.services.assist_service.lenses import resolve_target

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:alice"


@pytest.fixture
def s(engine_with_schema: Any) -> Iterator[Session]:
    with transactional(make_session_factory(engine_with_schema)) as session:
        yield session


@pytest.fixture
def pid(s: Session, tmp_path: Any) -> int:
    p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
    s.add(p)
    s.flush()
    for n in range(1, 7):
        adr_service.create(
            s, project_id=p.row_id, adr_id=f"ADR-00{n}", title=f"Решение {n}",
            status="accepted", author=AUTHOR,
        )  # fmt: skip
    return p.row_id


def _relate(s: Session, pid: ProjectId, a: str, b: str, kind: str = "depends_on") -> None:
    adr_service.relate(s, project_id=pid, from_adr_id=a, to_adr_id=b, kind=kind, author=AUTHOR)


def _remarks(s: Session, pid: ProjectId, adr_id: str) -> list[Remark]:
    lens, info = resolve_target(s, pid, TargetRef("adr", adr_id))
    return list(run_checks(s, pid, lens, info))


def test_neighbour_status_conflict(s: Session, pid: ProjectId) -> None:
    # без связей и с принятым соседом — пусто
    assert _remarks(s, pid, "ADR-001") == []
    _relate(s, pid, "ADR-001", "ADR-005")
    assert _remarks(s, pid, "ADR-001") == []

    # сосед заменён, на заменяющий связи нет
    _relate(s, pid, "ADR-001", "ADR-002")
    adr_service.supersede(
        s, project_id=pid, superseding_adr_id="ADR-003", superseded_adr_id="ADR-002",
        author=AUTHOR,
    )  # fmt: skip
    got = _remarks(s, pid, "ADR-001")
    assert [(r.rule, r.severity, r.ref) for r in got] == [
        ("adr.depends_on_retired", "warn", "adr:ADR-002")
    ]
    assert "ADR-003" in got[0].text
    _relate(s, pid, "ADR-001", "ADR-003")  # связь на заменяющий снимает замечание
    assert _remarks(s, pid, "ADR-001") == []

    # сосед отменён без замены
    _relate(s, pid, "ADR-001", "ADR-004", kind="amends")
    adr_service.deprecate(s, project_id=pid, adr_id="ADR-004", author=AUTHOR)
    assert [(r.rule, r.ref) for r in _remarks(s, pid, "ADR-001")] == [
        ("adr.depends_on_retired", "adr:ADR-004")
    ]

    # замена между двумя принятыми: оба соседа противоречат друг другу
    adr_service.supersede(
        s, project_id=pid, superseding_adr_id="ADR-006", superseded_adr_id="ADR-005",
        author=AUTHOR,
    )  # fmt: skip
    old = adr_service.get(s, pid, "ADR-005")
    assert old is not None
    old.status = ADRStatus.ACCEPTED  # рассинхрон статуса и ребра замены (импорт, синхронизация)
    s.flush()
    got = _remarks(s, pid, "ADR-006")
    assert [(r.rule, r.severity, r.ref) for r in got] == [
        ("adr.conflicting_neighbours", "warn", "adr:ADR-005")
    ]

    # у не принятого ADR правила молчат
    assert _remarks(s, pid, "ADR-004") == []
