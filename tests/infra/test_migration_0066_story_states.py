"""COR-033: 0066 раскладывает прежний ``accepted`` и не трогает остальное."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

from tests._alembic import run_alembic
from tests._json import as_json
from tests.infra.test_migration_0049_preserves_data import _down_revision, _insert, _now, _schema
from tests.infra.test_migration_0064_story_section_boundaries import _run

if TYPE_CHECKING:
    from pathlib import Path

_THIS = "0066_story_states"
_PREVIOUS = _down_revision(_THIS)

#: история → (прежний статус, [(статус задачи, отношение)], новый статус)
_CASES: dict[str, tuple[str, list[tuple[str, str]], str]] = {
    "US-001": ("accepted", [], "ready"),
    "US-002": ("accepted", [("todo", "implemented_by"), ("pending", "implemented_by")], "ready"),
    "US-003": ("accepted", [("cancelled", "implemented_by")], "ready"),
    "US-004": ("accepted", [("done", "specified_in")], "ready"),
    "US-005": ("accepted", [("in_progress", "implemented_by")], "in_progress"),
    "US-006": ("accepted", [("in-progress", "implemented_by")], "in_progress"),
    "US-007": ("accepted", [("in_review", "implemented_by")], "in_progress"),
    "US-008": ("accepted", [("todo", "implemented_by"), ("done", "implemented_by")], "in_progress"),
    "US-009": ("draft", [("done", "implemented_by")], "draft"),
    "US-010": ("delivered", [("done", "implemented_by")], "delivered"),
    "US-011": ("deferred", [("in_progress", "implemented_by")], "deferred"),
}


def _seed(db_path: Path) -> None:
    now = _now()
    conn = sqlite3.connect(db_path)
    try:
        for pid in (1, 2):
            _insert(
                conn, "project", row_id=pid, slug=f"p{pid}", title="P", root_path=f"/tmp/p{pid}",
                config_json="{}", created=now, updated=now,
            )  # fmt: skip
            _insert(
                conn, "plan", row_id=pid, uid=f"p{pid}", project_id=pid, scope="pl", rank="a1",
                created=now, last_updated=now,
            )  # fmt: skip
            _insert(
                conn, "plan_section", row_id=pid, uid=f"s{pid}", plan_id=pid, letter="A", title="A",
                slug="A-A", position=0, rank="a1",
            )  # fmt: skip
        # Сосед по БД с тем же task_id: его `done` не должен сдвинуть US-002 проекта 1.
        tasks = [(2, "T-US-002-0", "done")]
        for i, (sid, (status, links, _)) in enumerate(_CASES.items(), 1):
            _insert(
                conn, "user_story", row_id=i, uid=f"u{i}", project_id=1, story_id=sid,
                narrative="n", status=status, priority="low", created=now, last_updated=now,
            )  # fmt: skip
            for n, (task_status, relation) in enumerate(links):
                ref = f"T-{sid}-{n}"
                tasks.append((1, ref, task_status))
                _insert(
                    conn, "story_link", uid=f"l{ref}", story_id=i, to_kind="task", to_ref=ref,
                    relation=relation,
                )  # fmt: skip
        for pid, ref, task_status in tasks:
            _insert(
                conn, "task", uid=f"t{pid}{ref}", project_id=pid, task_id=ref, plan_id=pid,
                section_id=pid, title="t", status=task_status, type="feature", priority="low",
                created=now, last_updated=now,
            )  # fmt: skip
        conn.commit()
    finally:
        conn.close()


def test_every_branch_up_and_down(tmp_path: Path) -> None:
    db_path = tmp_path / "seeded.db"
    url = f"sqlite:///{db_path}"
    run_alembic("upgrade", _PREVIOUS, db_url=url)
    _seed(db_path)
    schema = _schema(db_path)
    links = _run(db_path, "SELECT count(*) FROM story_link")

    def statuses() -> dict[str, str]:
        return dict(as_json(_run(db_path, "SELECT story_id, status FROM user_story")))

    run_alembic("upgrade", _THIS, db_url=url)
    assert statuses() == {sid: new for sid, (_, _, new) in _CASES.items()}
    assert _schema(db_path) == schema
    assert _run(db_path, "SELECT count(*) FROM story_link") == links

    _run(db_path, "UPDATE user_story SET status = 'in_review' WHERE story_id = 'US-005'")
    _run(db_path, "UPDATE user_story SET status = 'accepted' WHERE story_id = 'US-006'")
    run_alembic("downgrade", _PREVIOUS, db_url=url)
    assert statuses() == {sid: old for sid, (old, _, _) in _CASES.items()}
