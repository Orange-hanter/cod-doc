"""``saved_row_id`` снимает ``None`` только с сохранённой сущности (DEBT-084)."""

from __future__ import annotations

import pytest

from cod_doc.domain.entities import Project, saved_row_id
from cod_doc.domain.ids import ProjectId


def test_saved_row_id_returns_the_number_or_fails() -> None:
    project = Project(slug="demo", title="Demo", root_path="/tmp/demo")
    with pytest.raises(ValueError, match="Project ещё не сохранена"):
        saved_row_id(project)
    project.row_id = ProjectId(7)
    assert saved_row_id(project) == 7
