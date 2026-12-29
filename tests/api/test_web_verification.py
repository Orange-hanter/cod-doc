"""COR-047: экран проверки истории — список, проход по сценариям, решение."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import (
    Priority,
    ScenarioKind,
    ScenarioLinkKind,
    ScenarioRelation,
    ScenarioStatus,
    TaskType,
    UserStoryStatus,
)
from cod_doc.domain.entities import Project as ProjectEntity
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import scenario_service, story_service
from tests._roles import role

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

HUMAN = "human:dakh"


class Web:
    def __init__(self, client: TestClient, factory: Any, pid: ProjectId) -> None:
        self.c, self.factory, self.pid = client, factory, pid

    def get(self, path: str = "") -> str:
        r = self.c.get(f"/p/demo/verification{path}")
        assert r.status_code == 200, r.text[:300]
        return r.text

    def post(self, path: str, **data: str) -> str:
        """Отправить форму со страницы истории; вернуть адрес, куда ведёт ответ."""
        base = "/p/demo/verification/US-001"
        r = self.c.post(
            f"{base}/{path}", data=data, headers={"Referer": f"http://testserver{base}?at=back"},
            follow_redirects=False,
        )  # fmt: skip
        assert r.status_code == 303, r.text[:300]
        return r.headers["location"].removeprefix(base)

    def mark(self, scn: str, verdict: str, seen: str = "") -> str:
        return self.post(f"scenarios/{scn}/result", verdict=verdict, seen=seen)

    def status(self) -> UserStoryStatus:
        with transactional(self.factory) as s:
            story = story_service.get(s, "US-001", project_id=self.pid)
            assert story is not None
            return story.status

    def flash(self) -> str:
        from urllib.parse import unquote

        return unquote(self.c.cookies.get("flash_message") or "")


def _story(s: Session, pid: ProjectId, sid: str, *criteria: str) -> None:
    story_service.create(
        s, project_id=pid, story_id=sid, acted_by=role(s, pid, "user"), narrative=f"Хочу {sid}",
        priority=Priority.MEDIUM, status=UserStoryStatus.READY, author=HUMAN,
        acceptance=list(criteria),
    )  # fmt: skip


def _scenario(s: Session, pid: ProjectId, ref: str, kind: ScenarioLinkKind) -> None:
    made = scenario_service.create(
        s, project_id=pid, title=f"Проверка <b>{ref}</b>", kind=ScenarioKind.ERROR_PATH,
        preconditions="Задача в todo", expected="Отказ", steps=["Раз", "Два"], group_key="g",
        author="agent:claude",
    )  # fmt: skip
    scenario_service.link(
        s, project_id=pid, scenario_id=made.scenario_id, to_kind=kind, to_ref=ref,
        relation=ScenarioRelation.VERIFIES, author=HUMAN,
    )  # fmt: skip


@pytest.fixture
def web(tmp_path: Path, migrate_db: Any) -> Iterator[Web]:
    repo = tmp_path / "demo"
    (repo / ".cod-doc").mkdir(parents=True)
    db_path = repo / ".cod-doc" / "state.db"
    migrate_db(db_path)
    entry = ProjectEntry(name="demo", path=str(repo))
    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)
    import cod_doc.api.deps as deps

    deps.set_config(cfg)
    Project(entry).init()
    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    with transactional(factory) as s:
        proj = ProjectRepository(s).add(
            ProjectEntity(slug="demo", title="Demo", root_path=str(repo), config={})
        )
        assert proj.row_id is not None
        pid = proj.row_id
        story_service.create_section(s, project_id=pid, key="pay", title="Оплата", author=HUMAN)
        _story(s, pid, "US-001", "первый критерий", "второй критерий")
        _story(s, pid, "US-002", "ничем не проверен")
        story_service.assign_section(s, project_id=pid, story_id="US-001", key="pay", author=HUMAN)
        # SCN-001 — на второй критерий, SCN-002 — на первый: порядок задают критерии.
        _scenario(s, pid, "US-001#1", ScenarioLinkKind.CRITERION)
        _scenario(s, pid, "US-001#0", ScenarioLinkKind.CRITERION)
        _scenario(s, pid, "US-001", ScenarioLinkKind.STORY)
    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        yield Web(client, factory, pid)
    engine.dispose()


def test_list_groups_by_module_and_offers_only_what_can_be_checked(web: Web) -> None:
    page = web.get()
    assert "Ждут проверки 2 истории. Проверить сейчас можно 1, без сценариев 1." in page
    assert "Оплата" in page
    assert "Без модуля" in page
    assert 'href="/p/demo/verification/US-001"' in page
    assert 'href="/p/demo/verification/US-002"' not in page
    assert "сценариев 3, подтверждено 0, работает 0" in page
    empty = web.get("?show=empty")
    assert "Хочу US-002" in empty
    assert "Хочу US-001" not in empty
    assert "Таких историй нет" in web.get("?show=failed")


def test_three_scenarios_are_walked_and_the_story_is_accepted(web: Web) -> None:
    assert "Какую версию приложения проверяете" in web.get("/US-001")
    assert web.post("start", version="1.9.0") == ""
    assert "Сценарий 1 из 3" in web.get("/US-001")
    for scn, following in (("SCN-002", "SCN-001"), ("SCN-001", "SCN-003"), ("SCN-003", "end")):
        page = web.get("/US-001")  # без шага в адресе — первый без отметки
        assert f"/scenarios/{scn}/confirm" in page
        assert web.post(f"scenarios/{scn}/confirm") == f"?at={scn}"
        assert web.mark(scn, "passed") == f"?at={following}"
    page = web.get("/US-001")
    assert "Работает 3 из 3" in page
    assert "Принять историю?" in page
    assert "disabled" not in re.search(r"<button[^>]*data-key=\"A\"[^>]*>", page)[0]  # type: ignore[index]
    assert web.post("decision", decision="accept") == "?at=done"
    assert web.status() is UserStoryStatus.ACCEPTED
    assert "История принята" in web.get("/US-001?at=done")
    assert "US-001" not in web.get()


def test_refusal_lists_the_scenarios_and_the_button_is_off(web: Web) -> None:
    web.post("start", version="1")
    web.mark("SCN-002", "failed", "пусто")
    page = web.get("/US-001?at=end")
    assert "Принять пока нельзя" in page
    assert "SCN-002</a> — текст не подтверждён, не работает" in page
    assert "SCN-001</a> — текст не подтверждён, не проверен" in page
    assert "disabled" in re.search(r"<button[^>]*data-key=\"A\"[^>]*>", page)[0]  # type: ignore[index]
    assert web.post("decision", decision="accept") == "?at=back"  # отказ — на ту же страницу
    assert "SCN-003 — текст не подтверждён, не проверен" in web.flash()
    assert web.status() is UserStoryStatus.READY


def test_criterion_without_scenario_is_visible_before_the_decision(web: Web) -> None:
    web.post("start", version="1")
    web.post("scenarios/SCN-002/reject")
    page = web.get("/US-001?at=end")
    assert "Без сценария: критерий 1." in page
    assert "нет сценария, критерий не проверен" in page
    with transactional(web.factory) as s:
        rejected = scenario_service.get(s, web.pid, "SCN-002")
        assert rejected is not None
        assert rejected.status is ScenarioStatus.RETIRED


def test_failed_needs_words_stays_and_makes_one_bug(web: Web) -> None:
    web.post("start", version="1.9")
    assert web.mark("SCN-002", "failed") == "?at=back"
    assert "опишите, что увидели" in web.flash()
    assert web.mark("SCN-002", "failed", "замок перезаписан") == "?at=SCN-002"
    assert "Завести баг" in web.get("/US-001?at=SCN-002")
    for _ in range(2):
        assert web.post("scenarios/SCN-002/bug") == "?at=SCN-002"
    with transactional(web.factory) as s:
        bugs = story_service.list_tasks(s, "US-001", project_id=web.pid)
        assert [b.type for b in bugs] == [TaskType.BUG]
        bug = bugs[0].task_id
    assert f'href="/p/demo/tasks/{bug}"' in web.get("/US-001?at=SCN-002")
    # открытая задача тоже держит приёмку и названа в списке
    assert f"{bug}</a> — задача открыта" in web.get("/US-001?at=end")


def test_edit_confirms_the_new_text_and_drops_the_old_mark(web: Web) -> None:
    web.post("start", version="1")
    web.post("scenarios/SCN-002/confirm")
    web.mark("SCN-002", "passed")
    form = {"title": "Новое", "preconditions": "a\r\nb", "steps": " x \r\n\r\ny", "expected": "e"}
    assert web.post("scenarios/SCN-002/edit", **form) == "?at=SCN-002"
    assert web.post("scenarios/SCN-002/edit", **{**form, "preconditions": " "}) == "?at=back"
    assert "предусловия" in web.flash()
    page = web.get("/US-001")  # отметка снята — проход снова здесь
    assert "Сценарий 1 из 3" in page
    assert "С тех пор текст сценария изменён." in page
    assert "текст подтвердил web" in page
    with transactional(web.factory) as s:
        scn = scenario_service.get(s, web.pid, "SCN-002")
        assert scn is not None
        assert (scn.title, scn.preconditions) == ("Новое", "a\nb")
        assert [x.text for x in scenario_service.list_steps(s, scn.row_id or 0)] == ["x", "y"]


def test_return_takes_the_reason_from_what_was_seen(web: Web) -> None:
    web.post("start", version="1")
    web.mark("SCN-002", "failed", "замок перезаписан")
    assert "SCN-002: замок перезаписан</textarea>" in web.get("/US-001?at=end&panel=return")
    assert web.post("decision", decision="return", reason=" ") == "?at=back"
    assert web.status() is UserStoryStatus.READY
    assert web.post("decision", decision="return", reason="замок") == "?at=done"
    assert web.status() is UserStoryStatus.IN_PROGRESS
    assert "История возвращена" in web.get("/US-001?at=done")


def test_another_version_starts_a_new_run(web: Web) -> None:
    web.post("start", version="1")
    web.mark("SCN-002", "passed")
    assert "отмечено 1" in web.get("/US-001")
    assert "Продолжить" in web.get()
    web.post("start", version="2")
    page = web.get("/US-001")
    assert "Прогон на версии 2" in page
    assert "отмечено 0" in page


def test_text_is_escaped_and_unknown_story_is_refused(web: Web) -> None:
    web.post("start", version="1")
    page = web.get("/US-001")
    assert "<b>US-001#0</b>" not in page
    assert "&lt;b&gt;US-001#0&lt;/b&gt;" in page
    assert web.c.get("/p/demo/verification/US-404").status_code == 404


def test_version_is_picked_from_the_repository_tags(
    web: Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cod_doc.services import release_tags

    monkeypatch.setattr(release_tags, "version_tags", lambda _root, _url: ["v1.10.0", "v1.9.0"])
    page = web.get("/US-001")
    assert re.findall(r"<option>([^<]+)", page) == ["v1.10.0", "v1.9.0"]
    web.post("start", version="v1.10.0", other="")
    assert "Прогон на версии v1.10.0" in web.get("/US-001")
    web.post("start", version="v1.10.0", other=" abc123 ")
    assert "Прогон на версии abc123" in web.get("/US-001")


def test_scenario_text_is_formatted_and_never_executed(web: Web) -> None:
    with transactional(web.factory) as s:
        at: dict[str, Any] = {"project_id": web.pid, "scenario_id": "SCN-002", "author": HUMAN}
        scenario_service.update(
            s,
            **at,
            preconditions="Стенд: [задачи](https://stand.example/p/x/tasks), "
            '[вход](https://stand.example/login "28.12.2026")',
            expected="- строка `todo`\n- совет `cod-doc task checkout`\n- <img src=x onerror=alert(1)>",
        )
        steps = ['Выполните `echo "a" <b>`', "Откройте US-002"]
        scenario_service.set_steps(s, **at, steps=steps)
    web.post("start", version="1")
    card = web.c.get("/p/demo/scenarios/SCN-002").text
    for page in (web.get("/US-001"), card):
        assert '<a href="https://stand.example/p/x/tasks" target="_blank"' in page
        assert '<a href="https://stand.example/login" title="28.12.2026" target="_blank"' in page
        assert 'data-copy="echo &quot;a&quot; &lt;b&gt;"' in page
        assert "<li>строка <code>todo</code></li>" in page
        assert "<li>совет <code>cod-doc task checkout</code></li>" in page
        assert 'href="/p/demo/stories/US-002"' in page
        assert "<img src=x" not in page


def test_after_confirming_the_result_is_the_next_action(web: Web) -> None:
    web.post("start", version="1")
    assert "отметьте результат" not in web.get("/US-001")
    web.post("scenarios/SCN-002/confirm")
    page = web.get("/US-001")
    assert "отметьте результат" in page
    assert re.search(r'l-btn-primary"[^>]*data-key="1"', page)
