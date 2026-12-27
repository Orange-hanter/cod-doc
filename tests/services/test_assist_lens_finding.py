"""ASI-072: линза ``finding`` — находка, её предмет и операции (RFC 37 §14.2, §22)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.domain.entities import DocumentStatus, DocumentType, Sensitivity
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ProjectModel
from cod_doc.services import curator_service, doc_service, finding_service, llm_privacy
from cod_doc.services.assist_service import TargetRef, lenses
from cod_doc.services.assist_service import lens_context as lc
from cod_doc.services.assist_service.errors import AssistPrivacyError, AssistTargetError
from cod_doc.services.finding_service import FindingSeed
from tests._json import as_json

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:alice"
POLICY = llm_privacy.load_policy(None)


@pytest.fixture
def factory(engine_with_schema: Any) -> sessionmaker[Session]:
    return make_session_factory(engine_with_schema)


@pytest.fixture
def pid(factory: sessionmaker[Session], tmp_path: Any) -> int:
    with transactional(factory) as s:
        p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
        s.add(p)
        s.flush()
        doc_service.create(
            s, project_id=p.row_id, doc_key="guide", title="Guide", type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE, author=AUTHOR, owner=AUTHOR, reindex=False,
            path="docs/guide.md",
        )  # fmt: skip
        seed = FindingSeed(
            fingerprint="fp1", source="ai_review", title="Устаревший пример", severity="major",
            kind="stale", body="Пример ссылается на удалённый флаг.", path="docs/guide.md",
            line=12, payload={"scope_kind": "node", "scope_id": "guides"},
        )  # fmt: skip
        for run in ("r1", "r2"):  # второй прогон поднимает times_seen
            finding_service.ingest_findings(s, project_id=p.row_id, source_run_id=run, seeds=[seed])
        return p.row_id


@pytest.fixture
def s(factory: sessionmaker[Session], pid: ProjectId) -> Iterator[Session]:
    with transactional(factory) as session:
        yield session


def _uid(s: Session, pid: ProjectId) -> str:
    return str(finding_service.list_findings(s, pid)[0]["finding_uid"])


def test_context_and_ops(s: Session, pid: ProjectId) -> None:
    uid = _uid(s, pid)
    target = TargetRef("finding", uid)
    lens, info = lenses.resolve_target(s, pid, target)
    assert (lens.name, info.ref, info.graph_ref, info.state) == (
        "finding", uid, f"finding:{uid}", "open",
    )  # fmt: skip
    packet = lc.build(
        s, pid, lens, info, target, chips=(), policy=POLICY, budget=lc.ContextBudget(50_000)
    )
    items = {i.ref: i for i in packet.items}
    body = items[f"finding:{uid}"].body
    assert "Пример ссылается на удалённый флаг." in body
    assert "times_seen: 2" in body and "path: docs/guide.md" in body and "line: 12" in body
    assert "guides" in body  # раздел дерева из payload
    assert "document:guide" in items  # предмет находки
    assert lenses.ops_for(lens, info, lens.ops["generate"]) == (
        "task_create", "finding_dismiss", "question_create",
    )  # fmt: skip

    closed = llm_privacy.load_policy(None, extra_ignore=["doc:guide"])
    with pytest.raises(AssistPrivacyError):
        lc.build(s, pid, lens, info, target, chips=(), policy=closed, budget=lc.ContextBudget(999))

    finding_service.dismiss_finding(s, project_id=pid, finding_uid=uid, author=AUTHOR, reason="—")
    lens, info = lenses.resolve_target(s, pid, target)
    assert info.state == "dismissed"
    assert lenses.ops_for(lens, info, lens.ops["generate"]) == ()


def test_curator_next_is_called_without_links_walk(
    s: Session, pid: ProjectId, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Обход секций корпуса (``skip_links=False``) — только для пункта ``link``."""
    real = curator_service.next
    calls: list[bool] = []

    def spy(*a: Any, skip_links: bool = False, **kw: Any) -> dict[str, Any]:
        calls.append(skip_links)
        return as_json(real(*a, skip_links=skip_links, **kw))

    monkeypatch.setattr(curator_service, "next", spy)
    drift = TargetRef("curator_item", "drift:guide")  # файла docs/guide.md на диске нет
    lens, info = lenses.resolve_target(s, pid, drift)
    lc.build(s, pid, lens, info, drift, chips=(), policy=POLICY, budget=lc.ContextBudget(2000))
    assert calls and all(calls), calls
    calls.clear()
    with pytest.raises(AssistTargetError, match="пункт очереди закрыт"):  # битых ссылок нет
        lenses.resolve_target(s, pid, TargetRef("curator_item", "link:guide"))
    assert calls == [False]


