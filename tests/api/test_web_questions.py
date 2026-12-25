"""OQM-004: web pages for open questions — list, card, write forms."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from cod_doc.api.server import app
from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import (
    DocumentStatus,
    DocumentType,
    QuestionLinkKind,
    QuestionRelation,
)
from cod_doc.domain.entities import Project as ProjectEntity
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import doc_service, question_service, relation_service
from cod_doc.services.project_lookup import require_project_id
from tests._assist_mcp import assist_demo, close_session, open_session, say  # noqa: F401
from tests.api.test_web_assist_proposals import _propose

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

SLUG = "oq-demo"


@pytest.fixture
def q_client(tmp_path: Path, migrate_db):  # type: ignore[no-untyped-def]
    repo = tmp_path / SLUG
    (repo / ".cod-doc").mkdir(parents=True)
    (repo / "pay.py").write_text(
        "import x\n\ndef charge(amount):\n    return amount\n", encoding="utf-8"
    )
    db_path = repo / ".cod-doc" / "state.db"
    migrate_db(db_path)

    entry = ProjectEntry(name=SLUG, path=str(repo))
    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)
    Project(entry).init()

    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        now = datetime.now(UTC)
        proj = ProjectRepository(session).add(
            ProjectEntity(slug=SLUG, title="Demo", root_path=str(repo), config={})
        )
        proj.created = now
        proj.updated = now
        session.flush()
        q = question_service.create(
            session,
            project_id=proj.row_id,
            title="Какой провайдер эквайринга?",
            question="**ЮKassa** или CloudPayments?",
            context="См. ADR-001",
            options=[("ЮKassa", "дешевле"), ("CloudPayments", None)],
            author="human:test",
        )
        doc_service.create(
            session,
            project_id=proj.row_id,
            doc_key="docs/billing",
            title="Billing",
            type=DocumentType.MODULE_SPEC,
            status=DocumentStatus.ACTIVE,
            owner="core",
            author="human:test",
        )
        for kind, ref in (
            (QuestionLinkKind.CODE, "pay.py#charge"),
            (QuestionLinkKind.CODE, "gone.py"),
            (QuestionLinkKind.TASK, "PAY-001"),
            (QuestionLinkKind.DOCUMENT, "docs/billing"),
        ):
            question_service.link(
                session,
                project_id=proj.row_id,
                question_id=q.question_id,
                to_kind=kind,
                to_ref=ref,
                relation=QuestionRelation.ABOUT,
                author="human:test",
            )
        question_service.verify_links(session, project_id=proj.row_id)
        question_service.create(
            session,
            project_id=proj.row_id,
            title="Закрытый",
            question="?",
            author="human:test",
        )
        question_service.drop(
            session,
            project_id=proj.row_id,
            question_id="Q-002",
            resolution="неактуально",
            author="human:test",
        )
    engine.dispose()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        yield client


def test_list_shows_open_by_default_with_counters(q_client) -> None:  # type: ignore[no-untyped-def]
    r = q_client.get(f"/p/{SLUG}/questions")
    assert r.status_code == 200
    assert "Q-001" in r.text
    assert "Q-002" not in r.text
    # WUI-011: строки кита Ledger, открытые — группами
    assert 'data-question-id="Q-001"' in r.text
    assert 'class="l-list question-list"' in r.text
    assert "✗ 2" in r.text  # two broken links on Q-001

    r = q_client.get(f"/p/{SLUG}/questions?status=all")
    assert "Q-002" in r.text
    r = q_client.get(f"/p/{SLUG}/questions?status=bogus")
    assert r.status_code == 200


def test_card_renders_markdown_options_links_and_excerpt(q_client) -> None:  # type: ignore[no-untyped-def]
    r = q_client.get(f"/p/{SLUG}/questions/Q-001")
    assert r.status_code == 200
    assert "<strong>ЮKassa</strong>" in r.text  # markdown in the question body
    assert "дешевле" in r.text
    assert "file not found" in r.text
    assert "task not found" in r.text
    assert f'href="/p/{SLUG}/tasks/PAY-001"' in r.text
    assert "def charge(amount):" in r.text  # code excerpt around the symbol
    assert q_client.get(f"/p/{SLUG}/questions/Q-404").status_code == 404


def test_create_edit_resolve_reopen_via_forms(q_client) -> None:  # type: ignore[no-untyped-def]
    r = q_client.post(
        f"/p/{SLUG}/questions/new",
        data={"title": "Новый", "question": "Что?", "options": "A\n\nB\n", "priority": "high"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == f"/p/{SLUG}/questions/Q-003"

    r = q_client.post(
        f"/p/{SLUG}/questions/Q-003/edit",
        data={"title": "Новый 2", "question": "Что?", "owner": "alice", "priority": "low"},
        follow_redirects=True,
    )
    assert "Новый 2" in r.text
    assert "alice" in r.text

    r = q_client.post(
        f"/p/{SLUG}/questions/Q-003/resolve",
        data={"chosen_option": "2", "by_adr": "ADR-007", "resolution": ""},
        follow_redirects=True,
    )
    assert "q-option q-option-chosen" in r.text
    assert "Вариант 2: <strong>B</strong>" in r.text
    assert f'href="/p/{SLUG}/adr/ADR-007"' in r.text

    r = q_client.post(f"/p/{SLUG}/questions/Q-003/reopen", follow_redirects=True)
    assert "Закрыть с ответом" in r.text


def test_service_error_comes_back_as_alert_not_500(q_client) -> None:  # type: ignore[no-untyped-def]
    r = q_client.post(
        f"/p/{SLUG}/questions/Q-001/resolve",
        data={"resolution": "", "by_adr": "", "chosen_option": ""},
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert "alert-error" in r.text
    assert "resolve needs" in r.text

    r = q_client.post(
        f"/p/{SLUG}/questions/Q-001/links",
        data={"to_kind": "task", "to_ref": "not a task", "relation": "about"},
        follow_redirects=True,
    )
    assert "alert-error" in r.text

    r = q_client.post(f"/p/{SLUG}/questions/Q-404/reopen", follow_redirects=False)
    assert r.status_code == 404


def test_options_and_links_forms(q_client) -> None:  # type: ignore[no-untyped-def]
    q_client.post(f"/p/{SLUG}/questions/Q-001/options", data={"title": "Stripe", "body": "нет RU"})
    q_client.post(f"/p/{SLUG}/questions/Q-001/options/1", data={"op": "update", "title": "ЮKassa+"})
    q_client.post(f"/p/{SLUG}/questions/Q-001/options/2", data={"op": "delete"})
    r = q_client.post(
        f"/p/{SLUG}/questions/Q-001/links",
        data={"to_kind": "code", "to_ref": "pay.py#L3-L4", "relation": "about", "op": "attach"},
        follow_redirects=False,
    )
    assert r.headers["location"].endswith("#links")
    q_client.post(
        f"/p/{SLUG}/questions/Q-001/links",
        data={"to_kind": "code", "to_ref": "gone.py", "relation": "about", "op": "detach"},
    )
    r = q_client.get(f"/p/{SLUG}/questions/Q-001")
    assert "ЮKassa+" in r.text
    assert "<strong>CloudPayments</strong>" not in r.text
    assert "Stripe" in r.text
    assert "gone.py" not in r.text
    assert "pay.py#L3-L4" in r.text


def test_new_form_and_tab(q_client) -> None:  # type: ignore[no-untyped-def]
    r = q_client.get(f"/p/{SLUG}/questions/new")
    assert r.status_code == 200
    assert 'action="/p/oq-demo/questions/new"' in r.text
    r = q_client.post(
        f"/p/{SLUG}/questions/new", data={"title": " ", "question": "x"}, follow_redirects=True
    )
    assert "alert-error" in r.text
    assert f'href="/p/{SLUG}/questions"' in q_client.get(f"/p/{SLUG}").text


def test_document_page_lists_linked_questions(q_client) -> None:  # type: ignore[no-untyped-def]
    r = q_client.get(f"/p/{SLUG}/docs/docs/billing")
    assert r.status_code == 200
    assert 'id="questions"' in r.text
    assert f'href="/p/{SLUG}/questions/Q-001"' in r.text


def test_document_page_lists_question_linked_through_graph(q_client, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """REL-019: связь, записанная ``relate``, видна в блоке «Вопросы», а не только в связях."""
    engine = make_engine(f"sqlite:///{tmp_path / SLUG / '.cod-doc' / 'state.db'}")
    with transactional(make_session_factory(engine)) as session:
        pid = require_project_id(session, SLUG)
        question_service.create(
            session,
            project_id=pid,
            title="Граф?",
            question="?",
            author="human:test",
            question_id="Q-900",
        )
        relation_service.relate(
            session,
            project_id=pid,
            from_ref="question:Q-900",
            type="about",
            to_ref="document:docs/billing",
            author="human:test",
        )
    engine.dispose()
    block = q_client.get(f"/p/{SLUG}/docs/docs/billing").text.partition('id="questions"')[2]
    assert f'href="/p/{SLUG}/questions/Q-900"' in block.partition('id="relations"')[0]


def test_list_tabs_count_every_status_and_keep_filters(q_client) -> None:  # type: ignore[no-untyped-def]
    r = q_client.get(f"/p/{SLUG}/questions?priority=medium")
    assert 'Открытые <span class="l-filter-count">1</span>' in r.text
    assert 'Снятые <span class="l-filter-count">1</span>' in r.text
    assert 'Все <span class="l-filter-count">2</span>' in r.text
    # вкладка статуса не теряет фильтр приоритета
    assert f"/p/{SLUG}/questions?status=all&amp;priority=medium" in r.text
    # подстрока вопроса без markdown-разметки
    assert "ЮKassa или CloudPayments?" in r.text
    assert "**ЮKassa**" not in r.text


def test_card_answer_form_only_while_open_and_edit_flag(q_client) -> None:  # type: ignore[no-untyped-def]
    open_card = q_client.get(f"/p/{SLUG}/questions/Q-001").text
    assert 'id="answer"' in open_card
    assert '<details class="q-edit">' in open_card
    assert '<details class="q-edit" open>' in q_client.get(f"/p/{SLUG}/questions/Q-001?edit=1").text

    dropped = q_client.get(f"/p/{SLUG}/questions/Q-002").text
    assert 'id="answer"' not in dropped
    assert "Снят без ответа" in dropped
    assert "неактуально" in dropped
    assert "Переоткрыть" in dropped


def test_delete_button_removes_question_and_returns_to_list(q_client) -> None:  # type: ignore[no-untyped-def]
    card = q_client.get(f"/p/{SLUG}/questions/Q-001").text
    assert f'action="/p/{SLUG}/questions/Q-001/delete"' in card
    assert "return confirm(" in card

    r = q_client.post(f"/p/{SLUG}/questions/Q-001/delete", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == f"/p/{SLUG}/questions?status=all"

    listing = q_client.get(r.headers["location"]).text
    assert "Q-001" not in listing
    assert "Q-002" in listing
    assert q_client.get(f"/p/{SLUG}/questions/Q-001").status_code == 404
    assert q_client.post(f"/p/{SLUG}/questions/Q-001/delete").status_code == 404


def test_open_questions_group_blocking_first() -> None:
    """WUI-011: вопрос со ссылкой blocks — в первой группе, адресованный смотрящему — во второй."""
    from cod_doc.api.web.pages.questions import _question_groups

    rows = [
        {"question_id": "Q-1", "blocks": 0, "owner": "human:dakh"},
        {"question_id": "Q-2", "blocks": 2, "owner": "human:dakh"},
        {"question_id": "Q-3", "blocks": 0, "owner": None},
    ]
    groups = _question_groups(rows, "human:dakh")
    assert [(g["key"], [r["question_id"] for r in g["rows"]]) for g in groups] == [
        ("blocking", ["Q-2"]),
        ("mine", ["Q-1"]),
        ("rest", ["Q-3"]),
    ]
    # без входа по OIDC группы «вам» нет, пустые группы не показываются
    assert [g["key"] for g in _question_groups(rows, None)] == ["blocking", "rest"]


def test_long_title_steps_down_but_is_not_cut(q_client) -> None:  # type: ignore[no-untyped-def]
    """Правило масштаба 7: заголовок длиннее 120 знаков — кегль на шаг ниже.

    На карточке текст не режется (в списке — line-clamp, здесь — целиком):
    у Restate заголовки вопросов доходят до 468 знаков.
    """
    title = "Кто подтверждает выплату комиссии первым — " + "агентство или партнёр, " * 6
    r = q_client.post(
        f"/p/{SLUG}/questions/new",
        data={"title": title, "question": "Что?", "priority": "high"},
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert 'class="task-hero-title l-title-long"' in r.text
    assert title.strip() in r.text


@pytest.mark.parametrize(("length", "long"), [(120, False), (121, True)])
def test_long_title_threshold_is_120(q_client, length: int, long: bool) -> None:  # type: ignore[no-untyped-def]
    """ai-review #299: граница — ровно 120 знаков, иначе сдвиг порога не ловится."""
    title = ("Вопрос " * 30)[: length - 1] + "?"
    assert len(title) == length
    r = q_client.post(
        f"/p/{SLUG}/questions/new",
        data={"title": title, "question": "Что?", "priority": "low"},
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert ('class="task-hero-title l-title-long"' in r.text) is long


# --- ASI-057: тред и черновик ассистента на странице вопроса ---------------------------


@pytest.fixture
def assist_client(assist_demo: None) -> Iterator[TestClient]:  # noqa: F811
    with TestClient(app, follow_redirects=False) as c:
        yield c


def _section(html: str, marker: str) -> str:
    start = html.index(marker)
    return html[start : html.index("</section>", start)]


def test_question_page_shows_thread_card(assist_client: TestClient) -> None:
    base = datetime.now(UTC) - timedelta(hours=1)
    first = open_session()
    say(first, "user", "text", "первая реплика", at=base)
    say(first, "agent", "step", "question_get Q-001", at=base + timedelta(seconds=1))
    say(first, "agent", "evidence", payload=[{"id": "E1", "ref": "question:Q-001"}],
        at=base + timedelta(seconds=1))  # fmt: skip
    say(first, "agent", "reply", "ответ один", at=base + timedelta(seconds=2))
    close_session(first, "итог первой")
    second = open_session()
    assert second != first
    say(second, "user", "text", "вторая сессия", at=datetime.now(UTC) + timedelta(seconds=1))

    r = assist_client.get("/p/demo/questions/Q-001")
    assert r.status_code == 200, r.text
    card = _section(r.text, 'id="thread"')
    assert "Тред" in card
    assert '<span class="count-chip">4</span>' in card
    texts = ("первая реплика", "ответ один", "итог первой", "вторая сессия")
    order = [card.index(t) for t in texts]
    assert order == sorted(order)
    assert 'data-kind="step"' not in card and 'data-kind="evidence"' not in card
    assert "question_get Q-001" not in card
    assert r.text.index('id="links"') < r.text.index('id="thread"')


def test_question_page_shows_assistant_draft(assist_client: TestClient) -> None:
    args = {
        "title": "CSV для экспорта",
        "context": "Экспорт читают люди. <img src=x onerror=alert(1)>",
        "decision": "CSV.",
    }
    aid = _propose("adr_create", args, ref="question:Q-001")
    r = assist_client.get("/p/demo/questions/Q-001")
    assert r.status_code == 200, r.text
    card = _section(r.text, f'id="draft-{aid}"')
    assert "Черновик ассистента" in card and "CSV для экспорта" in card
    assert "Экспорт читают люди." in card and "Решение" in card
    assert "<img src=x" not in card
    base = f"/p/demo/assist/AS-001/proposals/{aid}"
    assert f'action="{base}/apply"' in card and f'action="{base}/deny"' in card
    assert r.text.index(f'id="draft-{aid}"') < r.text.index('id="options"')


def test_question_page_without_sessions_has_no_thread_card(assist_client: TestClient) -> None:
    r = assist_client.get("/p/demo/questions/Q-001")
    assert r.status_code == 200, r.text
    assert 'id="thread"' not in r.text
    assert "Черновик ассистента" not in r.text
