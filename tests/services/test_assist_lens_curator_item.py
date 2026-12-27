"""ASI-072: линза ``curator_item`` — пункт очереди куратора как предмет (RFC 37 §14.2, §22)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.domain.entities import (
    AssistMode,
    DocumentStatus,
    DocumentType,
    EntityKind,
    Priority,
    Sensitivity,
    TaskType,
)
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ProjectModel
from cod_doc.services import (
    curator_service,
    doc_service,
    llm_privacy,
    plan_service,
    relation_service,
    revision_service,
    task_service,
)
from cod_doc.services.assist_service import TargetRef, curator_items, lenses
from cod_doc.services.assist_service import lens_context as lc
from cod_doc.services.assist_service.errors import AssistPrivacyError, AssistTargetError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:alice"
POLICY = llm_privacy.load_policy(None)


def _item(kind: str, ref: str) -> dict[str, str]:
    return {"kind": kind, "ref": ref, "reason": f"причина {kind}", "suggested_action": f"cmd {ref}"}


#: Пункты в форме ``curator_service._*_priority`` — по одному на вид.
QUEUE = [
    _item("drift", "guide"),
    _item("link", "guide#setup"),
    _item("link", "guide"),
    _item("master", "docs/x.md"),
    _item("question_link", "Q-1 → document:guide"),
    _item("question_answered", "Q-1"),
    _item("question", "Q-1"),
    _item("finding", "0190-uid"),
    _item("unplaced", "3 docs"),
    _item("proposals", "2"),
    _item("sync_conflict", "1"),
]


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Подменённая очередь; список — ``skip_links`` каждого вызова ``curator_service.next``."""
    seen: list[bool] = []
    queue = list(QUEUE)

    def fake_next(_s: Session, *, skip_links: bool = False, **_kw: Any) -> dict[str, Any]:
        seen.append(skip_links)
        return {"priority": queue}

    monkeypatch.setattr(curator_service, "next", fake_next)
    return seen


@pytest.fixture
def factory(engine_with_schema: Any) -> sessionmaker[Session]:
    return make_session_factory(engine_with_schema)


@pytest.fixture
def pid(factory: sessionmaker[Session], tmp_path: Any) -> int:
    """Документ guide с секцией setup; задача TSK-001 связана с документом."""
    with transactional(factory) as s:
        p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
        s.add(p)
        s.flush()
        pid = p.row_id
        doc = doc_service.create(
            s, project_id=pid, doc_key="guide", title="Guide", type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE, author=AUTHOR, owner=AUTHOR, reindex=False,
            path="docs/guide.md",
        )  # fmt: skip
        assert doc.row_id is not None
        doc_service.add_section(
            s, project_id=pid, document_id=doc.row_id, anchor="setup", heading="Setup", level=2,
            position=0, body="Поставь [пакет](nope.md).", author=AUTHOR, reindex=False,
        )  # fmt: skip
        plan = plan_service.create_plan(
            s, project_id=pid, scope="pl", principle=None, author=AUTHOR
        )
        sec = plan_service.create_section(
            s, project_id=pid, plan_scope="pl", letter="A", title="A", author=AUTHOR
        )
        assert plan.row_id is not None and sec.row_id is not None
        task_service.create(
            s, project_id=pid, plan_id=plan.row_id, section_id=sec.row_id, task_id="TSK-001",
            title="Починить guide", type=TaskType.DOCS, priority=Priority.LOW, author=AUTHOR,
        )  # fmt: skip
        relation_service.relate(
            s, project_id=pid, from_ref="task:TSK-001", type="relates_to",
            to_ref="document:guide", author=AUTHOR,
        )  # fmt: skip
        return pid


@pytest.fixture
def s(factory: sessionmaker[Session], pid: ProjectId) -> Iterator[Session]:
    with transactional(factory) as session:
        yield session


def _resolve(s: Session, pid: ProjectId, key: str) -> lenses.TargetInfo:
    return lenses.resolve_target(s, pid, TargetRef("curator_item", key))[1]


SUPPORTED = (
    "drift:guide",
    "link:guide#setup",
    "master:docs/x.md",
    "question_link:Q-1>document:guide",
    "question_answered:Q-1",
    "question:Q-1",
)


def test_resolve_supported_kinds(s: Session, pid: ProjectId, calls: list[bool]) -> None:
    for key in SUPPORTED:
        info = _resolve(s, pid, key)
        assert (info.kind, info.ref, info.uid, info.graph_ref) == ("curator_item", key, None, None)
        assert info.state == key.partition(":")[0]
    left = [i for i in QUEUE if i["kind"] != "drift"]
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(curator_service, "next", lambda *_a, **_k: {"priority": left})
        with pytest.raises(AssistTargetError, match="пункт очереди закрыт"):
            _resolve(s, pid, "drift:guide")


@pytest.mark.parametrize("key", ["unplaced:3%20docs", "proposals:2", "sync_conflict:1"])
def test_aggregate_kinds_are_rejected(
    s: Session, pid: ProjectId, calls: list[bool], key: str
) -> None:
    with pytest.raises(AssistTargetError):
        _resolve(s, pid, key)


def test_item_key_is_stable_and_roundtrips(s: Session, pid: ProjectId, calls: list[bool]) -> None:
    keys = {i["kind"]: curator_items.curator_item_key(i) for i in QUEUE}
    assert keys["finding"] is None and keys["unplaced"] is None
    assert keys["question_link"] == "question_link:Q-1>document:guide"
    for item in QUEUE:
        key = curator_items.curator_item_key(item)
        if key is None:
            continue
        assert " " not in key and "→" not in key
        assert key == curator_items.curator_item_key(dict(item))
        assert curator_items.find_item(s, pid, key) == item
    spaced = _item("master", "docs/my file.md")
    key = curator_items.curator_item_key(spaced)
    assert key == "master:docs/my%20file.md"
    assert curator_items.subject_of(key) == "code:docs/my file.md"


