"""Значение enum-колонки (член или чужая строка) даёт те же canonical-байты, что строка."""

from __future__ import annotations

import pytest

from cod_doc.domain.entities import TaskStatus
from cod_doc.infra.models.types import StrEnumType
from cod_doc.services.sync_service import changeset as cs


def _op(status: str) -> cs.Op:
    return cs.Op(
        op_id="01J",
        hlc="1700000000000.0000.abcdef012345",
        entity_kind="task",
        entity_uid="u1",
        kind=sorted(cs.OP_KINDS)[0],
        fields={"status": status},
        base={"status": status},
        author="a",
    )


@pytest.mark.parametrize("stored", ["done", "review"])
def test_enum_column_value_has_string_bytes(stored: str) -> None:
    loaded = StrEnumType(TaskStatus, 16).process_result_value(stored, None)  # type: ignore[arg-type]
    assert loaded is not None
    assert cs.canonical_json({"status": loaded}) == cs.canonical_json({"status": stored})
    assert cs.canonical_json(_op(loaded).to_dict()) == cs.canonical_json(_op(stored).to_dict())
