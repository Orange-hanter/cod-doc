"""PER-006: нормализатор ролей — черновик файла сопоставления (RFC 42 §4.1)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from click.testing import CliRunner
from sqlalchemy import func, select

from cod_doc.cli import main
from cod_doc.infra.db import make_session_factory
from cod_doc.infra.models import (
    ActivityEventModel,
    PersonaModel,
    RelationModel,
    RevisionModel,
    UserStoryModel,
)
from cod_doc.services import persona_service
from cod_doc.services.persona_normalize import (
    FEATURE_TITLE,
    NO_ADDRESSEE,
    CatalogEntry,
    NormalizeConfig,
    NormalizeError,
    StoryIn,
    draft,
    load_config,
    plan,
    render,
)
from tests.services.test_relation_service import W
from tests.test_persona_tools import _t

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.engine import Engine

ORAKUL = (
    CatalogEntry(
        "venue-manager", "Управляющий", "human", ("Управляющий заведением", "Управляющая")
    ),
    CatalogEntry("staff", "Сотрудник"),
    CatalogEntry("head-chef", "Шеф-повар", "human", ("Шеф",)),
    CatalogEntry("sous-chef", "Су-шеф"),
    CatalogEntry("operator", "Оператор платформы", "internal"),
    CatalogEntry("ops-director", "Операционный директор", "human", ("Опердир",)),
)
RESTATE = (
    CatalogEntry("agency", "Агентство"),
    CatalogEntry("agency-owner", "Владелец агентства"),
    CatalogEntry("user", "Пользователь"),
    CatalogEntry("platform-team", "Команда платформы", "internal"),
    CatalogEntry("system", "Правила системы", "system", ("система",)),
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
    assert [p["key"] for p in d.doc["personas"]] == [e.key for e in ORAKUL]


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
    assert list(first.doc["rows"]) == ["Шеф", "Курьер"]
    with pytest.raises(NormalizeError, match="qualifiers"):
        load_config("qualifiers: [a]")


@pytest.fixture
def w(engine_with_schema: Engine, tmp_path: Path) -> Any:
    with make_session_factory(engine_with_schema)() as session:
        w = W(session, tmp_path)
        for key, title in (("venue-manager", "Управляющий"), ("staff", "Сотрудник")):
            persona_service.create(
                session, project_id=w.pid, key=key, title=title, kind="human", author="human:t"
            )
        story = session.scalars(select(UserStoryModel).where(UserStoryModel.story_id == "US-064"))
        model = story.one()
        model.persona, model.narrative = "Управляющий / Сотрудник", "Как управляющий, я хочу"
        session.flush()
        yield w


def _counts(w: W) -> tuple[int, ...]:
    return tuple(
        w.s.scalar(select(func.count()).select_from(m)) or 0
        for m in (RevisionModel, ActivityEventModel, PersonaModel, RelationModel)
    )


def test_draft_reads_db_and_writes_nothing(w: W) -> None:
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
    _t("story_create")(
        project="p",
        story_id="US-060",
        narrative="Как управляющий, я хочу видеть смену",
        priority="medium",
        persona="Управляющий / Сотрудник",
    )
    return "p"


def test_mcp_and_cli_surfaces(project: str, tmp_path: Path) -> None:
    out = _t("story_persona_normalize")(project=project)
    assert out["summary"] == {"rows": 1, "stories": 1, "review": 1, "unresolved": 0}
    assert yaml.safe_load(out["yaml"])["rows"]["Управляющий / Сотрудник"]["concerns"] == [
        "sotrudnik"
    ]
    with pytest.raises(ValueError, match="draft"):
        _t("story_persona_normalize")(project=project, mode="apply")

    path = tmp_path / "map.yaml"
    path.write_text(out["yaml"].replace("key: sotrudnik", "key: staff"), encoding="utf-8")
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