def test_finding_code_rule_gates_document_path(s: Session, pid: ProjectId) -> None:
    """Путь находки — документ; правило llm-ignore на сам файл тоже закрывает находку."""
    target = TargetRef("finding", _uid(s, pid))
    lens, info = lenses.resolve_target(s, pid, target)
    closed = llm_privacy.load_policy(None, extra_ignore=["docs/guide.md"])
    with pytest.raises(AssistPrivacyError):
        lc.build(s, pid, lens, info, target, chips=(), policy=closed, budget=lc.ContextBudget(999))


def test_finding_without_path_gates_bare_ignored_filename(s: Session, pid: ProjectId) -> None:
    """Имя файла без каталога (``secrets.md``) под llm-ignore — тоже источник находки."""
    seed = FindingSeed(
        fingerprint="fp-bare", source="routine", title="Файл", severity="minor",
        body="Сверь secrets.md с корпусом.",
    )  # fmt: skip
    finding_service.ingest_findings(s, project_id=pid, source_run_id="r4", seeds=[seed])
    (f,) = [f for f in finding_service.list_findings(s, pid) if not f["path"]]
    target = TargetRef("finding", str(f["finding_uid"]))
    lens, info = lenses.resolve_target(s, pid, target)
    closed = llm_privacy.load_policy(None, extra_ignore=["secrets.md"])
    with pytest.raises(AssistPrivacyError):
        lc.build(s, pid, lens, info, target, chips=(), policy=closed, budget=lc.ContextBudget(999))
    lc.build(s, pid, lens, info, target, chips=(), policy=POLICY, budget=lc.ContextBudget(999))


@pytest.mark.parametrize("name", ["config/.env", ".env.local", "../secrets/x"])
def test_finding_without_path_gates_dotfiles_and_parent_segments(
    s: Session, pid: ProjectId, name: str
) -> None:
    """Файлы с точкой в начале и путь с ``..`` (is_ignored закрывает его всегда) — источники."""
    seed = FindingSeed(
        fingerprint=f"fp-{name}", source="routine", title="Файл", severity="minor",
        body=f"Сверь «{name}», с корпусом.",
    )  # fmt: skip
    finding_service.ingest_findings(s, project_id=pid, source_run_id="r5", seeds=[seed])
    (f,) = [f for f in finding_service.list_findings(s, pid) if not f["path"]]
    target = TargetRef("finding", str(f["finding_uid"]))
    lens, info = lenses.resolve_target(s, pid, target)
    closed = llm_privacy.load_policy(None, extra_ignore=["config/.env", ".env.local"])
    with pytest.raises(AssistPrivacyError):
        lc.build(s, pid, lens, info, target, chips=(), policy=closed, budget=lc.ContextBudget(999))


