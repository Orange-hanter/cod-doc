"""PER-006/007: нормализатор ролей — черновик и запись файла сопоставления (RFC 42 §4.1)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from click.testing import CliRunner
from sqlalchemy import func, select

from cod_doc.cli import main
from cod_doc.domain.entities import PersonaKind
from cod_doc.infra.db import make_session_factory
from cod_doc.infra.models import (
    ActivityEventModel,
    PersonaModel,
    RelationModel,
    RevisionModel,
    StoryTagModel,
    UserStoryModel,
)
from cod_doc.mcp.access_policy import READER_TOOLS
from cod_doc.services import persona_service, story_service
from cod_doc.services.persona_lookup import all_for_project
from cod_doc.services.persona_normalize import (
    FEATURE_TITLE,
    NO_ADDRESSEE,
    CatalogEntry,
    NormalizeConfig,
    NormalizeError,
    StoryIn,
    apply,
    draft,
    load_config,
    plan,
    render,
)
from tests._json import as_json
from tests.services.test_relation_service import W
from tests.test_persona_tools import _t

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.engine import Engine

ORAKUL = (
    CatalogEntry(
        "venue-manager", "Управляющий", PersonaKind.HUMAN, ("Управляющий заведением", "Управляющая")
    ),
    CatalogEntry("staff", "Сотрудник"),
    CatalogEntry("head-chef", "Шеф-повар", PersonaKind.HUMAN, ("Шеф",)),
    CatalogEntry("sous-chef", "Су-шеф"),
    CatalogEntry("operator", "Оператор платформы", PersonaKind.INTERNAL),
    CatalogEntry("ops-director", "Операционный директор", PersonaKind.HUMAN, ("Опердир",)),
)
RESTATE = (
    CatalogEntry("agency", "Агентство"),
    CatalogEntry("agency-owner", "Владелец агентства"),
    CatalogEntry("user", "Пользователь"),
    CatalogEntry("platform-team", "Команда платформы", PersonaKind.INTERNAL),
    CatalogEntry("system", "Правила системы", PersonaKind.SYSTEM, ("система",)),
)
US_006 = (
    "Как **система**, я хочу блокировать доступ при просрочке оплаты, чтобы обеспечить монетизацию"
)


def _one(persona: str, narrative: str = "x", catalog: Any = ORAKUL, sid: str = "US-001") -> Any:
    return plan([StoryIn(sid, persona, narrative)], catalog, NormalizeConfig()).stories[sid]


def _view(p: Any) -> tuple[tuple[str, ...], ...]:
    return p.acted_by, p.concerns, p.tags


def test_actor_from_narrative_rest_concerns() -> None:
    p = _one("Управляющий / Сотрудник", "Как управляющий, я хочу видеть выручку смены")
    assert (p.acted_by, p.concerns, p.review) == (("venue-manager",), ("staff",), False)
    # Порядок частей не важен, окончание слова — тоже.
    p = _one("Сотрудник / Управляющий", "Как **управляющая**, я хочу графики")
    assert (p.acted_by, p.concerns) == (("venue-manager",), ("staff",))


def test_short_alias_matches_whole_word_only() -> None:
    p = _one("Шеф / су-шеф", "Как шеф, я хочу техкарты")
    assert (p.acted_by, p.concerns, p.review) == (("head-chef",), ("sous-chef",), False)


def test_prefix_needs_the_word_minus_ending() -> None:
    """«оператор» и «операционный» делят 5 букв — не совпадение; нет совпадения — все в acted_by."""
    p = _one("Оператор платформы / Опердир", "Как операционный директор, я хочу отчёт")
    assert p.acted_by == ("ops-director",)
    p = _one("Оператор платформы / Сотрудник", "Как операционист, я хочу отчёт")
    assert (p.acted_by, p.concerns, p.review) == (("operator", "staff"), (), True)


def test_qualifiers_become_tags_and_glued_slash_stays() -> None:
    p = _one("владелец агентства РФ-ИП на НПД/УСН", catalog=RESTATE)
    assert (p.acted_by, p.tags) == (("agency-owner",), ("legal:ip-npd-usn", "market:ru"))
    assert _view(_one("агентство Таиланд", catalog=RESTATE)) == (("agency",), (), ("market:th",))
    assert _view(_one("пользователь в Таиланде", catalog=RESTATE)) == (
        ("user",),
        (),
        ("market:th",),
    )
    assert _one("агентство РФ-юрлицо", catalog=RESTATE).tags == ("legal:entity", "market:ru")


def test_system_rule_rewrite_and_addressee() -> None:
    d = plan(
        [
            StoryIn("US-006", "система", US_006),
            StoryIn("US-007", "система", "Как система, я хочу хранить логи, чтобы было"),
            StoryIn(
                "US-015",
                "система",
                "[US-015 · 🇷🇺] Как **Система**, я хочу скрывать проданные объекты, "
                "чтобы пользователи не ошибались",
            ),
        ],
        RESTATE,
        NormalizeConfig(),
    )
    us6, us7, us15 = (d.stories[s] for s in ("US-006", "US-007", "US-015"))
    assert us6.rewrite == (
        "Система должна блокировать доступ при просрочке оплаты, чтобы обеспечить монетизацию"
    )
    assert (us6.acted_by, us6.concerns, us6.unresolved) == (("system",), ("platform-team",), None)
    assert us7.unresolved == NO_ADDRESSEE
    assert us15.rewrite is not None
    assert us15.rewrite.startswith("[US-015 · 🇷🇺] Система должна скрывать")
    assert (us15.concerns, us15.tags) == (("user",), ("market:ru",))

    row = yaml.safe_load(render(d))["rows"]["система"]
    assert row["stories_override"]["US-007"]["unresolved"] == NO_ADDRESSEE
    assert row["stories_override"]["US-015"]["tags"] == ["market:ru"]
    assert set(row["rewrite"]) == {"US-006", "US-007", "US-015"}
    assert d.summary == {"rows": 1, "stories": 3, "review": 0, "unresolved": 1}


def test_feature_title_narrative_is_unresolved() -> None:
    d = plan(
        [
            StoryIn(
                "US-019",
                "Гость / персонал",
                "Как Гость / персонал: QR-меню: витрина S2 + заказы S3",
            )
        ],
        ORAKUL,
        NormalizeConfig(),
    )
    assert d.doc["rows"] == {
        "Гость / персонал": {"stories": ["US-019"], "unresolved": FEATURE_TITLE}
    }
    assert [p["key"] for p in as_json(d.doc)["personas"]] == [e.key for e in ORAKUL]


def test_no_catalog_proposes_entries() -> None:
    d = plan(
        [
            StoryIn("US-001", "агентство РФ", "x"),
            StoryIn("US-002", "агентство", "x"),
            StoryIn("US-003", "система", US_006),
        ],
        [],
        NormalizeConfig(),
    )
    assert d.doc["personas"] == [
        {"key": "agentstvo", "title": "Агентство", "kind": "human", "aliases": []},
        {"key": "system", "title": "Система", "kind": "system", "aliases": []},
    ]
    rows = d.doc["rows"]
    assert isinstance(rows, dict)
    assert rows["агентство"]["review"] is True
    assert d.stories["US-001"].acted_by == d.stories["US-002"].acted_by == ("agentstvo",)
    # Адресат по умолчанию есть в маркерах, но не в справочнике — правило не пишется молча.
    assert d.stories["US-003"].unresolved == "адресата нет в справочнике: platform-team"


def test_config_round_trip_and_rows_by_count() -> None:
    first = plan(
        [
            StoryIn("US-001", "Курьер", "x"),
            StoryIn("US-002", "Шеф", "x"),
            StoryIn("US-003", "Шеф", "x"),
        ],
        ORAKUL,
        NormalizeConfig(),
    )
    text = render(first).replace("key: kurer", "key: courier")
    cfg = load_config(text)
    assert cfg.qualifiers == NormalizeConfig().qualifiers
    again = plan([StoryIn("US-001", "Курьер", "x")], [], cfg)
    assert again.stories["US-001"].acted_by == ("courier",)
    assert list(as_json(first.doc)["rows"]) == ["Шеф", "Курьер"]
    with pytest.raises(NormalizeError, match="qualifiers"):
        load_config("qualifiers: [a]")


#: Старый текст роли историй для тестов записи (PER-015: в БД его больше нет).
_TEXTS: dict[str, str] = {}


@pytest.fixture
def w(engine_with_schema: Engine, tmp_path: Path) -> Any:
    _TEXTS.clear()
    with make_session_factory(engine_with_schema)() as session:
        w = W(session, tmp_path)
        for key, title in (("venue-manager", "Управляющий"), ("staff", "Сотрудник")):
            persona_service.create(
                session, project_id=w.pid, key=key, title=title, kind="human", author="human:t"
            )
        _set(w, "US-064", "Управляющий / Сотрудник", "Как управляющий, я хочу")
        # Оба исполнителя — подпись с рёбер «Управляющий / Сотрудник», её и читает draft.
        story_service.set_personas(
            session,
            project_id=w.pid,
            story_id="US-064",
            acted_by=["venue-manager", "staff"],
            concerns=[],
            author="human:t",
        )
        yield w


def _counts(w: W) -> tuple[int, ...]:
    w.s.flush()  # autoflush выключен: несброшенное событие иначе считалось бы записью apply
    return tuple(
        w.s.scalar(select(func.count()).select_from(m)) or 0
        for m in (RevisionModel, ActivityEventModel, PersonaModel, RelationModel, StoryTagModel)
    )


def test_draft_reads_role_text_from_edges_and_writes_nothing(w: W) -> None:
    before = _counts(w)
    d = draft(w.s, w.pid)
    assert d.stories["US-064"].acted_by == ("venue-manager",)
    assert d.stories["US-064"].concerns == ("staff",)
    assert _counts(w) == before
    assert not w.s.new and not w.s.dirty and not w.s.deleted


@pytest.fixture
def project(tmp_path: Path, isolated_cod_doc_home: Path) -> str:
    root = tmp_path / "p"
    root.mkdir()
    assert CliRunner().invoke(main, ["project", "add", str(root), "--name", "p"]).exit_code == 0
    _t("persona_create")(project="p", key="venue-manager", title="Управляющий")
    _t("persona_create")(project="p", key="staff", title="Сотрудник")
    _t("story_create")(
        project="p",
        story_id="US-060",
        narrative="Как управляющий, я хочу видеть смену",
        priority="medium",
        acted_by=["venue-manager", "staff"],
    )
    return "p"


def test_mcp_and_cli_surfaces(project: str, tmp_path: Path) -> None:
    out = _t("story_persona_normalize")(project=project)
    assert out["summary"] == {"rows": 1, "stories": 1, "review": 0, "unresolved": 0}
    assert yaml.safe_load(out["yaml"])["rows"]["Управляющий / Сотрудник"]["concerns"] == ["staff"]
    with pytest.raises(ValueError, match="draft"):
        _t("story_persona_normalize")(project=project, mode="apply")

    path = tmp_path / "map.yaml"
    path.write_text(out["yaml"], encoding="utf-8")
    runner = CliRunner()
    args = ["story", "persona-normalize", "-p", project, "--json"]
    r = runner.invoke(main, [*args, "--draft", str(path), "--config", str(path)])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["rows"] == 1
    assert "key: staff" in path.read_text(encoding="utf-8")

    bad = tmp_path / "bad.yaml"
    bad.write_text("personas: [1]", encoding="utf-8")
    r = runner.invoke(main, [*args, "--draft", str(tmp_path / "x.yaml"), "--config", str(bad)])
    assert r.exit_code == 1
    assert "personas" in r.output


# --- PER-007: запись ----------------------------------------------------------------


def _set(w: W, sid: str, persona: str, narrative: str) -> None:
    model = w.s.scalars(select(UserStoryModel).where(UserStoryModel.story_id == sid)).one()
    model.narrative = narrative
    _TEXTS[sid] = persona
    w.s.flush()


def _label(w: W, sid: str) -> str:
    roles = story_service.role_labels(w.s, project_id=w.pid, stories=[_story(w, sid)])
    return roles[sid]["persona"]


def _story(w: W, sid: str) -> UserStoryModel:
    return w.s.scalars(select(UserStoryModel).where(UserStoryModel.story_id == sid)).one()


def _edges(w: W, sid: str) -> tuple[list[str], list[str]]:
    got = story_service.get_personas(w.s, project_id=w.pid, story_id=sid)
    return [p["key"] for p in got["acted_by"]], [p["key"] for p in got["concerns"]]


def _map(w: W) -> dict[str, Any]:
    """Черновик по старому тексту ``_TEXTS``: тот же ``plan``, что у ``draft``."""
    stories = [
        StoryIn(s.story_id, _TEXTS.get(s.story_id, ""), s.narrative)
        for s in story_service.list_for_project(w.s, w.pid)
    ]
    catalog = [
        CatalogEntry(p.key, p.title, p.kind, tuple(p.aliases))
        for p in sorted(all_for_project(w.s, w.pid), key=lambda p: p.key)
    ]
    return yaml.safe_load(render(plan(stories, catalog, NormalizeConfig())))


@pytest.fixture
def restate(w: W) -> W:
    for e in RESTATE:
        persona_service.create(
            w.s,
            project_id=w.pid,
            key=e.key,
            title=e.title,
            kind=e.kind,
            aliases=e.aliases,
            author="human:t",
        )
    w.story("US-015")
    _set(w, "US-007", "агентство РФ-юрлицо", "Как агентство, я хочу публиковать объекты")
    _set(w, "US-064", "система", US_006)
    _set(w, "US-100", "система", "Как система, я хочу хранить логи, чтобы было")
    _set(
        w,
        "US-015",
        "система",
        "[US-015 · 🇷🇺] Как **Система**, я хочу скрывать проданные объекты, "
        "чтобы пользователи не ошибались",
    )
    story_service.set_tags(
        w.s, project_id=w.pid, story_id="US-007", tags=["market:th", "epic:onb"], author="t"
    )
    return w


def test_apply_restate_round_trip(restate: W) -> None:
    w = restate
    doc = _map(w)
    doc["rows"]["система"]["stories"].append("US-999")  # удалена после черновика
    before = _counts(w)
    dry = apply(w.s, w.pid, doc, "human:t", dry_run=True)
    assert _counts(w) == before

    summary = apply(w.s, w.pid, doc, "human:t")
    assert summary == dry
    assert summary == {
        "personas_created": 0,
        "personas_updated": 0,
        "stories_changed": 3,
        "stories_skipped": ["US-999"],
        "unresolved": [{"story_id": "US-100", "reason": NO_ADDRESSEE}],
        "rewritten": 2,
        "tags_set": 2,
    }
    assert _edges(w, "US-007") == (["agency"], [])
    assert _edges(w, "US-064") == (["system"], ["platform-team"])
    assert _edges(w, "US-015") == (["system"], ["user"])
    assert _edges(w, "US-100") == ([], [])
    tags = story_service.get_tags(w.s, project_id=w.pid, story_id="US-007")
    assert tags == ["epic:onb", "legal:entity", "market:ru"]  # market:th заменён, epic:onb цел
    assert story_service.get_tags(w.s, project_id=w.pid, story_id="US-015") == ["market:ru"]
    assert _story(w, "US-064").narrative.startswith("Система должна блокировать")
    assert _story(w, "US-015").narrative.startswith("[US-015 · 🇷🇺] Система должна скрывать")
    assert _story(w, "US-100").narrative.startswith("Как система")
    assert (_label(w, "US-007"), _label(w, "US-064")) == (
        "Агентство",
        "Правила системы",
    )

    after = _counts(w)
    again = apply(w.s, w.pid, doc, "human:t")
    assert _counts(w) == after
    assert again["stories_changed"] == again["rewritten"] == again["tags_set"] == 0


def test_apply_error_rolls_back_whole_project(restate: W) -> None:
    w = restate
    doc = _map(w)
    doc["personas"].append({"key": "buyer", "title": "Закупщик", "kind": "human"})
    # Правило без адресата втиснуто в файл: пишется последним, откатывает и предыдущие.
    doc["rows"]["система"]["stories_override"]["US-100"] = {"acted_by": ["system"], "concerns": []}
    before = _counts(w)
    with pytest.raises(NormalizeError, match=r"US-100.*адресата"):
        apply(w.s, w.pid, doc, "human:t")
    assert _counts(w) == before
    assert persona_service.get(w.s, w.pid, "buyer") is None
    assert _story(w, "US-064").narrative == US_006


def test_apply_unknown_key_is_an_error(restate: W) -> None:
    w = restate
    doc = _map(w)
    doc["rows"]["агентство РФ-юрлицо"]["concerns"] = ["ghost", "user"]
    doc["rows"]["система"]["stories_override"]["US-064"]["concerns"] = ["phantom"]
    before = _counts(w)
    with pytest.raises(NormalizeError, match="ghost, phantom"):
        apply(w.s, w.pid, doc, "human:t")
    assert _counts(w) == before


def test_apply_orakul_catalog_keeps_description(w: W) -> None:
    persona_service.update(
        w.s, project_id=w.pid, key="venue-manager", description="ведёт смену", author="t"
    )
    _set(w, "US-007", "Сотрудник", "Как сотрудник, я хочу смены")
    _set(w, "US-100", "Гость / персонал", "Как Гость / персонал: QR-меню: витрина")
    doc = _map(w)
    venue = next(p for p in doc["personas"] if p["key"] == "venue-manager")
    venue["aliases"] = ["Управляющая"]
    doc["personas"].append({"key": "guest", "title": "Гость", "kind": "human", "aliases": []})

    summary = apply(w.s, w.pid, yaml.safe_dump(doc, allow_unicode=True), "human:t")
    assert (summary["personas_created"], summary["personas_updated"]) == (1, 1)
    assert summary["unresolved"] == [{"story_id": "US-100", "reason": FEATURE_TITLE}]
    manager = persona_service.get(w.s, w.pid, "venue-manager")
    assert manager is not None
    assert (manager.aliases, manager.description) == (["Управляющая"], "ведёт смену")
    assert _edges(w, "US-064") == (["venue-manager"], ["staff"])
    assert _label(w, "US-064") == "Управляющий"
    assert _edges(w, "US-007") == (["staff"], [])
    after = _counts(w)
    assert apply(w.s, w.pid, doc, "human:t")["personas_updated"] == 0
    assert _counts(w) == after


def test_apply_surfaces(project: str, tmp_path: Path) -> None:
    assert "story_persona_apply" not in READER_TOOLS
    text = _t("story_persona_normalize")(project=project)["yaml"]
    out = _t("story_persona_apply")(project=project, map_yaml=text, dry_run=True)
    assert (out["dry_run"], out["personas_created"], out["stories_changed"]) == (True, 0, 1)

    path = tmp_path / "map.yaml"
    path.write_text(text, encoding="utf-8")
    runner = CliRunner()
    args = ["story", "persona-normalize", "-p", project, "--json"]
    r = runner.invoke(main, [*args, "--apply", str(path)])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["stories_changed"] == 1
    assert _t("story_persona_apply")(project=project, map_yaml=text)["stories_changed"] == 0

    r = runner.invoke(main, [*args, "--apply", str(path), "--draft", str(tmp_path / "x")])
    assert r.exit_code == 2
    path.write_text(text.replace("acted_by: [venue-manager]", "acted_by: [ghost]"), "utf-8")
    r = runner.invoke(main, [*args, "--apply", str(path)])
    assert (r.exit_code, "ghost" in r.output) == (1, True)