def test_item_key_roundtrips_on_real_queue(s: Session, pid: ProjectId) -> None:
    """Настоящая очередь: дрейф (файла нет) и битая ссылка секции находятся по ключу."""
    keys = [
        k
        for i in curator_items.queue(s, pid, skip_links=False)
        if (k := curator_items.curator_item_key(i)) is not None
    ]
    assert {"drift:guide", "link:guide#setup"} <= set(keys)
    for key in keys:
        assert curator_items.find_item(s, pid, key)["kind"] == key.partition(":")[0]


def test_context_packet(s: Session, pid: ProjectId, calls: list[bool]) -> None:
    target = TargetRef("curator_item", "link:guide#setup")
    lens, info = lenses.resolve_target(s, pid, target)
    packet = lc.build(
        s, pid, lens, info, target, chips=(), policy=POLICY, budget=lc.ContextBudget(50_000)
    )
    items = {i.ref: i for i in packet.items}
    head = items["curator_item:link:guide#setup"].body
    assert "вид: link" in head and "причина link" in head and "cmd guide#setup" in head
    assert "Поставь" in items["section:guide#setup"].body
    (rev,) = [i for i in packet.items if str(i.ref).startswith("revision:")]
    assert "setup" in rev.body
    assert "task:TSK-001" in items
    for budget in (300, 1000):
        small = lc.build(
            s, pid, lens, info, target, chips=(), policy=POLICY, budget=lc.ContextBudget(budget)
        )
        assert sum(i.tokens for i in small.items) <= budget
    # предмет под llm-ignore — пункт в пакет не идёт
    closed = llm_privacy.load_policy(None, extra_ignore=["doc:guide"])
    with pytest.raises(AssistPrivacyError):
        lc.build(s, pid, lens, info, target, chips=(), policy=closed, budget=lc.ContextBudget(1000))


def test_last_revision_diff_is_gated_like_revision_lens(
    s: Session, pid: ProjectId, calls: list[bool]
) -> None:
    """ASI-089: дифф последней ревизии предмета называет закрытый документ — его нет в пакете."""
    doc_service.create(
        s, project_id=pid, doc_key="vault", title="Vault", type=DocumentType.GUIDE,
        status=DocumentStatus.ACTIVE, author=AUTHOR, owner=AUTHOR, reindex=False,
        path="docs/vault.md", sensitivity=Sensitivity.RESTRICTED,
    )  # fmt: skip
    doc = doc_service.get(s, pid, "guide")
    assert doc is not None and doc.row_id is not None
    (sec,) = doc_service.get_sections(s, doc.row_id, project_id=pid)
    assert sec.row_id is not None
    revision_service.write(
        s, project_id=pid, entity_kind=EntityKind.SECTION, entity_id=sec.row_id, author=AUTHOR,
        diff=json.dumps({"to_doc_key": "vault", "note": "ТАЙНА-ДИФФА"}, ensure_ascii=False),
    )  # fmt: skip
    target = TargetRef("curator_item", "link:guide#setup")
    lens, info = lenses.resolve_target(s, pid, target)
    packet = lc.build(
        s, pid, lens, info, target, chips=(), policy=POLICY, budget=lc.ContextBudget(50_000)
    )
    assert "ТАЙНА-ДИФФА" not in lc.render(packet)
    assert "Поставь" in lc.render(packet)  # предмет пункта на месте


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("link:guide#setup", ("link_retarget", "section_patch", "task_create")),
        ("question_link:Q-1>document:guide", ("question_link_retarget", "task_create")),
        ("drift:guide", ("task_create", "question_create")),
        ("master:docs/x.md", ("task_create", "question_create")),
    ],
)
def test_generate_ops_by_item_kind(
    s: Session, pid: ProjectId, calls: list[bool], key: str, expected: tuple[str, ...]
) -> None:
    lens, info = lenses.resolve_target(s, pid, TargetRef("curator_item", key))
    assert lenses.ops_for(lens, info, lens.ops["generate"]) == expected
    assert lenses.ops_for(lens, info, lens.ops["discuss"]) == ()
    assert any(a.mode is AssistMode.DISCUSS for a in lens.actions)


@pytest.mark.parametrize(
    ("key", "ignore"),
    [
        ("question_link:Q-1>document:guide", "doc:guide"),  # цель ссылки закрыта, вопрос — нет
        ("master:docs/guide.md", "docs/guide.md"),  # файл закрыт code-правилом, документ — нет
    ],
)
def test_every_mentioned_ref_is_gated(s: Session, pid: ProjectId, key: str, ignore: str) -> None:
    """Пункт упоминает два источника — закрытый любой из них закрывает пункт целиком."""
    queue = [*QUEUE, _item("master", "docs/guide.md")]
    target = TargetRef("curator_item", key)
    closed = llm_privacy.load_policy(None, extra_ignore=[ignore])
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(curator_service, "next", lambda *_a, **_k: {"priority": queue})
        lens, info = lenses.resolve_target(s, pid, target)
        with pytest.raises(AssistPrivacyError):
            lc.build(
                s, pid, lens, info, target, chips=(), policy=closed,
                budget=lc.ContextBudget(2000),
            )  # fmt: skip
