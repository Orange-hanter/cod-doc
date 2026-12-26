"""Колонки-enum документа, связи, модуля и события: в БД и в ``sync_op`` — те же строки.

DEBT-090, DEBT-091. ``StrEnumType`` меняет только то, что видит Python: DDL, строка БД и
операция синхронизации прежние, иначе реплика старой версии не прочла бы правку новой.
Значение, которого эта версия не знает, читается строкой и не роняет ни список, ни захват.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
import yaml
from sqlalchemy import select, text

from cod_doc.domain.entities import DocumentType, PersonaKind, Sensitivity
from cod_doc.infra import sync_capture as cap
from cod_doc.infra.db import transactional
from cod_doc.infra.models import DocumentModel, ModuleModel, RelationModel
from cod_doc.mcp.tools._db import doc_to_dict
from cod_doc.services import (
    adr_service,
    doc_service,
    import_service,
    llm_privacy,
    persona_service,
    projection_service,
    relation_service,
)
from cod_doc.services.assist_service import lens_context
from cod_doc.services.sync_service import pull, push
from cod_doc.services.validation import ValidationError
from tests.services.sync import _replicas as r

if TYPE_CHECKING:
    from pathlib import Path

_SOURCE = """---
type: specification
status: archived
sensitivity: confidential
---

# Док

## Раздел

