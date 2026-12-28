"""ASI-018: read-тулы хода ассистента (RFC 37 §3.5, §13.4, §15.4)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import delete, func, select

from cod_doc.domain.entities import (
    DocumentStatus,
    DocumentType,
    EntityKind,
    Priority,
    Sensitivity,
    TaskType,
)
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import (
    ActivityEventModel,
    Base,
    DocumentModel,
    FindingModel,
    PlanModel,
    PlanSectionModel,
    ProjectModel,
    TaskModel,
)
from cod_doc.services import (
    adr_service,
    doc_service,
    llm_privacy,
    question_service,
    relation_service,
    revision_service,
    search_service,
    story_service,
)
from cod_doc.services.assist_service import read_tools as rt
from cod_doc.services.assist_service.lenses import READ_TOOL_NAMES
from cod_doc.services.structure_service import ingest_structure
from tests._roles import role

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:test"
SECRET = "ghp_" + "a1B2c3D4e5" * 4
READ_TOKENS = 400
POLICY = llm_privacy.load_policy(None, extra_ignore=["doc:d/secret", "secrets/**"])
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "structure"
Ctx = tuple[rt.ReadContext, str]


def _doc(s: Session, pid: ProjectId, key: str, sens: Sensitivity = Sensitivity.INTERNAL) -> None:
    doc = doc_service.create(
        s,
        project_id=pid,
        doc_key=key,
        title=f"Doc {key}",
        type=DocumentType.MODULE_SPEC,
        status=DocumentStatus.ACTIVE,
        author=AUTHOR,
        path=f"{key}.md",
        sensitivity=sens,
        owner=AUTHOR,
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
        body="Биллинг считает счета. " * 5,
        author=AUTHOR,
    )


@pytest.fixture
def env(engine_with_schema: Any, tmp_path: Path) -> Iterator[tuple[rt.ReadContext, dict[str, str]]]:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "auth.ts").write_text("export function validate() {}\n" * 5)
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "key.txt").write_text("hunter2\n")
    (tmp_path / "src" / "alias.txt").symlink_to(tmp_path / "secrets" / "key.txt")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_text("outside\n")
    (tmp_path / "src" / "escape.txt").symlink_to(outside)
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as s:
        p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
        s.add(p)
        s.flush()
        pid = p.row_id
        _doc(s, pid, "d/one")
        _doc(s, pid, "d/secret")
        _doc(s, pid, "d/restricted", Sensitivity.RESTRICTED)
        adr_service.create(s, project_id=pid, title="Решение", adr_id="ADR-001", author=AUTHOR)
        question_service.create(
            s, project_id=pid, title="Какой биллинг?", question="Какой?", author=AUTHOR,
            question_id="Q-001", options=[("A", "a"), ("B", "b")],
        )  # fmt: skip
        relation_service.relate(
            s, project_id=pid, from_ref="question:Q-001", type="about",
            to_ref="document:d/one", author=AUTHOR,
        )  # fmt: skip
        plan = PlanModel(project_id=pid, scope="pl")
        s.add(plan)
        s.flush()
        sec = PlanSectionModel(plan_id=plan.row_id, letter="A", title="Core", slug="A", position=0)
        s.add(sec)
        s.flush()
        s.add(
            TaskModel(
                project_id=pid, task_id="T-001", plan_id=plan.row_id, section_id=sec.row_id,
                title="Task", status="todo", type=TaskType.FEATURE.value,
                priority=Priority.MEDIUM.value,
            )
        )  # fmt: skip
        story_service.create(
            s, project_id=pid, story_id="US-001", acted_by=role(s, pid, "user"), narrative="Хочу счета",
            priority=Priority.MEDIUM, author=AUTHOR, acceptance=["a", "b"],
        )  # fmt: skip
        s.add(
            FindingModel(
                project_id=pid, finding_uid="f1", source="ai_review", fingerprint="fp",
                severity="warn", title="t", path="d/one.md", status="open",
            )
        )  # fmt: skip
        for uid, path in (("f-sec", "secrets/key.txt"), ("f-doc", "d/secret.md")):
            fm = FindingModel(
                project_id=pid, finding_uid=uid, source="ai_review", fingerprint=uid,
                severity="warn", title="Биллинг утечка", path=path, status="open",
            )  # fmt: skip
            s.add(fm)
            s.flush()
            search_service.index_finding(s, fm)
        s.add_all(
            ActivityEventModel(
                id=f"00000000-0000-0000-0000-00000000000{i}",
                project_id=pid,
                actor_kind="human",
                kind="doc.edited",
                scope_kind=sk,
                scope_id=si,
                payload={},
            )
            for i, (sk, si) in enumerate(
                (("document", "d/secret"), ("section", "d/restricted#intro"), ("doc", "d/one"))
            )
        )
        facts = json.loads((FIXTURES / "structure-facts.v1.json").read_text(encoding="utf-8"))
        facts["facts"]["entities"] = [
            {
                "id": "entity:src/auth.ts#validate", "observedId": "entity:src/auth.ts#validate",
                "kind": "function", "name": "validate", "label": "validate()",
                "path": "src/auth.ts", "confidence": "extracted",
            },
            {
                "id": "entity:secrets/key.txt#k", "observedId": "entity:secrets/key.txt#k",
                "kind": "function", "name": "k", "label": "k()",
                "path": "secrets/key.txt", "confidence": "extracted",
            },
        ]  # fmt: skip
        facts["facts"]["dependencies"] = [
            {
                "from": "entity:src/auth.ts#validate",
                "to": "entity:secrets/key.txt#k",
                "relation": "calls",
                "confidence": "extracted",
            }
        ]
        ingest_structure(s, pid, facts=facts, trust_tier="trusted_local", project_slug="p")
        doc_row = s.scalars(select(DocumentModel).where(DocumentModel.doc_key == "d/one")).one()
        rid = revision_service.list_for_entity(
            s, EntityKind.DOCUMENT, doc_row.row_id, project_id=pid
        )[0].revision_id
        s.flush()
        yield rt.ReadContext(s, pid, POLICY, READ_TOKENS), {"rid": rid}


def _args(ids: dict[str, str]) -> dict[str, dict[str, Any]]:
    return {
        "context_get": {"target_kind": "question", "target_id": "Q-001"},
        "ctx_search": {"query": "Биллинг"},
        "doc_get": {"doc_key": "d/one"},
        "doc_section_get": {"doc_key": "d/one", "anchor": "intro"},
        "question_get": {"question_id": "Q-001"},
        "adr_get": {"adr_id": "ADR-001"},
        "task_get": {"task_id": "T-001"},
        "story_get": {"story_id": "US-001"},
        "finding_get": {"finding_uid": "f1"},
        "relations": {"ref": "question:Q-001"},
        "revision_get": {"revision_id": ids["rid"]},
        "revision_list": {"kind": "document", "ref": "d/one"},
        "activity_list": {},
        "structure_context": {"path": "src/auth.ts"},
        "code_excerpt": {"ref": "src/auth.ts#L1-L2"},
    }


def _call(
    env: tuple[rt.ReadContext, dict[str, str]], name: str, args: dict[str, Any]
) -> rt.ReadResult:
    return rt.call(env[0], name, args, allowed=READ_TOOL_NAMES)


@pytest.mark.parametrize("name", READ_TOOL_NAMES)
def test_each_tool_returns_result_with_refs(
    env: tuple[rt.ReadContext, dict[str, str]], name: str
) -> None:
    res = _call(env, name, _args(env[1])[name])
    assert res.error is None and res.refused is None, res
    assert res.text
    assert res.refs
    assert all(r.kind and r.ref for r in res.refs)
    assert 0 < res.tokens <= READ_TOKENS


def test_ignored_ref_is_refused_without_reading(
    env: tuple[rt.ReadContext, dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("документ под llm-ignore прочитан")

    monkeypatch.setattr(doc_service, "get", boom)
    monkeypatch.setattr(doc_service, "read_sections", boom)
    for name, args in (
        ("doc_get", {"doc_key": "d/secret"}),
        ("doc_section_get", {"doc_key": "d/secret", "anchor": "intro"}),
    ):
        res = _call(env, name, args)
        assert (res.refused, res.text) == ("llm-ignore", "")


def test_code_excerpt_under_ignore_is_refused(env: tuple[rt.ReadContext, dict[str, str]]) -> None:
    assert _call(env, "code_excerpt", {"ref": "secrets/key.txt"}).refused == "llm-ignore"
    ok = _call(env, "code_excerpt", {"ref": "src/auth.ts"})
    assert ok.refused is None and "validate" in ok.text


def test_restricted_document_is_refused(env: tuple[rt.ReadContext, dict[str, str]]) -> None:
    for name, args in (
        ("doc_get", {"doc_key": "d/restricted"}),
        ("context_get", {"target_kind": "document", "target_id": "d/restricted"}),
    ):
        assert _call(env, name, args).refused == "restricted"


def test_document_closed_by_its_file_is_refused(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    """DEBT-106: правило на путь файла закрывает документ базы во всех тулах, что его читают."""
    base, ids = env
    closed = (replace(base, policy=llm_privacy.load_policy(None, extra_ignore=["d/one.md"])), ids)
    for name, args in (
        ("doc_get", {"doc_key": "d/one"}),
        ("doc_section_get", {"doc_key": "d/one", "anchor": "intro"}),
        ("context_get", {"target_kind": "document", "target_id": "d/one"}),
        ("revision_get", {"revision_id": ids["rid"]}),
        ("revision_list", {"kind": "document", "ref": "d/one"}),
        ("relations", {"ref": "document:d/one"}),
    ):
        assert (_call(closed, name, args).refused, name) == ("llm-ignore", name)
    for name, args, line in (
        ("ctx_search", {"query": "Биллинг"}, "document:d/one"),
        ("activity_list", {}, "[doc:d/one]"),
    ):
        assert line in _call(env, name, args).text
        assert line not in _call(closed, name, args).text


def test_closed_document_revision_and_activity_are_refused(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    s = env[0].session
    row = s.scalars(select(DocumentModel).where(DocumentModel.doc_key == "d/restricted")).one()
    rid = revision_service.list_for_entity(
        s, EntityKind.DOCUMENT, row.row_id, project_id=env[0].project_id
    )[0].revision_id
    assert _call(env, "revision_get", {"revision_id": rid}).refused == "restricted"
    assert (
        _call(env, "revision_list", {"kind": "document", "ref": "d/secret"}).refused == "llm-ignore"
    )
    res = _call(env, "activity_list", {})
    assert "d/restricted" not in res.text and "d/secret" not in res.text
    assert res.refused_count > 0


def test_result_is_truncated_and_masked(env: tuple[rt.ReadContext, dict[str, str]]) -> None:
    ctx = env[0]
    doc = doc_service.get(ctx.session, ctx.project_id, "d/one")
    assert doc is not None and doc.row_id is not None
    doc_service.add_section(
        ctx.session, project_id=ctx.project_id, document_id=doc.row_id, anchor="big",
        heading="Big", level=2, position=1, author=AUTHOR,
        body=f"token = {SECRET}\n" + "длинный текст " * 400,
    )  # fmt: skip
    res = _call(env, "doc_section_get", {"doc_key": "d/one", "anchor": "big"})
    assert res.truncated is True
    assert len(res.text) <= READ_TOKENS * 4
    assert res.masked == 1
    assert SECRET not in res.text


def test_search_results_drop_ignored_hits(env: tuple[rt.ReadContext, dict[str, str]]) -> None:
    res = _call(env, "ctx_search", {"query": "Биллинг"})
    assert "document:d/one" in res.text
    assert "d/secret" not in res.text and "d/restricted" not in res.text
    assert res.refused_count >= 2


def test_unknown_tool_and_bad_args(env: tuple[rt.ReadContext, dict[str, str]]) -> None:
    ctx = env[0]
    with pytest.raises(rt.ReadToolError) as exc:
        rt.call(ctx, "nope", {}, allowed=READ_TOOL_NAMES)
    assert exc.value.code == "unknown_tool"
    with pytest.raises(rt.ReadToolError) as exc:
        rt.call(ctx, "doc_get", {"doc_key": "d/one"}, allowed=("question_get",))
    assert exc.value.code == "unknown_tool"
    for args, hint in (
        ({"doc_key": "d/one", "extra": 1}, "extra"),
        ({}, "doc_key"),
        ({"doc_key": 5}, "string"),
    ):
        with pytest.raises(rt.ReadToolError, match=hint) as exc:
            _call(env, "doc_get", args)
        assert exc.value.code == "bad_args"
    with pytest.raises(rt.ReadToolError, match="limit"):
        _call(env, "ctx_search", {"query": "x", "limit": 99})
    res = _call(env, "question_get", {"question_id": "Q-404"})
    assert (res.error, res.text) == ("not-found", "")


def test_context_get_does_not_embed_closed_module_spec(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    from cod_doc.infra.models import ModuleModel

    ctx = env[0]
    secret = ctx.session.scalars(
        select(DocumentModel).where(DocumentModel.doc_key == "d/secret")
    ).one()
    ctx.session.add(
        ModuleModel(
            project_id=ctx.project_id, module_id="M-1", name="Mod", status="active",
            spec_doc_id=secret.row_id,
        )
    )  # fmt: skip
    ctx.session.flush()
    res = _call(env, "context_get", {"target_kind": "module", "target_id": "M-1"})
    assert res.refused is None and "Биллинг считает" not in res.text


@pytest.mark.parametrize(
    ("key", "shown"), [("d/secret", False), ("d/restricted", False), ("d/one", True)]
)
def test_context_get_names_only_open_spec_of_the_story_module(
    env: tuple[rt.ReadContext, dict[str, str]], key: str, shown: bool
) -> None:
    ctx = env[0]
    story_service.create_section(
        ctx.session, project_id=ctx.project_id, key="mod", title="Mod", responsibility="за склад",
        spec_doc_key=key, author=AUTHOR,
    )  # fmt: skip
    story_service.assign_section(
        ctx.session, project_id=ctx.project_id, story_id="US-001", key="mod", author=AUTHOR
    )
    res = _call(env, "context_get", {"target_kind": "story", "target_id": "US-001"})
    assert "за склад" in res.text
    assert (f"spec_doc_key: {key}" in res.text) is shown
    assert (f"document:{key}" in res.sources) is shown


def test_read_tools_never_write(env: tuple[rt.ReadContext, dict[str, str]]) -> None:
    s = env[0].session
    s.flush()

    def counts() -> dict[str, int]:
        return {
            t.name: s.scalar(select(func.count()).select_from(t)) or 0
            for t in Base.metadata.sorted_tables
        }

    before = counts()
    for name, args in _args(env[1]).items():
        _call(env, name, args)
        assert not (s.new or s.dirty or s.deleted), name
    assert counts() == before


def test_tool_schemas_are_valid_function_defs() -> None:
    defs = rt.function_defs(READ_TOOL_NAMES)
    assert len(defs) == len(READ_TOOL_NAMES) == 15
    for d in defs:
        assert set(d) == {"type", "function"} and d["type"] == "function"
        fn = d["function"]
        assert set(fn) == {"name", "description", "parameters"}
        assert fn["name"] and fn["description"]
        assert fn["parameters"]["type"] == "object"
        assert fn["parameters"]["additionalProperties"] is False
    assert [d["function"]["name"] for d in rt.function_defs(["doc_get"])] == ["doc_get"]


def test_code_excerpt_gates_the_file_actually_read(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    # symlink внутри корня на закрытый файл — отказ; symlink наружу — такого файла в проекте нет
    assert _call(env, "code_excerpt", {"ref": "src/alias.txt"}).refused is not None
    res = _call(env, "code_excerpt", {"ref": "src/escape.txt"})
    assert (res.error, res.text) == ("not-found", "")


def test_code_excerpt_of_a_closed_document_is_refused(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    """Файл закрывает метка в нём самом и закрытый документ с прежним путём без ``docs/``."""
    root = Path(env[0].session.scalars(select(ProjectModel.root_path)).one())
    (root / "docs" / "d").mkdir(parents=True)
    for name in ("draft", "d/restricted"):
        label = "restricted" if name == "draft" else "internal"
        (root / "docs" / f"{name}.md").write_text(f"---\nsensitivity: {label}\n---\n# X\n\nтело\n")
        res = _call(env, "code_excerpt", {"ref": f"docs/{name}.md"})
        assert (res.refused, res.text, name) == ("restricted", "", name)


def test_code_excerpt_inside_a_private_key_is_masked(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    """DEBT-104: начала ключа в диапазоне нет, а его строки всё равно закрыты; номера те же."""
    root = Path(env[0].session.scalars(select(ProjectModel.root_path)).one())
    key = [f"MIIE{i}abcdefghij" for i in range(6)]
    (root / "src" / "conf.py").write_text(
        "\n".join(
            [
                "до = 1",
                "-----BEGIN RSA PRIVATE KEY-----",
                *key,
                "-----END RSA PRIVATE KEY-----",
                "после = 2",
                "ещё = 3",
            ]
        )
    )

    inside = _call(env, "code_excerpt", {"ref": "src/conf.py#L4-L6"})
    assert inside.text.splitlines()[1:] == [f"{n}: [masked:pem_private_key]" for n in (4, 5, 6)]
    tail = _call(env, "code_excerpt", {"ref": "src/conf.py#L8-L11"})
    assert tail.text.splitlines()[-2:] == ["10: после = 2", "11: ещё = 3"]
    whole = _call(env, "code_excerpt", {"ref": "src/conf.py"})
    assert whole.text.splitlines()[1] == "1: до = 1"
    assert not any(line in r.text for r in (inside, tail, whole) for line in key)


def test_activity_list_hides_every_document_scope_kind(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    res = _call(env, "activity_list", {})
    assert "d/secret" not in res.text and "d/restricted" not in res.text
    assert "d/one" in res.text
    assert _call(env, "activity_list", {"scope_kind": "document", "scope_id": "d/secret"}).refused
    sec = _call(env, "activity_list", {"scope_kind": "section", "scope_id": "d/restricted#intro"})
    assert sec.refused == "restricted"


def test_finding_get_and_search_gate_the_finding_path(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    assert _call(env, "finding_get", {"finding_uid": "f-sec"}).refused == "llm-ignore"
    assert _call(env, "finding_get", {"finding_uid": "f-doc"}).refused == "llm-ignore"
    assert _call(env, "finding_get", {"finding_uid": "f1"}).refused is None
    res = _call(env, "ctx_search", {"query": "утечка", "scope": "finding"})
    assert "f-sec" not in res.text and "f-doc" not in res.text


def test_structure_context_drops_ignored_dependencies(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    res = _call(env, "structure_context", {"path": "src/auth.ts"})
    assert "secrets/key.txt" not in res.text
    assert res.refused_count >= 1


def test_revision_get_refuses_unresolvable_owner(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    ctx = env[0]
    rev = revision_service.write(
        ctx.session,
        project_id=ctx.project_id,
        entity_kind=EntityKind.TASK,
        entity_id=99999,
        author=AUTHOR,
        diff="SECRET-DIFF",
    )
    res = _call(env, "revision_get", {"revision_id": rev.revision_id})
    assert res.refused is not None and "SECRET-DIFF" not in res.text
    story = story_service.get(ctx.session, "US-001", project_id=ctx.project_id)
    assert story is not None and story.row_id is not None
    rev2 = revision_service.write(
        ctx.session,
        project_id=ctx.project_id,
        entity_kind=EntityKind.STORY,
        entity_id=story.row_id,
        author=AUTHOR,
        diff="ok-diff",
    )
    assert _call(env, "revision_get", {"revision_id": rev2.revision_id}).refused is None


# --- ASI-089: источники, названные внутри результата --------------------------------------


def test_adr_get_hides_backlinks_from_closed_documents(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    ctx = env[0]
    for key in ("d/one", "d/restricted"):
        doc = doc_service.get(ctx.session, ctx.project_id, key)
        assert doc is not None and doc.row_id is not None
        doc_service.add_section(
            ctx.session, project_id=ctx.project_id, document_id=doc.row_id, anchor="adr",
            heading=f"Раздел {key}", level=2, position=1, body="Решено в ADR-001.", author=AUTHOR,
        )  # fmt: skip
    back = adr_service.backlinks(ctx.session, ctx.project_id, "ADR-001")["docs"]
    assert {d["doc_key"] for d in back} == {"d/one", "d/restricted"}  # предусловие
    res = _call(env, "adr_get", {"adr_id": "ADR-001"})
    assert res.refused is None
    assert "d/one" in res.text and "d/restricted" not in res.text
    assert "Раздел d/restricted" not in res.text


def test_revision_get_gates_documents_named_in_diff(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    """Владелец открыт, но JSON-дифф называет закрытый документ — как у линзы revision."""
    ctx = env[0]
    one = doc_service.get(ctx.session, ctx.project_id, "d/one")
    assert one is not None and one.row_id is not None
    rev = revision_service.write(
        ctx.session, project_id=ctx.project_id, entity_kind=EntityKind.DOCUMENT,
        entity_id=one.row_id, author=AUTHOR, diff=json.dumps({"to_doc_key": "d/restricted"}),
    )  # fmt: skip
    res = _call(env, "revision_get", {"revision_id": rev.revision_id})
    assert res.refused is not None and "d/restricted" not in res.text


def test_revision_get_refuses_unresolved_owner_even_if_diff_names_open_doc(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    """Владелец удалён: его sensitivity не установить — отказ, даже если дифф называет
    только открытый документ."""
    ctx = env[0]
    rev = revision_service.write(
        ctx.session, project_id=ctx.project_id, entity_kind=EntityKind.TASK, entity_id=99999,
        author=AUTHOR, diff="--- document:d/one+++ document:d/one@@\n-ТАЙНА-ВЛАДЕЛЬЦА",
    )  # fmt: skip
    res = _call(env, "revision_get", {"revision_id": rev.revision_id})
    assert res.refused is not None and "ТАЙНА-ВЛАДЕЛЬЦА" not in res.text


def _finding(ctx: rt.ReadContext, uid: str, body: str, payload: dict[str, Any] | None) -> None:
    fm = FindingModel(
        project_id=ctx.project_id, finding_uid=uid, source="routine", fingerprint=uid,
        severity="warn", title="Индексы", body=body, payload=payload, status="open",
    )  # fmt: skip
    ctx.session.add(fm)
    ctx.session.flush()
    search_service.index_finding(ctx.session, fm)


def test_finding_without_path_gates_documents_in_body_and_payload(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    ctx = env[0]
    _finding(ctx, "f-body", "Безымянные индексы: d/restricted, d/one.", None)
    _finding(ctx, "f-pay", "Раздел без роли.", {"scope_kind": "document", "doc_key": "d/secret"})
    _finding(ctx, "f-open", "Безымянные индексы: d/one.", None)
    assert _call(env, "finding_get", {"finding_uid": "f-body"}).refused is not None
    assert _call(env, "finding_get", {"finding_uid": "f-pay"}).refused is not None
    assert _call(env, "finding_get", {"finding_uid": "f-open"}).refused is None
    res = _call(env, "ctx_search", {"query": "Индексы", "scope": "finding"})
    assert "f-open" in res.text
    assert "f-body" not in res.text and "f-pay" not in res.text


def test_structure_context_refuses_restricted_document_path(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    assert _call(env, "structure_context", {"path": "d/restricted.md"}).refused == "restricted"


def test_search_hides_document_deleted_from_db_but_left_in_index(
    env: tuple[rt.ReadContext, dict[str, str]],
) -> None:
    ctx = env[0]
    _doc(ctx.session, ctx.project_id, "d/gone")
    assert "d/gone" in _call(env, "ctx_search", {"query": "Биллинг"}).text  # предусловие
    ctx.session.execute(delete(DocumentModel).where(DocumentModel.doc_key == "d/gone"))
    res = _call(env, "ctx_search", {"query": "Биллинг"})
    assert "d/gone" not in res.text and "document:d/one" in res.text
