"""Вердикт LLM о покрытии назначения раздела.

Главное, что здесь проверяется, — не разбор JSON, а инвариант: **ошибка модели
не должна закрывать партицию находок**. Проглоченное исключение оставляет
пустой список вердиктов, сверка считает все пробелы вылеченными и закрывает их.
Ровно так вёл себя прежний `nav_service` (удалён): ловил `Exception` и всё равно писал пустой
результат в кэш, из-за чего «API-ключ не настроен» выглядело как «пробелов
нет».
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text

from cod_doc.config import Config
from cod_doc.domain.entities import DocumentStatus, DocumentType, Sensitivity
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import DocumentModel, ProjectModel
from cod_doc.services import doc_node_intent as intent
from cod_doc.services import doc_tree_service as tree
from cod_doc.services.ai_text import AIBackendError
from cod_doc.services.llm_privacy import load_policy
from tests._json import as_json

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


@pytest.fixture
def session_factory(engine_with_schema):
    return make_session_factory(engine_with_schema)


def _seed_project(session: Session) -> ProjectId:
    now = datetime.now(UTC)
    proj = ProjectModel(slug="p", title="P", root_path="/tmp/p", config_json={})
    proj.created = now
    proj.updated = now
    session.add(proj)
    session.flush()
    assert proj.row_id is not None
    return proj.row_id


def _doc(
    session: Session,
    project_id: ProjectId,
    doc_key: str,
    node_key: str,
    sensitivity: str = "internal",
    preamble: str = "тело документа",
) -> None:
    now = datetime.now(UTC)
    session.add(
        DocumentModel(
            project_id=project_id,
            doc_key=doc_key,
            path=f"{doc_key}.md",
            type=DocumentType.GUIDE.value,
            status=DocumentStatus.ACTIVE.value,
            title=doc_key,
            preamble=preamble,
            created=now,
            last_updated=now,
        )
    )
    session.flush()
    tree.assign(
        session, project_id=project_id, doc_key=doc_key, node_key=node_key, author="human:test"
    )
    # Мимо ORM: метка, которой эта версия не знает, приходит только так.
    session.execute(
        text("UPDATE document SET sensitivity = :s WHERE doc_key = :k"),
        {"s": sensitivity, "k": doc_key},
    )
    session.expire_all()


# ------------------------------------------------------------------ #
# Разбор ответа                                                       #
# ------------------------------------------------------------------ #


def test_parse_strips_the_fence() -> None:
    raw = '```json\n{"verdicts": [{"node_key": "vision", "covers_intent": false}]}\n```'
    verdicts = intent.parse_verdicts(raw)
    assert len(verdicts) == 1
    assert verdicts[0].node_key == "vision"
    assert verdicts[0].covers_intent is False


def test_parse_rejects_garbage() -> None:
    """Мусор — это ошибка, а не пустой список: пустой закрыл бы партицию."""
    with pytest.raises(json.JSONDecodeError):
        intent.parse_verdicts("не json вовсе")


def test_verdict_about_an_unknown_section_is_dropped() -> None:
    """Модель придумывает ключи; находка о несуществующем разделе не закроется
    никогда и будет висеть вечно."""
    verdicts = [intent.Verdict("призрак", False, ["что-то"], "")]
    assert intent.verdicts_to_issues(verdicts, {"vision"}) == []


def test_covered_section_produces_no_issue() -> None:
    verdicts = [intent.Verdict("vision", True, [], "всё хорошо")]
    assert intent.verdicts_to_issues(verdicts, {"vision"}) == []


def test_uncovered_section_becomes_an_issue() -> None:
    verdicts = [intent.Verdict("vision", False, ["нет аудитории", "нет ограничений"], "тонко")]
    issues = intent.verdicts_to_issues(verdicts, {"vision"})
    assert len(issues) == 1
    assert issues[0].code == "NODE-INTENT-AI"
    assert issues[0].scope_id == "vision"
    assert "нет аудитории" in issues[0].body


# ------------------------------------------------------------------ #
# Состав промпта                                                      #
# ------------------------------------------------------------------ #


def test_inbox_is_not_offered_to_the_model(session_factory) -> None:
    """У Инбокса нет назначения — он очередь разбора, а не раздел."""
    with transactional(session_factory) as session:
        pid = _seed_project(session)
        tree.init_tree(session, project_id=pid, author="human:test")
        _doc(session, pid, "docs/VISION", "vision")

        keys = {s["node_key"] for s in intent.collect_sections(session, pid, load_policy(None))}

        assert "inbox" not in keys
        assert "vision" in keys


def test_empty_section_is_not_offered_to_the_model(session_factory) -> None:
    """Вердикт о пустом разделе — пересказ счётчика, а не наблюдение.

    Пустоту уже видят детерминированные правила, и действие у находок одно:
    наполнить раздел. На свежем проекте пусты все разделы разом — без этого
    фильтра первый прогон удвоил бы очередь целиком.
    """
    with transactional(session_factory) as session:
        pid = _seed_project(session)
        tree.init_tree(session, project_id=pid, author="human:test")
        _doc(session, pid, "docs/VISION", "vision")

        keys = {s["node_key"] for s in intent.collect_sections(session, pid, load_policy(None))}

        assert keys == {"vision"}, "спрашивать имеет смысл только о наполненных разделах"


def test_prompt_carries_intent_and_contents(session_factory) -> None:
    with transactional(session_factory) as session:
        pid = _seed_project(session)
        tree.init_tree(session, project_id=pid, author="human:test")
        _doc(session, pid, "docs/VISION", "vision")

        prompt = intent.build_prompt(intent.collect_sections(session, pid, load_policy(None)))

        assert "Назначение:" in prompt
        assert "docs/VISION" in prompt
        assert "(пусто)" not in prompt


# ------------------------------------------------------------------ #
# Запись и главный инвариант                                          #
# ------------------------------------------------------------------ #


def _open_ai_findings(session: Session, project_id: ProjectId) -> list[dict]:
    from cod_doc.services import finding_service

    return [
        as_json(f)
        for f in finding_service.list_findings(session, project_id, status="open")
        if f["source_ref"] == intent.FINDING_SOURCE_REF
    ]


def test_analyze_writes_findings(session_factory, monkeypatch) -> None:
    with transactional(session_factory) as session:
        pid = _seed_project(session)
        tree.init_tree(session, project_id=pid, author="human:test")
        _doc(session, pid, "docs/VISION", "vision")

        monkeypatch.setattr(
            intent,
            "_call_lite_raw",
            lambda *_a, **_k: json.dumps(
                {"verdicts": [{"node_key": "vision", "covers_intent": False, "missing": ["X"]}]}
            ),
        )
        result = intent.analyze(session, project_id=pid, cfg=Config())
        session.flush()

        assert result["issues"] == 1
        assert result["created"] == 1
        assert len(_open_ai_findings(session, pid)) == 1


def test_llm_failure_does_not_close_the_partition(session_factory, monkeypatch) -> None:
    """Ошибка модели обязана дойти до вызывающего.

    Проглоти её — и сверка получит пустой список вердиктов, решит, что все
    пробелы вылечены, и закроет их. Находки должны пережить падение.
    """
    with transactional(session_factory) as session:
        pid = _seed_project(session)
        tree.init_tree(session, project_id=pid, author="human:test")
        _doc(session, pid, "docs/VISION", "vision")

        monkeypatch.setattr(
            intent,
            "_call_lite_raw",
            lambda *_a, **_k: json.dumps(
                {"verdicts": [{"node_key": "vision", "covers_intent": False, "missing": ["X"]}]}
            ),
        )
        intent.analyze(session, project_id=pid, cfg=Config())
        session.flush()
        assert len(_open_ai_findings(session, pid)) == 1

        def _boom(*_a: object, **_k: object) -> str:
            raise AIBackendError("LLM backend not configured")

        monkeypatch.setattr(intent, "_call_lite_raw", _boom)

        with pytest.raises(AIBackendError):
            intent.analyze(session, project_id=pid, cfg=Config())

        assert len(_open_ai_findings(session, pid)) == 1, (
            "падение LLM не имеет права закрывать находки как «вылеченные»"
        )


def test_healed_section_closes_on_the_second_clean_run(session_factory, monkeypatch) -> None:
    with transactional(session_factory) as session:
        pid = _seed_project(session)
        tree.init_tree(session, project_id=pid, author="human:test")
        _doc(session, pid, "docs/VISION", "vision")

        monkeypatch.setattr(
            intent,
            "_call_lite_raw",
            lambda *_a, **_k: json.dumps(
                {"verdicts": [{"node_key": "vision", "covers_intent": False, "missing": ["X"]}]}
            ),
        )
        intent.analyze(session, project_id=pid, cfg=Config())
        session.flush()
        assert len(_open_ai_findings(session, pid)) == 1

        monkeypatch.setattr(
            intent,
            "_call_lite_raw",
            lambda *_a, **_k: json.dumps(
                {"verdicts": [{"node_key": "vision", "covers_intent": True, "missing": []}]}
            ),
        )
        result = intent.analyze(session, project_id=pid, cfg=Config())
        session.flush()

        # Первый чистый прогон не закрывает: вердикт модели субъективен, и
        # пропажа на одном прогоне ещё не значит, что раздел наполнили.
        assert result["resolved"] == 0
        assert result["missed"] == 1
        assert len(_open_ai_findings(session, pid)) == 1, (
            "находка обязана оставаться видимой куратору, пока не подтверждена"
        )

        result = intent.analyze(session, project_id=pid, cfg=Config())
        session.flush()

        assert result["resolved"] == 1
        assert _open_ai_findings(session, pid) == []


def test_nothing_to_ask_still_returns_the_full_shape(session_factory) -> None:
    """Спрашивать не о чем — но ключи те же: CLI и веб печатают `resolved`.

    Партиция при этом НЕ сверяется: пустой набор отпечатков закрыл бы все
    находки модели как «вылеченные», хотя их не рассматривали.
    """
    with transactional(session_factory) as session:
        pid = _seed_project(session)
        tree.init_tree(session, project_id=pid, author="human:test")

        result = intent.analyze(session, project_id=pid, cfg=Config())

        assert result["sections"] == 0
        assert set(result) == {
            "sections",
            "issues",
            "created",
            "updated",
            "resolved",
            "reopened",
            "missed",
            "skipped",
            "unanswered",
        }


def test_flapping_verdict_does_not_churn_events(session_factory, monkeypatch) -> None:
    """Хвостовой вердикт мигает — журнал обязан молчать.

    Замер на живом корпусе: три прогона подряд одним промптом дали
    {architecture, data-model, scenarios} / {architecture, data-model} /
    {architecture, data-model}. Здесь то же чередование в миниатюре: без
    гистерезиса каждая пропажа давала бы `finding.resolved`, а каждое
    возвращение — `finding.reopened`.
    """
    from cod_doc.infra.models import ActivityEventModel

    with transactional(session_factory) as session:
        pid = _seed_project(session)
        tree.init_tree(session, project_id=pid, author="human:test")
        _doc(session, pid, "docs/VISION", "vision")

        def _verdict(covers: bool) -> str:
            return json.dumps(
                {"verdicts": [{"node_key": "vision", "covers_intent": covers, "missing": ["X"]}]}
            )

        for covers in (False, True, False, True):
            monkeypatch.setattr(intent, "_call_lite_raw", lambda *_a, _c=covers, **_k: _verdict(_c))
            intent.analyze(session, project_id=pid, cfg=Config())
            session.flush()

        kinds = [
            e.kind
            for e in session.query(ActivityEventModel).filter(
                ActivityEventModel.kind.like("finding.%")
            )
        ]
        assert "finding.resolved" not in kinds, f"мигающий вердикт закрыл находку: {kinds}"
        assert "finding.reopened" not in kinds, f"мигающий вердикт переоткрыл находку: {kinds}"
        assert len(_open_ai_findings(session, pid)) == 1


# ── Неполный ответ модели ──────────────────────────────────────────────
#
# Промпт требует вердикт на каждый раздел, но это просьба, а не гарантия.
# Молчание о разделе выглядит в точности как «вылечено»: отпечатка нет ни
# там, ни там. Прямой аналог `truncated` из `structure_drift`, где обрезанный
# прогон лишают права закрывать.


def test_answered_nodes_counts_verdicts_not_findings() -> None:
    """Вердикт «покрыто» — тоже высказывание, а молчание — нет."""
    verdicts = [
        intent.Verdict("vision", True, [], ""),
        intent.Verdict("architecture", False, ["X"], ""),
        intent.Verdict("призрак", False, [], ""),
    ]

    answered = intent.answered_nodes(verdicts, {"vision", "architecture", "skills"})

    assert answered == {"vision", "architecture"}, "придуманный ключ и молчание не считаются"


def test_silence_about_a_section_does_not_close_its_finding(session_factory, monkeypatch) -> None:
    """Раздел, о котором модель промолчала, не закрывается и не копит промахи.

    Негативная проверка: убери `unjudged_fingerprints` из `analyze` — и
    находка закроется на втором таком прогоне, хотя вердикта по ней не было
    ни разу.
    """
    with transactional(session_factory) as session:
        pid = _seed_project(session)
        tree.init_tree(session, project_id=pid, author="human:test")
        _doc(session, pid, "docs/VISION", "vision")
        _doc(session, pid, "docs/ARCH", "architecture")

        # Прогон 1: модель видит проблему в обоих разделах.
        monkeypatch.setattr(
            intent,
            "_call_lite_raw",
            lambda *_a, **_k: json.dumps(
                {
                    "verdicts": [
                        {"node_key": "vision", "covers_intent": False, "missing": ["X"]},
                        {"node_key": "architecture", "covers_intent": False, "missing": ["Y"]},
                    ]
                }
            ),
        )
        intent.analyze(session, project_id=pid, cfg=Config())
        session.flush()
        assert len(_open_ai_findings(session, pid)) == 2

        # Прогоны 2 и 3: модель отвечает только про vision и молчит про
        # architecture. Двух промахов подряд хватило бы на закрытие.
        monkeypatch.setattr(
            intent,
            "_call_lite_raw",
            lambda *_a, **_k: json.dumps(
                {"verdicts": [{"node_key": "vision", "covers_intent": False, "missing": ["X"]}]}
            ),
        )
        intent.analyze(session, project_id=pid, cfg=Config())
        session.flush()
        result = intent.analyze(session, project_id=pid, cfg=Config())
        session.flush()

        assert result["unanswered"] == 1, "неполный ответ обязан быть виден снаружи"
        assert result["skipped"] == 1
        keys = {f["payload"]["scope_id"] for f in _open_ai_findings(session, pid)}
        assert keys == {"vision", "architecture"}, (
            "молчание о разделе закрыло его находку — прогон её не рассматривал"
        )


def test_verdict_covered_still_closes(session_factory, monkeypatch) -> None:
    """Обратная сторона: явное «покрыто» закрывает, как и раньше.

    Без этого кейса правка выродилась бы в «никогда ничего не закрываем».
    """
    with transactional(session_factory) as session:
        pid = _seed_project(session)
        tree.init_tree(session, project_id=pid, author="human:test")
        _doc(session, pid, "docs/VISION", "vision")

        monkeypatch.setattr(
            intent,
            "_call_lite_raw",
            lambda *_a, **_k: json.dumps(
                {"verdicts": [{"node_key": "vision", "covers_intent": False, "missing": ["X"]}]}
            ),
        )
        intent.analyze(session, project_id=pid, cfg=Config())
        session.flush()

        monkeypatch.setattr(
            intent,
            "_call_lite_raw",
            lambda *_a, **_k: json.dumps(
                {"verdicts": [{"node_key": "vision", "covers_intent": True, "missing": []}]}
            ),
        )
        intent.analyze(session, project_id=pid, cfg=Config())
        session.flush()
        result = intent.analyze(session, project_id=pid, cfg=Config())
        session.flush()

        assert result["unanswered"] == 0
        assert _open_ai_findings(session, pid) == []


# ------------------------------------------------------------------ #
# Закрытые документы (DEBT-093)                                       #
# ------------------------------------------------------------------ #


def _capture(prompts: list[str], covers: bool) -> object:
    def _reply(prompt: str, *_a: object, **_k: object) -> str:
        prompts.append(prompt)
        verdict = {"node_key": "vision", "covers_intent": covers, "missing": ["X"]}
        return json.dumps({"verdicts": [verdict]})

    return _reply


@pytest.mark.parametrize(
    "label", [Sensitivity.RESTRICTED.value, "top-secret", "doc:docs/PRIVATE", "docs/PRIVATE.md"]
)
def test_closed_document_is_counted_but_not_shown(session_factory, monkeypatch, label) -> None:
    cfg = Config()
    if "PRIVATE" in label:
        cfg.privacy.ignore = {"p": [label]}
        label = Sensitivity.INTERNAL.value
    prompts: list[str] = []
    monkeypatch.setattr(intent, "_call_lite_raw", _capture(prompts, covers=True))
    with transactional(session_factory) as session:
        pid = _seed_project(session)
        tree.init_tree(session, project_id=pid, author="human:test")
        _doc(session, pid, "docs/OPEN", "vision")
        _doc(session, pid, "docs/PRIVATE", "vision", sensitivity=label)

        intent.analyze(session, project_id=pid, cfg=cfg)

    (prompt,) = prompts
    assert "docs/OPEN" in prompt
    assert "PRIVATE" not in prompt
    assert prompt.count("тело документа") == 1, "преамбула закрытого документа ушла в промпт"
    assert "Документы (2):" in prompt
    assert "(закрытых документов: 1)" in prompt


def test_section_of_closed_documents_is_neither_asked_nor_healed(
    session_factory, monkeypatch
) -> None:
    """Документы раздела закрыли: судить о нём нельзя, прежняя находка остаётся как есть."""
    prompts: list[str] = []
    monkeypatch.setattr(intent, "_call_lite_raw", _capture(prompts, covers=False))
    with transactional(session_factory) as session:
        pid = _seed_project(session)
        tree.init_tree(session, project_id=pid, author="human:test")
        _doc(session, pid, "docs/VISION", "vision")
        _doc(session, pid, "docs/ARCH", "architecture")
        intent.analyze(session, project_id=pid, cfg=Config())
        assert [f["scope_id"] for f in _payloads(session, pid)] == ["vision"]

        session.execute(
            text("UPDATE document SET sensitivity = 'restricted' WHERE doc_key = 'docs/VISION'")
        )
        session.expire_all()
        prompts.clear()
        runs = [
            intent.analyze(session, project_id=pid, cfg=Config())
            for _ in range(intent.CLOSE_AFTER_MISSES)
        ]

        assert len(prompts) == len(runs)
        assert all("## architecture" in p for p in prompts)
        assert not any("## vision" in p or "docs/VISION" in p for p in prompts)
        assert [(r["sections"], r["skipped"]) for r in runs] == [(1, 1)] * len(runs)
        assert not any(r["updated"] or r["reopened"] or r["resolved"] for r in runs)
        assert [f["scope_id"] for f in _payloads(session, pid)] == ["vision"]


def _payloads(session: Session, project_id: ProjectId) -> list[dict]:
    return [f["payload"] for f in _open_ai_findings(session, project_id)]


def test_secret_on_the_cut_does_not_reach_the_prompt(session_factory) -> None:
    """DEBT-101: преамбула обрезается после маски, начало секрета не остаётся."""
    head = "аб " * 60 + "ключ "
    assert len(head) < 200 < len(head) + 20
    with transactional(session_factory) as session:
        pid = _seed_project(session)
        tree.init_tree(session, project_id=pid, author="human:test")
        _doc(session, pid, "docs/OPEN", "vision", preamble=f"{head}{'AKIA' + 'Q' * 16} хвост")

        prompt = intent.build_prompt(intent.collect_sections(session, pid, load_policy(None)))

    assert "ключ [masked:" in prompt
    assert "AKIA" not in prompt
