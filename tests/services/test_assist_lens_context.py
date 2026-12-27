"""ASI-017: пакет контекста линз question и document (RFC 37 §13.4, §14.2, §15.4)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.domain.entities import (
    AssistSessionStatus,
    DocumentStatus,
    DocumentType,
    Priority,
    Sensitivity,
)
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ProjectModel
from cod_doc.services import (
    adr_service,
    context_service,
    doc_service,
    llm_privacy,
    projection_service,
    question_service,
    relation_service,
    story_service,
)
from cod_doc.services.assist_service import lens_context as lc
from cod_doc.services.assist_service import store
from cod_doc.services.assist_service.errors import AssistPrivacyError
from cod_doc.services.assist_service.lens_context import ContextBudget, ContextItem
from cod_doc.services.assist_service.lenses import TargetRef, resolve_target
from tests._json import as_json
from tests._roles import role

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:test"
LONG = "слово " * 400  # 600 токенов
BIG = ContextBudget(12_000)
POLICY = llm_privacy.load_policy(None, extra_ignore=["doc:d/secret"])
REF_GRAMMAR = ("question:", "document:", "section:", "adr:", "assist:")


def _doc(
    s: Session, pid: ProjectId, key: str, sensitivity: Sensitivity = Sensitivity.INTERNAL
) -> None:
    doc = doc_service.create(
        s,
        project_id=pid,
        doc_key=key,
        title=f"Doc {key}",
        type=DocumentType.MODULE_SPEC,
        status=DocumentStatus.ACTIVE,
        author=AUTHOR,
        path=f"{key}.md",
        sensitivity=sensitivity,
        owner=AUTHOR,
        reindex=False,
    )
    assert doc.row_id is not None
    doc_service.add_section(
        s,
        project_id=pid,
        document_id=doc.row_id,
        anchor="intro",
        heading="Intro",
        level=2,
        position=0,
        body="Вводный текст раздела. " * 10,
        author=AUTHOR,
    )


@pytest.fixture
def seeded(engine_with_schema: Any) -> Iterator[tuple[Session, ProjectId]]:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as s:
        p = ProjectModel(slug="p", title="P", root_path="/nonexistent-root", config_json={})
        s.add(p)
        s.flush()
        pid = p.row_id
        for key in ("d/one", "d/secret"):
            _doc(s, pid, key)
        _doc(s, pid, "d/restricted", Sensitivity.RESTRICTED)
        for aid in ("ADR-001", "ADR-002"):
            adr_service.create(
                s,
                project_id=pid,
                title=f"Decision {aid}",
                adr_id=aid,
                context="контекст " + LONG,
                decision="решение",
                author=AUTHOR,
            )
        question_service.create(
            s,
            project_id=pid,
            title="Какой провайдер?",
            question="ЮKassa или CloudPayments?",
            author=AUTHOR,
            question_id="Q-001",
        )
        for to in ("document:d/one", "adr:ADR-001"):
            relation_service.relate(
                s, project_id=pid, from_ref="question:Q-001", type="about", to_ref=to, author=AUTHOR
            )
        yield s, pid


def _packet(
    s: Session,
    pid: ProjectId,
    target: TargetRef,
    chips: Sequence[dict[str, Any]] = (),
    budget: ContextBudget = BIG,
) -> lc.PacketResult:
    lens, info = resolve_target(s, pid, target)
    return lc.build(s, pid, lens, info, target, chips=as_json(chips), policy=POLICY, budget=budget)


def _q(
    s: Session, pid: ProjectId, chips: Sequence[dict[str, Any]] = (), **kw: Any
) -> lc.PacketResult:
    return _packet(s, pid, TargetRef("question", "Q-001"), chips, **kw)


def _by_ref(packet: lc.PacketResult) -> dict[str, ContextItem]:
    return {str(i.ref): i for i in packet.items}


def test_question_packet_has_target_and_relations(seeded: tuple[Session, ProjectId]) -> None:
    s, pid = seeded
    packet = _q(s, pid)
    items = _by_ref(packet)
    assert items["question:Q-001"].source == "target"
    assert items["document:d/one"].source == "lens"
    assert items["adr:ADR-001"].source == "lens"
    for item in packet.items:
        assert str(item.ref).startswith(REF_GRAMMAR)
        assert item.tokens > 0
        assert item.body
    _, info = resolve_target(s, pid, TargetRef("question", "Q-001"))
    assert info.head_revision is not None
    assert items["question:Q-001"].revision == info.head_revision
    assert items["adr:ADR-001"].revision is not None
    assert "Какой провайдер?" in lc.render(packet)


def test_excluded_chip_is_dropped(seeded: tuple[Session, ProjectId]) -> None:
    s, pid = seeded
    chips = [
        {"ref": "adr:ADR-001", "source": "lens", "by": "agent:assist", "excluded": True},
        {"ref": "question:Q-001", "source": "target", "by": "agent:assist", "excluded": True},
    ]
    packet = _q(s, pid, chips)
    assert "adr:ADR-001" not in _by_ref(packet)
    assert "ADR-001" not in lc.render(packet)
    assert "question:Q-001" in _by_ref(packet)  # предмет не снимается
    assert [i.ref for i in packet.excluded] == ["adr:ADR-001"]
    stored = {c["ref"]: c for c in lc.chips_for_storage(packet)}
    assert stored["adr:ADR-001"]["excluded"] is True
    assert "body" not in stored["adr:ADR-001"]


def test_attached_chip_is_added(seeded: tuple[Session, ProjectId]) -> None:
    s, pid = seeded
    chips = [{"ref": "adr:ADR-002", "source": "attached", "by": AUTHOR}]
    item = _by_ref(_q(s, pid, chips))["adr:ADR-002"]
    assert (item.source, item.by) == ("attached", AUTHOR)
    assert "решение" in item.body
    assert "Decision ADR-002" in item.body


def test_ignored_ref_is_refused_not_read(
    seeded: tuple[Session, ProjectId], monkeypatch: pytest.MonkeyPatch
) -> None:
    s, pid = seeded
    relation_service.relate(
        s, project_id=pid, from_ref="question:Q-001", type="about",
        to_ref="document:d/secret", author=AUTHOR,
    )  # fmt: skip
    read: list[str] = []
    real = context_service.context_get

    def spy(session: Session, project_id: ProjectId, kind: str, key: str, *a: Any, **k: Any) -> Any:
        read.append(f"{kind}:{key}")
        return real(session, project_id, kind, key, *a, **k)

    monkeypatch.setattr(context_service, "context_get", spy)
    packet = _q(s, pid)
    assert ("document:d/secret", "llm-ignore") in packet.refused
    assert "document:d/secret" not in read
    assert "document:d/secret" not in _by_ref(packet)
    assert "document:d/one" in read


def test_restricted_document_is_refused(seeded: tuple[Session, ProjectId]) -> None:
    s, pid = seeded
    chips = [{"ref": "document:d/restricted", "source": "attached", "by": AUTHOR}]
    packet = _q(s, pid, chips)
    assert ("document:d/restricted", "restricted") in packet.refused
    assert "document:d/restricted" not in _by_ref(packet)


def test_packet_fits_budget(seeded: tuple[Session, ProjectId]) -> None:
    s, pid = seeded
    packet = _q(s, pid, budget=ContextBudget(200))
    assert packet.truncated is True
    rest = [i for i in packet.items if i.source != "target"]
    assert rest
    assert sum(i.tokens for i in rest) <= 200


def test_secret_in_body_is_masked(seeded: tuple[Session, ProjectId]) -> None:
    s, pid = seeded
    adr_service.create(
        s, project_id=pid, title="Keys", adr_id="ADR-003", author=AUTHOR,
        decision="token = ghp_" + "a1B2c3D4e5" * 4,
    )  # fmt: skip
    chips = [{"ref": "adr:ADR-003", "source": "attached", "by": AUTHOR}]
    packet = _q(s, pid, chips)
    assert packet.masked >= 1
    assert "ghp_a1B2" not in lc.render(packet)


def test_thread_tail_from_past_sessions(seeded: tuple[Session, ProjectId]) -> None:
    s, pid = seeded
    now = datetime.now(UTC)
    past = store.create_session(
        s, pid, kind="question", ref="Q-001", uid=None, lens="question", author=AUTHOR,
        title="прошлая", context=[], now=now,
    )  # fmt: skip
    store.append_message(
        s, past, turn=None, role="user", kind="text", author=AUTHOR,
        body="прошлый вопрос про провайдера", now=now,
    )  # fmt: skip
    past.status = AssistSessionStatus.CLOSED
    s.flush()
    packet = _q(s, pid)
    thread = _by_ref(packet)[f"assist:{past.session_id}"]
    assert "прошлый вопрос про провайдера" in thread.body
    assert thread.source == "lens"


def test_document_packet_includes_selection_and_drift(
    seeded: tuple[Session, ProjectId], monkeypatch: pytest.MonkeyPatch
) -> None:
    s, pid = seeded
    target = TargetRef("document", "d/one", selection="выделенная фраза", anchor="intro")
    monkeypatch.setattr(
        projection_service,
        "detect_drift",
        lambda *_a, **_k: SimpleNamespace(status=projection_service.DriftStatus.EDITED_IN_PLACE),
    )
    packet = _packet(s, pid, target)
    items = _by_ref(packet)
    sel = items["section:d/one#intro"]
    assert (sel.source, sel.body) == ("target", "выделенная фраза")
    assert items["document:d/one"].source == "target"
    assert "Дрейф" in items["document:d/one"].body
    assert "adr:ADR-001" not in items  # связь идёт от вопроса, не от документа
    assert "question:Q-001" in items

    monkeypatch.setattr(
        projection_service,
        "detect_drift",
        lambda *_a, **_k: SimpleNamespace(status=projection_service.DriftStatus.IN_SYNC),
    )
    assert "Дрейф" not in _by_ref(_packet(s, pid, target))["document:d/one"].body


@pytest.mark.parametrize(
    ("key", "reason"), [("d/secret", "llm-ignore"), ("d/restricted", "restricted")]
)
def test_closed_target_document_raises_privacy_error(
    seeded: tuple[Session, ProjectId], key: str, reason: str
) -> None:
    s, pid = seeded
    target = TargetRef("document", key, selection="кусок", anchor="intro")
    with pytest.raises(AssistPrivacyError) as exc:
        _packet(s, pid, target)
    assert (exc.value.ref, exc.value.reason) == (f"document:{key}", reason)


@pytest.mark.parametrize("key", ["d/secret", "d/restricted"])
def test_module_spec_of_closed_document_is_not_embedded(
    seeded: tuple[Session, ProjectId], key: str
) -> None:
    from sqlalchemy import select, update

    from cod_doc.infra.models import DocumentModel, ModuleModel

    s, pid = seeded
    spec = s.scalars(select(DocumentModel).where(DocumentModel.doc_key == key)).one()
    s.add(
        ModuleModel(
            project_id=pid, module_id="M-1", name="Mod", status="active", spec_doc_id=spec.row_id
        )
    )
    s.flush()
    chips = [{"ref": "module:M-1", "source": "attached", "by": AUTHOR}]
    assert "Вводный текст" not in _by_ref(_q(s, pid, chips))["module:M-1"].body
    ok = s.scalars(select(DocumentModel).where(DocumentModel.doc_key == "d/one")).one()
    s.execute(update(ModuleModel).values(spec_doc_id=ok.row_id))
    s.expire_all()
    assert "Вводный текст" in _by_ref(_q(s, pid, chips))["module:M-1"].body


def _story_in_module(s: Session, pid: ProjectId, spec_doc_key: str) -> None:
    story_service.create_section(
        s, project_id=pid, key="mod", title="Mod", responsibility="за склад",
        spec_doc_key=spec_doc_key, author=AUTHOR,
    )  # fmt: skip
    story_service.create(
        s, project_id=pid, story_id="US-001", acted_by=role(s, pid, "dev"), narrative="n",
        priority=Priority.MEDIUM, section_key="mod", author=AUTHOR,
    )  # fmt: skip


def _story_items(s: Session, pid: ProjectId) -> list[ContextItem]:
    """История чипом чужого предмета и самим предметом."""
    chips = [{"ref": "story:US-001", "source": "attached", "by": AUTHOR}]
    return [
        _by_ref(_q(s, pid, chips))["story:US-001"],
        _by_ref(_packet(s, pid, TargetRef("story", "US-001")))["story:US-001"],
    ]


@pytest.mark.parametrize("key", ["d/secret", "d/restricted"])
def test_story_does_not_name_closed_module_spec(
    seeded: tuple[Session, ProjectId], key: str
) -> None:
    s, pid = seeded
    _story_in_module(s, pid, key)
    for item in _story_items(s, pid):
        assert "за склад" in item.body
        assert key not in item.body


def test_story_records_its_module_spec_as_source(seeded: tuple[Session, ProjectId]) -> None:
    """Документ закроют позже — повтор реплики перепроверит его по ``sources``."""
    s, pid = seeded
    _story_in_module(s, pid, "d/one")
    for item in _story_items(s, pid):
        assert "d/one" in item.body
        assert item.sources == ("story:US-001", "document:d/one")


def test_module_records_embedded_spec_as_source(seeded: tuple[Session, ProjectId]) -> None:
    from sqlalchemy import select

    from cod_doc.infra.models import DocumentModel, ModuleModel

    s, pid = seeded
    spec = s.scalars(select(DocumentModel.row_id).where(DocumentModel.doc_key == "d/one")).one()
    s.add(
        ModuleModel(project_id=pid, module_id="M-1", name="Mod", status="active", spec_doc_id=spec)
    )
    s.flush()
    chips = [{"ref": "module:M-1", "source": "attached", "by": AUTHOR}]
    assert _by_ref(_q(s, pid, chips))["module:M-1"].sources == ("module:M-1", "document:d/one")


def test_ready_body_candidate_passes_llm_ignore(seeded: tuple[Session, ProjectId]) -> None:
    """ASI-089: готовое тело не обходит llm-ignore; составные элементы гейтятся при сборке."""
    s, pid = seeded
    closed = lc._Cand("document:d/secret", "lens", lc.AGENT, body="тело")
    assert lc._refusal(s, pid, closed, POLICY) == "llm-ignore"
    task_doc = lc._Cand("task_doc:T-1/notes", "lens", lc.AGENT, body="заметки")
    assert lc._refusal(s, pid, task_doc, POLICY) is None  # сущность БД, как задача
    assert llm_privacy.is_ignored(POLICY, "task_doc:T-1/notes") is False
    comment = lc._Cand("comment:1", "lens", lc.AGENT, body="текст", sources=("document:d/one",))
    assert lc._refusal(s, pid, comment, POLICY) is None
