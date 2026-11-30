"""ASI-043: у каждой операции CURATOR_OPS — схема аргументов, и она же её allowlist."""

from __future__ import annotations

from typing import Any

import pytest

from cod_doc.services.curator_ops import CURATOR_OPS, ApplyContext, CuratorOpError


@pytest.mark.parametrize("name", sorted(CURATOR_OPS))
def test_every_op_documents_each_argument(name: str) -> None:
    params = CURATOR_OPS[name].params
    assert params.required, name  # предмет операции всегда задан аргументом
    assert not params.required.keys() & params.optional.keys()
    about = {**params.required, **params.optional}
    assert all(isinstance(d, str) and d.strip() for d in about.values()), about


@pytest.mark.parametrize("name", sorted(CURATOR_OPS))
def test_schema_is_the_allowlist_of_preview_and_apply(name: str) -> None:
    op, params = CURATOR_OPS[name], CURATOR_OPS[name].params
    full: dict[str, Any] = dict.fromkeys([*params.required, *params.optional], "x")
    halves = (
        lambda a: op.preview(None, 0, a),  # type: ignore[arg-type]
        lambda a: op.apply(None, 0, a, "human:x", ApplyContext()),  # type: ignore[arg-type]
    )
    # Схема проверяется до обращения к БД: сессия None не успевает понадобиться.
    for call in halves:
        with pytest.raises(CuratorOpError, match=r"вне допустимого набора: \['zz_extra'\]"):
            call({**full, "zz_extra": 1})
        with pytest.raises(CuratorOpError) as exc:
            call({})
        assert str(exc.value) == f"нет обязательных аргументов: {list(params.required)}"
