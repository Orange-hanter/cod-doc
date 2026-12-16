"""ADO-143 / ADO-140: секции на списке Stories и сортировка карточек.

До этого секция выводилась из прозы нарратива, на русском корпусе не выводилась
никогда, и все истории висели в одной корзине «Unsorted». Сортировки не было
вовсе: ``?sort=`` роут не читал.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest

from cod_doc.domain.entities import Priority, UserStoryStatus
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.models import DocumentModel
from cod_doc.services import story_service
from tests._roles import role

from .test_web_stories import stories_client  # noqa: F401 — переиспользуем фикстуру


def _seed(entry, project_db_id, rows, sections=()):  # type: ignore[no-untyped-def]
    """rows: (story_id, роль исполнителя, narrative, priority, status, section_key|None).

    ADO-162: ``dispose`` в ``finally``. Падение внутри сидинга (а сидинг
    зовёт валидацию и может законно упасть) оставляло открытый хэндл
    SQLite на весь прогон — и следующий кейс спотыкался уже не о свою
    причину.
    """
    engine = make_engine(f"sqlite:///{entry.cod_doc_dir / 'state.db'}")
    try:
        _seed_rows(engine, project_db_id, rows, sections)
    finally:
        engine.dispose()


def _seed_rows(engine, project_db_id, rows, sections):  # type: ignore[no-untyped-def]
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        for key, title in sections:
            story_service.create_section(
                session, project_id=project_db_id, key=key, title=title, author="human:test"
            )
        for sid, persona, narrative, priority, status, section_key in rows:
            story_service.create(
                session,
                project_id=project_db_id,
                story_id=sid,
                acted_by=role(session, project_db_id, persona),
                narrative=narrative,
                priority=priority,
                author="human:test",
                status=status,
            )
            if section_key:
                story_service.assign_section(
                    session,
                    project_id=project_db_id,
                    story_id=sid,
                    key=section_key,
                    author="human:test",
                )


RU = "Как управляющий, я хочу X, чтобы Y"


def test_stored_sections_replace_the_unsorted_bucket(stories_client) -> None:  # noqa: F811
    client, entry, pid, _ = stories_client
    _seed(
        entry,
        pid,
        [
            ("US-001", "Управляющий", RU, Priority.HIGH, UserStoryStatus.READY, "module-1"),
            ("US-002", "Финконтролёр", RU, Priority.LOW, UserStoryStatus.READY, "module-2"),
        ],
        sections=[("module-1", "Управление запасами"), ("module-2", "Закупки")],
    )

    r = client.get(f"/p/{entry.name}/stories?group_by=section")
    assert r.status_code == 200
    # Человеческие названия, а не «Section 1».
    assert "Управление запасами" in r.text
    assert "Закупки" in r.text
    assert "Unsorted" not in r.text


def test_story_without_section_lands_in_no_section_bucket(stories_client) -> None:  # noqa: F811
    client, entry, pid, _ = stories_client
    _seed(entry, pid, [("US-003", "Гость", RU, Priority.LOW, UserStoryStatus.DRAFT, None)])

    r = client.get(f"/p/{entry.name}/stories?group_by=section")
    assert r.status_code == 200
    assert "No section" in r.text
    assert "Unsorted" not in r.text


def test_sections_render_in_registry_order(stories_client) -> None:  # noqa: F811
    """Порядок групп — по position секции, а не по алфавиту ключа."""
    client, entry, pid, _ = stories_client
    _seed(
        entry,
        pid,
        [
            ("US-001", "A", RU, Priority.HIGH, UserStoryStatus.READY, "zebra"),
            ("US-002", "B", RU, Priority.HIGH, UserStoryStatus.READY, "alpha"),
        ],
        # zebra заведена первой, значит position=1 и она должна быть выше alpha.
        sections=[("zebra", "Первая секция"), ("alpha", "Вторая секция")],
    )

    r = client.get(f"/p/{entry.name}/stories?group_by=section")
    assert r.text.index("Первая секция") < r.text.index("Вторая секция")


@pytest.mark.parametrize("sort_key", ["id", "priority", "status", "updated"])
def test_sort_param_is_accepted(stories_client, sort_key: str) -> None:  # noqa: F811
    client, entry, pid, _ = stories_client
    _seed(entry, pid, [("US-001", "A", RU, Priority.LOW, UserStoryStatus.DRAFT, None)])
    r = client.get(f"/p/{entry.name}/stories?sort={sort_key}")
    assert r.status_code == 200


def test_sort_by_priority_puts_critical_first(stories_client) -> None:  # noqa: F811
    client, entry, pid, _ = stories_client
    _seed(
        entry,
        pid,
        [
            ("US-001", "Low one", RU, Priority.LOW, UserStoryStatus.READY, None),
            ("US-002", "Critical one", RU, Priority.CRITICAL, UserStoryStatus.READY, None),
        ],
    )

    default = client.get(f"/p/{entry.name}/stories?group_by=none")
    assert default.text.index("US-001") < default.text.index("US-002")

    by_prio = client.get(f"/p/{entry.name}/stories?group_by=none&sort=priority")
    assert by_prio.text.index("US-002") < by_prio.text.index("US-001")


def test_unknown_sort_falls_back_to_id(stories_client) -> None:  # noqa: F811
    client, entry, pid, _ = stories_client
    _seed(
        entry,
        pid,
        [
            ("US-001", "A", RU, Priority.LOW, UserStoryStatus.READY, None),
            ("US-002", "B", RU, Priority.CRITICAL, UserStoryStatus.READY, None),
        ],
    )
    r = client.get(f"/p/{entry.name}/stories?group_by=none&sort=nonsense")
    assert r.status_code == 200
    assert r.text.index("US-001") < r.text.index("US-002")


def test_group_toggle_keeps_sort_and_vice_versa(stories_client) -> None:  # noqa: F811
    """Смена Group не должна сбрасывать Sort — ссылки несут оба параметра."""
    client, entry, pid, _ = stories_client
    _seed(entry, pid, [("US-001", "A", RU, Priority.LOW, UserStoryStatus.DRAFT, None)])

    # Group → Sort: при ?sort=priority строку несёт только ссылка Group
    # «Persona» — у кнопок Sort в параметрах нет group_by.
    r = client.get(f"/p/{entry.name}/stories?sort=priority")
    assert "group_by=persona&amp;sort=priority" in r.text

    # Sort → Group: при ?group_by=persona ту же строку даёт кнопка Sort
    # «priority» — хелпер ставит чужие параметры первыми, затем sort (WUI-006).
    r2 = client.get(f"/p/{entry.name}/stories?group_by=persona")
    assert "group_by=persona&amp;sort=priority" in r2.text


def test_status_chips_count_and_filter(stories_client) -> None:  # noqa: F811
    """COR-033: чип — счётчик и фильтр; счётчики от фильтра не зависят, порядок — путь истории."""
    client, entry, pid, _ = stories_client
    _seed(
        entry,
        pid,
        [
            ("US-001", "A", RU, Priority.HIGH, UserStoryStatus.READY, None),
            ("US-002", "B", RU, Priority.HIGH, UserStoryStatus.DRAFT, None),
        ],
    )

    def page(query: str = "") -> tuple[list[tuple[str, str]], bool, bool]:
        text = client.get(f"/p/{entry.name}/stories{query}").text
        chips = re.findall(r'class="l-filter[^>]*>([^<]+) <span class="l-filter-count">(\d+)', text)
        return chips, 'data-story-id="US-001"' in text, 'data-story-id="US-002"' in text

    chips = [("все", "2"), ("черновик", "1"), ("готова к работе", "1")]
    assert page() == (chips, True, True)
    assert page("?status=ready") == (chips, True, False)
    assert page("?status=in_review") == (chips, False, False)
    by_status = client.get(f"/p/{entry.name}/stories?group_by=none&sort=status").text
    assert by_status.index('data-story-id="US-002"') < by_status.index('data-story-id="US-001"')


def test_russian_narrative_now_renders_want_and_so_that(stories_client) -> None:  # noqa: F811
    """ADO-144: карточка перестала быть сырым абзацем на русском корпусе."""
    client, entry, pid, _ = stories_client
    _seed(
        entry,
        pid,
        [
            (
                "US-001",
                "Управляющий",
                "Как управляющий, я хочу получать алёрты, чтобы избегать стоп-листов",
                Priority.HIGH,
                UserStoryStatus.READY,
                None,
            )
        ],
    )
    r = client.get(f"/p/{entry.name}/stories")
    assert "Хочет" in r.text
    assert "получать алёрты" in r.text
    assert "избегать стоп-листов" in r.text


# ── PER-009: группировка по рёбрам acted_by/concerns, порядок групп, теги ──


def _seed_catalog(entry, project_db_id, personas, edges, tags=()):  # type: ignore[no-untyped-def]
    """personas: (key, title, kind); edges: (story_id, acted_by, concerns); tags: (story_id, [tag])."""
    from cod_doc.services import persona_service

    engine = make_engine(f"sqlite:///{entry.cod_doc_dir / 'state.db'}")
    try:
        with transactional(make_session_factory(engine)) as session:
            for key, title, kind in personas:
                persona_service.create(
                    session,
                    project_id=project_db_id,
                    key=key,
                    title=title,
                    kind=kind,
                    author="human:test",
                )
            for sid, acted_by, concerns in edges:
                story_service.set_personas(
                    session,
                    project_id=project_db_id,
                    story_id=sid,
                    acted_by=acted_by,
                    concerns=concerns,
                    author="human:test",
                )
            for sid, story_tags in tags:
                story_service.set_tags(
                    session,
                    project_id=project_db_id,
                    story_id=sid,
                    tags=story_tags,
                    author="human:test",
                )
    finally:
        engine.dispose()


def _labels(html: str) -> list[str]:
    return re.findall(r'class="l-group-title"[^>]*>([^<]+)<', html)


def _group_html(html: str, label: str) -> str:
    """Разметка одной группы: от её заголовка до следующего."""
    start = html.index(f'title="{label}">{label}<')
    end = html.find('class="l-group-title"', start + 1)
    return html[start : end if end != -1 else len(html)]


_PERSONAS = [
    ("manager", "Управляющий", "human"),
    ("staff", "Сотрудник", "human"),
    ("anyone", "Любой пользователь", "everyone"),
    ("system", "Система", "system"),
]


def _seed_board(entry, pid) -> None:  # type: ignore[no-untyped-def]
    rows = [(f"US-00{i}", "x", RU, Priority.LOW, UserStoryStatus.DRAFT, None) for i in range(1, 6)]
    _seed(entry, pid, rows)
    _seed_catalog(
        entry,
        pid,
        _PERSONAS,
        [
            ("US-001", ["manager"], ["staff"]),
            ("US-002", ["staff"], []),
            ("US-003", ["staff"], []),
            ("US-004", ["anyone"], []),
            ("US-005", ["system"], ["manager"]),
        ],
    )


def test_persona_group_by_edges_with_concerns_mark(stories_client) -> None:  # noqa: F811
    client, entry, pid, _ = stories_client
    _seed_board(entry, pid)
    html = client.get(f"/p/{entry.name}/stories?group_by=persona").text

    assert html.count('data-story-id="US-001"') == 2
    staff = _group_html(html, "Сотрудник")
    assert 'data-story-id="US-001"' in staff
    assert "касается" in staff.split('data-story-id="US-001"')[1].split("</article>")[0]
    manager = _group_html(html, "Управляющий")
    # Правило системы видно в группе адресата с пометкой.
    assert 'data-story-id="US-005"' in manager
    assert "правило системы" in manager.split('data-story-id="US-005"')[1].split("</article>")[0]
    # Строка `persona` у истории с рёбрами не рисуется — вместо неё чип.
    assert 'class="story-role story-role-' in html


def test_persona_actors_only_hides_concerns(stories_client) -> None:  # noqa: F811
    client, entry, pid, _ = stories_client
    _seed_board(entry, pid)
    html = client.get(f"/p/{entry.name}/stories?group_by=persona&actors_only=1").text
    assert html.count('data-story-id="US-001"') == 1
    assert 'data-story-id="US-001"' not in _group_html(html, "Сотрудник")
    assert 'data-story-id="US-005"' not in _group_html(html, "Управляющий")


def test_persona_group_order_pins_everyone_and_system(stories_client) -> None:  # noqa: F811
    """По числу историй-исполнителей; everyone первой, система последней и свёрнутой."""
    client, entry, pid, _ = stories_client
    _seed_board(entry, pid)
    html = client.get(f"/p/{entry.name}/stories?group_by=persona").text
    # Сотрудник — исполнитель в 2 историях, Управляющий — в 1.
    assert _labels(html) == ["Любой пользователь", "Сотрудник", "Управляющий", "Система"]
    head = html[html.rfind("<details", 0, html.index('title="Система"')) :]
    assert " open" not in head.split(">", 1)[0]
    assert (
        " open"
        in html[html.rfind("<details", 0, html.index('title="Сотрудник"')) :].split(">", 1)[0]
    )
    # «Система» < «Сотрудник» по алфавиту, но группа правил всё равно последняя.
    titled = client.get(f"/p/{entry.name}/stories?group_by=persona&group_order=title").text
    assert _labels(titled) == ["Любой пользователь", "Сотрудник", "Управляющий", "Система"]


def test_persona_group_order_by_count_vs_title(stories_client) -> None:  # noqa: F811
    client, entry, pid, _ = stories_client
    _seed(
        entry,
        pid,
        [(f"US-00{i}", "x", RU, Priority.LOW, UserStoryStatus.DRAFT, None) for i in range(1, 4)],
    )
    _seed_catalog(
        entry,
        pid,
        [("a", "Агентство", "human"), ("b", "Бухгалтер", "human")],
        [("US-001", ["a"], []), ("US-002", ["b"], []), ("US-003", ["b"], ["a"])],
    )
    by_count = client.get(f"/p/{entry.name}/stories?group_by=persona").text
    assert _labels(by_count) == ["Бухгалтер", "Агентство"]
    by_title = client.get(f"/p/{entry.name}/stories?group_by=persona&group_order=title").text
    assert _labels(by_title) == ["Агентство", "Бухгалтер"]
    # Ссылки порядка и «только исполнитель» несут sort и group_by.
    page = client.get(f"/p/{entry.name}/stories?group_by=persona&sort=priority").text
    assert "group_by=persona&amp;sort=priority&amp;group_order=title" in page
    assert "group_by=persona&amp;sort=priority&amp;actors_only=1" in page


def test_story_without_actor_lands_in_no_role_group(stories_client) -> None:  # noqa: F811
    """PER-015: текста роли нет — история без рёбер в группе «Без роли», а не в пустой."""
    from sqlalchemy import delete, select

    from cod_doc.infra.models import RelationModel, UserStoryModel

    client, entry, pid, _ = stories_client
    _seed_board(entry, pid)
    engine = make_engine(f"sqlite:///{entry.cod_doc_dir / 'state.db'}")
    try:
        with transactional(make_session_factory(engine)) as session:
            uid = session.scalar(
                select(UserStoryModel.uid).where(UserStoryModel.story_id == "US-002")
            )
            session.execute(delete(RelationModel).where(RelationModel.from_uid == uid))
    finally:
        engine.dispose()
    html = client.get(f"/p/{entry.name}/stories?group_by=persona").text
    assert "Без роли" in _labels(html)
    assert 'data-story-id="US-002"' in _group_html(html, "Без роли")
    assert "" not in _labels(html)


def test_tag_filter_counts_only_tagged(stories_client) -> None:  # noqa: F811
    client, entry, pid, _ = stories_client
    _seed_board(entry, pid)
    _seed_catalog(
        entry, pid, [], [], tags=[("US-002", ["market:th"]), ("US-003", ["legal:entity"])]
    )

    html = client.get(f"/p/{entry.name}/stories?group_by=persona").text
    assert ">market:th</a>" in html  # чип тега на карточке

    filtered = client.get(f"/p/{entry.name}/stories?group_by=persona&tag=market:th").text
    assert 'data-story-id="US-002"' in filtered
    assert 'data-story-id="US-003"' not in filtered
    assert _labels(filtered) == ["Сотрудник"]
    assert re.search(r"data-filter-count>1<", filtered)


def test_persona_board_uses_bulk_readers(stories_client, monkeypatch) -> None:  # noqa: F811
    """Роли и теги доски — одним запросом на проект: поштучные читатели не зовутся."""
    client, entry, pid, _ = stories_client
    _seed_board(entry, pid)

    def _per_story(*_a: object, **_k: object) -> None:
        raise AssertionError("N+1: поштучное чтение ролей/тегов на доске")

    monkeypatch.setattr(story_service, "get_personas", _per_story)
    monkeypatch.setattr(story_service, "get_tags", _per_story)
    r = client.get(f"/p/{entry.name}/stories?group_by=persona")
    assert r.status_code == 200
    assert "Сотрудник" in _labels(r.text)


def test_story_show_lists_roles_and_tags(stories_client) -> None:  # noqa: F811
    client, entry, pid, _ = stories_client
    _seed_board(entry, pid)
    _seed_catalog(entry, pid, [], [], tags=[("US-001", ["market:th"])])
    html = client.get(f"/p/{entry.name}/stories/US-001").text
    assert "Управляющий" in html
    assert "касается: Сотрудник" in html
    assert "market:th" in html


def test_group_shows_module_boundaries_escaped(stories_client) -> None:  # noqa: F811
    """COR-030: границы модуля видны под заголовком группы."""
    client, entry, pid, _ = stories_client
    _seed(
        entry,
        pid,
        [("US-001", "A", RU, Priority.HIGH, UserStoryStatus.READY, "stock")],
        sections=[("stock", "Запасы")],
    )
    url = f"/p/{entry.name}/stories?group_by=section"
    assert "Отвечает за" not in client.get(url).text

    engine = make_engine(f"sqlite:///{entry.cod_doc_dir / 'state.db'}")
    try:
        with transactional(make_session_factory(engine)) as session:
            now = datetime.now(UTC)
            session.add(
                DocumentModel(
                    project_id=pid,
                    doc_key="stock-spec",
                    path="stock-spec.md",
                    type="module-spec",
                    status="active",
                    title="Spec",
                    created=now,
                    last_updated=now,
                )
            )
            session.flush()
            story_service.update_section(
                session,
                project_id=pid,
                key="stock",
                responsibility="Остатки <b>",
                out_of_scope="Закупки",
                spec_doc_key="stock-spec",
                author="human:test",
            )
    finally:
        engine.dispose()

    html = client.get(url).text
    assert "Остатки &lt;b&gt;" in html
    assert "Не отвечает за" in html
    assert f'href="/p/{entry.name}/docs/stock-spec"' in html