@pytest.mark.parametrize(
    "body",
    [
        "path=config/.env",
        "см. “.env.local”",
        "путь —../secrets/x…",
        "индекс |MASTER.md| устарел",
        "дубль (vault).",
        "дубль docs/vault.md!",
    ],
)
def test_finding_names_glued_to_punctuation_are_gated(
    s: Session, pid: ProjectId, body: str
) -> None:
    """Имя файла или ключ закрытого документа вплотную к знакам препинания — тоже источник."""
    doc_service.create(
        s, project_id=pid, doc_key="vault", title="Vault", type=DocumentType.GUIDE,
        status=DocumentStatus.ACTIVE, author=AUTHOR, owner=AUTHOR, reindex=False,
        path="docs/vault.md", sensitivity=Sensitivity.RESTRICTED,
    )  # fmt: skip
    seed = FindingSeed(
        fingerprint="fp-glued", source="routine", title="Т", severity="minor", body=body
    )
    finding_service.ingest_findings(s, project_id=pid, source_run_id="r6", seeds=[seed])
    (f,) = [f for f in finding_service.list_findings(s, pid) if not f["path"]]
    target = TargetRef("finding", str(f["finding_uid"]))
    lens, info = lenses.resolve_target(s, pid, target)
    closed = llm_privacy.load_policy(None, extra_ignore=["config/.env", ".env.local", "MASTER.md"])
    with pytest.raises(AssistPrivacyError):
        lc.build(s, pid, lens, info, target, chips=(), policy=closed, budget=lc.ContextBudget(999))


@pytest.mark.parametrize("name", ["docs/a+b.md", "notes/@private.md", "dir with space/secret.md"])
def test_finding_names_outside_word_alphabet_are_gated(
    s: Session, pid: ProjectId, name: str
) -> None:
    """Путь с ``+``, ``@`` или пробелом под правилом llm-ignore — тоже источник находки."""
    seed = FindingSeed(
        fingerprint="fp-alpha", source="routine", title="Т", severity="minor",
        body=f"Сверь {name} с корпусом.",
    )  # fmt: skip
    finding_service.ingest_findings(s, project_id=pid, source_run_id="r7", seeds=[seed])
    (f,) = [f for f in finding_service.list_findings(s, pid) if not f["path"]]
    target = TargetRef("finding", str(f["finding_uid"]))
    lens, info = lenses.resolve_target(s, pid, target)
    closed = llm_privacy.load_policy(None, extra_ignore=[name])
    with pytest.raises(AssistPrivacyError):
        lc.build(s, pid, lens, info, target, chips=(), policy=closed, budget=lc.ContextBudget(999))
    lc.build(s, pid, lens, info, target, chips=(), policy=POLICY, budget=lc.ContextBudget(999))


def test_finding_without_path_gates_documents_named_in_body(s: Session, pid: ProjectId) -> None:
    """ASI-089: находка рутины без path называет закрытый документ в тексте или payload."""
    doc_service.create(
        s, project_id=pid, doc_key="vault", title="Vault", type=DocumentType.GUIDE,
        status=DocumentStatus.ACTIVE, author=AUTHOR, owner=AUTHOR, reindex=False,
        path="docs/vault.md", sensitivity=Sensitivity.RESTRICTED,
    )  # fmt: skip
    seeds = [
        FindingSeed(fingerprint="fp-body", source="routine", title="Индексы", severity="minor",
                    body="Безымянные индексы: guide, vault."),
        FindingSeed(fingerprint="fp-pay", source="routine", title="Раздел", severity="minor",
                    body="Без роли.", payload={"scope_kind": "document", "doc_key": "vault"}),
    ]  # fmt: skip
    finding_service.ingest_findings(s, project_id=pid, source_run_id="r3", seeds=seeds)
    pathless = [f for f in finding_service.list_findings(s, pid) if not f["path"]]
    assert len(pathless) == len(seeds)
    for f in pathless:
        target = TargetRef("finding", str(f["finding_uid"]))
        lens, info = lenses.resolve_target(s, pid, target)
        with pytest.raises(AssistPrivacyError):
            lc.build(
                s, pid, lens, info, target, chips=(), policy=POLICY, budget=lc.ContextBudget(999)
            )