Текст.
"""
_NO_RULES = llm_privacy.PrivacyPolicy(ignore=(), mask=())


@pytest.fixture
def a(tmp_path: Path):
    replica = r.replica_a(tmp_path)
    yield replica
    replica.engine.dispose()


def _shipped(rep: r.Replica, entity: str, column: str) -> list[object]:
    """Значения поля во всех операциях сущности — из JSON-текста строки ``sync_op``."""
    with rep.engine.connect() as conn:
        rows = conn.execute(
            text("select fields from sync_op where entity_kind = :e order by rowid"), {"e": entity}
        ).scalars()
        fields = [json.loads(row) for row in rows]
    return [f[column] for f in fields if column in f]


def _stored(rep: r.Replica, doc_key: str) -> tuple[str, str, str]:
    with rep.engine.connect() as conn:
        return tuple(
            conn.execute(
                text("select type, status, sensitivity from document where doc_key = :k"),
                {"k": doc_key},
            ).one()
        )


def _spoil(rep: r.Replica, doc_key: str, **values: str) -> None:
    """Значение новее этой версии: пишется мимо моделей, как его принёс бы другой код."""
    with rep.engine.begin() as conn:
        for column, value in values.items():
            conn.execute(
                text(f"update document set {column} = :v where doc_key = :k"),
                {"v": value, "k": doc_key},
            )


def test_document_import_edit_and_apply_write_plain_strings(tmp_path: Path, a: r.Replica) -> None:
    with transactional(a.sf) as s:
        import_service.import_markdown(
            s, project_id=a.project_id, doc_key="doc", raw_markdown=_SOURCE, author=r.AUTHOR
        )
    imported = _stored(a, "doc")
    assert imported == ("module-spec", "deprecated", "confidential")

    with transactional(a.sf) as s:
        doc_service.update_metadata(
            s,
            project_id=a.project_id,
            document_id=r.doc_id(a, "doc"),
            type=DocumentType.GUIDE,
            sensitivity=Sensitivity.INTERNAL,
            allow_declassify=True,
            author=r.AUTHOR,
        )
    assert _stored(a, "doc") == ("guide", "deprecated", "internal")
    assert _shipped(a, "document", "type")[-1] == "guide"

    store = r.remote(tmp_path)
    b = r.replica_b(tmp_path, a)
    push.push(a.sf, r.SLUG, author=r.AUTHOR, store=store)
    pull.pull(b.sf, r.SLUG, author=r.AUTHOR, store=store)
    assert _stored(b, "doc") == ("guide", "deprecated", "internal")
    b.engine.dispose()


def test_reimport_keeps_enum_strings_and_unknown_values(a: r.Replica) -> None:
    """Повторный импорт без ключей frontmatter оставляет значения строки, даже незнакомые."""
    r.make_doc(a, "doc", {"s": "x"})
    _spoil(a, "doc", type="novel", status="paused")
    with transactional(a.sf) as s:
        import_service.import_or_update_markdown(
            s,
            project_id=a.project_id,
            doc_key="doc",
            raw_markdown="# Док\n\n## S\n\ny\n",
            author=r.AUTHOR,
        )
    assert _stored(a, "doc") == ("novel", "paused", "internal")


def test_exported_frontmatter_is_plain_yaml(a: r.Replica) -> None:
    r.make_doc(a, "doc", {"s": "x"})
    with transactional(a.sf) as s:
        block = projection_service.render_markdown(s, r.doc_id(a, "doc")).split("---\n")[1]
    front = yaml.safe_load(block)
    assert (front["type"], front["status"], front["sensitivity"]) == (
        "module-spec",
        "draft",
        "internal",
    )


def test_unknown_type_and_status_do_not_break_list_or_capture(a: r.Replica) -> None:
    r.make_doc(a, "doc", {"s": "x"})
    _spoil(a, "doc", type="novel", status="paused")
    with transactional(a.sf) as s:
        listed = [doc_to_dict(d) for d in doc_service.list_for_project(s, a.project_id)]
    assert [(d["type"], d["status"]) for d in listed] == [("novel", "paused")]

    with transactional(a.sf) as s:
        doc_service.update_metadata(
            s,
            project_id=a.project_id,
            document_id=r.doc_id(a, "doc"),
            title="Новый",
            author=r.AUTHOR,
        )
    assert _shipped(a, "document", "title")[-1] == "Новый"


def test_unknown_sensitivity_is_closed_everywhere(a: r.Replica) -> None:
    """Прежде такой документ не читался вовсе; теперь читается, но никуда не отдаётся."""
    r.make_doc(a, "doc", {"s": "тайна"})
    _spoil(a, "doc", sensitivity="embargo")
    before = len(_shipped(a, "document", "title"))
    with transactional(a.sf) as s:
        doc_id = r.doc_id(a, "doc")
        assert "тайна" not in projection_service.render_markdown(s, doc_id, audience="restricted")
        closed = lens_context.source_closed(s, a.project_id, "document:doc", _NO_RULES)
        assert closed == "restricted"
        with pytest.raises(ValidationError, match="embargo → restricted"):
            doc_service.update_metadata(
                s,
                project_id=a.project_id,
                document_id=doc_id,
                sensitivity=Sensitivity.RESTRICTED,
                author=r.AUTHOR,
            )
    with transactional(a.sf) as s:
        s.scalars(select(DocumentModel)).one().title = "Новый"
    assert len(_shipped(a, "document", "title")) == before


def test_relation_module_and_event_store_plain_strings(a: r.Replica) -> None:
    with transactional(a.sf) as s:
        cap.set_author(s, r.AUTHOR)
        s.add(ModuleModel(project_id=a.project_id, module_id="M1", name="Ядро", status="active"))
        persona_service.create(
            s, project_id=a.project_id, key="dev", title="Инженер", kind=PersonaKind.HUMAN,
            author=r.AUTHOR,
        )  # fmt: skip
        adr = adr_service.create(s, project_id=a.project_id, title="Решение", author=r.AUTHOR)
    r.make_task(a, "DEM-001")
    with transactional(a.sf) as s:
        relation_service.relate(
            s,
            project_id=a.project_id,
            from_ref="task:DEM-001",
            type="relates_to",
            to_ref=f"adr:{adr.adr_id}",
            author=r.AUTHOR,
        )
        edge = s.scalars(select(RelationModel)).one()
        ends = (str(edge.from_kind), str(edge.to_kind))
    assert set(ends) == {"task", "adr"}  # симметричный тип сам выбирает порядок концов
    assert _shipped(a, "module", "status") == ["active"]
    assert _shipped(a, "relation", "from_kind") == [ends[0]]
    assert _shipped(a, "relation", "to_kind") == [ends[1]]
    with a.engine.connect() as conn:  # события операций не дают (sync_registry, решение 19)
        kinds = conn.execute(text("select distinct actor_kind from activity_event")).scalars()
        assert list(kinds) == ["human"]
