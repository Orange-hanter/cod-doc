"""COR-054: релиз — версия, дата выкатки и состав."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import func, select

from cod_doc.domain.entities import EntityKind
from cod_doc.infra.db import make_session_factory
from cod_doc.infra.models import (
    ActivityEventModel,
    RelationModel,
    ReleaseModel,
    RevisionModel,
)
from cod_doc.services import event_wiring, relation_service, release_service
from cod_doc.services.release_service import ReleaseError, ReleaseNotFoundError
from tests.services.test_relation_service import W

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.engine import Engine

AT = datetime(2026, 12, 20, 9, 30, tzinfo=UTC)


@pytest.fixture
def w(engine_with_schema: Engine, tmp_path: Path) -> Iterator[W]:
    event_wiring.install()
    with make_session_factory(engine_with_schema)() as session:
        yield W(session, tmp_path)


def _record(w: W, version: str = "v1.2.0", **kw: Any) -> release_service.ReleasePayload:
    kw.setdefault("released_at", AT)
    return release_service.record(w.s, project_id=w.pid, version=version, author="t", **kw)


def _count(w: W, model: type) -> int:
    w.s.flush()
    return w.s.scalar(select(func.count()).select_from(model)) or 0


def test_record_keeps_version_date_and_contents(w: W) -> None:
    out = _record(
        w, summary="Макеты", url="https://example.com/r", ships=["ADO-002", "story:US-064"]
    )
    assert out == {
        "version": "v1.2.0",
        "released_at": "2026-12-20T09:30:00+00:00",
        "summary": "Макеты",
        "url": "https://example.com/r",
        "ships": ["story:US-064", "task:ADO-002"],
    }
    w.s.commit()
    assert release_service.list_for_project(w.s, w.pid) == [out]


@pytest.mark.parametrize("same", ["1.2.0", "V1.2.0"])
def test_same_version_is_updated_not_duplicated(w: W, same: str) -> None:
    _record(w, summary="a", ships=["ADO-001"])
    again = _record(w, same, released_at=AT + timedelta(hours=1))
    assert _count(w, ReleaseModel) == 1
    assert again["version"] == "v1.2.0"
    assert again["released_at"] == "2026-12-20T10:30:00+00:00"
    # Не названное не тронуто.
    assert (again["summary"], again["ships"]) == ("a", ["task:ADO-001"])


def test_repeating_the_same_record_leaves_no_trace(w: W) -> None:
    _record(w, summary="a", ships=["ADO-001"])
    before = _count(w, RevisionModel), _count(w, ActivityEventModel)
    _record(w, summary="a", ships=["ADO-001"])
    assert (_count(w, RevisionModel), _count(w, ActivityEventModel)) == before


def test_ships_replaces_the_whole_set_and_empty_clears_it(w: W) -> None:
    _record(w, ships=["ADO-001", "ADO-002"])
    assert _record(w, ships=["ADO-002", "US-007"])["ships"] == ["story:US-007", "task:ADO-002"]
    assert _record(w, ships=[], summary="")["ships"] == []
    assert _count(w, RelationModel) == 0


def test_record_leaves_revision_and_event(w: W) -> None:
    _record(w, ships=["ADO-001"])
    revisions = w.s.scalars(
        select(RevisionModel).where(RevisionModel.entity_kind == EntityKind.RELEASE)
    ).all()
    assert [r.author for r in revisions] == ["t", "t"]  # запись и ребро состава
    w.s.flush()
    events = set(w.s.scalars(select(ActivityEventModel.kind)))
    assert {"release.recorded", "relation.added"} <= events


def test_release_is_visible_from_the_task(w: W) -> None:
    _record(w, ships=["ADO-001"])
    views = relation_service.relations(w.s, project_id=w.pid, ref="task:ADO-001")
    assert [(v.label, v.other_ref) for v in views] == [("shipped_in", "release:v1.2.0")]


def test_unknown_contents_are_all_named_and_nothing_is_written(w: W) -> None:
    with pytest.raises(ReleaseError) as exc:
        _record(w, ships=["ADO-001", "ZZZ-9", "adr:ADR-1"])
    assert "ZZZ-9" in str(exc.value)
    assert "adr:ADR-1" in str(exc.value)
    assert _count(w, ReleaseModel) == 0


def test_release_cannot_be_planned(w: W) -> None:
    with pytest.raises(ReleaseError, match="в будущем"):
        _record(w, released_at=AT, now=AT - timedelta(days=1))


@pytest.mark.parametrize("version", ["", "v 1", "релиз", "x" * 65])
def test_bad_version_is_refused(w: W, version: str) -> None:
    with pytest.raises(ReleaseError, match="версия"):
        _record(w, version)


def test_list_is_latest_first(w: W) -> None:
    _record(w, "v1.10.0", released_at=AT)
    _record(w, "v1.9.0", released_at=AT - timedelta(days=2))
    _record(w, "v1.11.0", released_at=AT + timedelta(days=1), now=AT + timedelta(days=2))
    rows = release_service.list_for_project(w.s, w.pid)
    assert [r["version"] for r in rows] == ["v1.11.0", "v1.10.0", "v1.9.0"]
    assert len(release_service.list_for_project(w.s, w.pid, limit=1)) == 1


def test_delete_drops_contents_but_not_the_task(w: W) -> None:
    _record(w, ships=["ADO-001"])
    release_service.delete(w.s, project_id=w.pid, version="1.2.0", author="t")
    assert (_count(w, ReleaseModel), _count(w, RelationModel)) == (0, 0)
    assert relation_service.relations(w.s, project_id=w.pid, ref="task:ADO-001") == []
    with pytest.raises(ReleaseNotFoundError):
        release_service.delete(w.s, project_id=w.pid, version="v1.2.0", author="t")


@pytest.mark.parametrize("url", ["javascript:alert(1)", "http://[", "https://a b"])
def test_bad_url_is_refused(w: W, url: str) -> None:
    with pytest.raises(ReleaseError, match="url"):
        _record(w, url=url)
