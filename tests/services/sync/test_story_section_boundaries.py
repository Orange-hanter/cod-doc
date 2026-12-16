"""COR-030: границы и слияние модулей доезжают до другой реплики; ссылка на restricted — нет."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cod_doc.domain.entities import Priority, Sensitivity
from cod_doc.infra.db import transactional
from cod_doc.services import story_service
from cod_doc.services.serializers import story_section_to_dict
from tests._roles import role
from tests.services.sync import _replicas as r
from tests.services.sync.test_restricted_never_leaves import _doc_uids, _remote_bytes
from tests.services.sync.test_restricted_withdraw import DOC, _pull, _push, _set_sensitivity

if TYPE_CHECKING:
    from pathlib import Path

    from cod_doc.infra.remote.file import FileRemote


@pytest.fixture
def pair(tmp_path: Path) -> tuple[r.Replica, r.Replica, FileRemote]:
    a = r.replica_a(tmp_path)
    return a, r.replica_b(tmp_path, a), r.remote(tmp_path)


def _seed(a: r.Replica) -> None:
    r.make_doc(a, DOC, {"intro": "one"})
    with transactional(a.sf) as s:
        for key in ("stock", "supply"):
            story_service.create_section(
                s,
                project_id=a.project_id,
                key=key,
                title=key,
                responsibility=f"resp {key}",
                out_of_scope="other",
                spec_doc_key=DOC if key == "stock" else None,
                author=r.AUTHOR,
            )
        story_service.create(
            s,
            project_id=a.project_id,
            story_id="US-001",
            acted_by=role(s, a.project_id, "dev"),
            narrative="n",
            priority=Priority.MEDIUM,
            section_key="stock",
            author=r.AUTHOR,
        )


def _sections(rep: r.Replica) -> dict[str, dict[str, object]]:
    with transactional(rep.sf, commit=False) as s:
        rows = story_service.list_sections(s, rep.project_id)
        return {x.key: story_section_to_dict(x) for x in rows}


def test_boundaries_and_merge_reach_the_other_replica(pair: tuple) -> None:  # type: ignore[type-arg]
    a, b, store = pair
    _seed(a)
    _push(a, store)
    _pull(b, store)
    got = _sections(b)["stock"]
    assert (got["responsibility"], got["out_of_scope"], got["spec_doc_key"]) == (
        "resp stock",
        "other",
        DOC,
    )

    with transactional(a.sf) as s:
        story_service.merge_sections(
            s, project_id=a.project_id, source_key="stock", target_key="supply", author=r.AUTHOR
        )
    _push(a, store)
    _pull(b, store)
    assert list(_sections(b)) == ["supply"]
    with transactional(b.sf, commit=False) as s:
        target = story_service.get_section(s, b.project_id, "supply")
        story = story_service.get(s, "US-001", project_id=b.project_id)
        assert target is not None
        assert story is not None
        assert story.section_id == target.row_id
    assert r.authored_state(b) == r.authored_state(a)


@pytest.mark.parametrize("order", ["restricted-first", "unlink-first", "delete-first"])
def test_restricted_spec_reference_stays_home(pair: tuple, order: str) -> None:  # type: ignore[type-arg]
    """Снятая ссылка на restricted-документ не уезжает и не запирает push."""
    a, b, store = pair
    r.make_doc(a, DOC, {"intro": "one"})
    uids = _doc_uids(a)
    module = {"project_id": a.project_id, "key": "stock", "author": r.AUTHOR}
    if order == "restricted-first":
        _set_sensitivity(a, Sensitivity.RESTRICTED)
    with transactional(a.sf) as s:
        story_service.create_section(s, title="stock", spec_doc_key=DOC, **module)
    with transactional(a.sf) as s:
        if order == "delete-first":
            story_service.delete_section(s, **module)
        else:
            story_service.update_section(s, spec_doc_key="", responsibility="resp", **module)
    if order != "restricted-first":
        _set_sensitivity(a, Sensitivity.RESTRICTED)

    _push(a, store)
    _pull(b, store)

    assert not [u for u in uids if u.encode() in _remote_bytes(store)]
    if order == "delete-first":
        assert _sections(b) == {}
    else:
        assert _sections(b)["stock"]["responsibility"] == "resp"
        assert _sections(b)["stock"]["spec_doc_key"] is None
    if order == "restricted-first":
        assert DOC.encode() not in _remote_bytes(store)


def test_linked_restricted_spec_is_withheld(pair: tuple) -> None:  # type: ignore[type-arg]
    a, b, store = pair
    _seed(a)
    _set_sensitivity(a, Sensitivity.RESTRICTED)
    _push(a, store)
    _pull(b, store)
    assert _sections(b)["stock"]["spec_doc_key"] is None
    assert _sections(b)["stock"]["responsibility"] == "resp stock"
    assert DOC.encode() not in _remote_bytes(store)
