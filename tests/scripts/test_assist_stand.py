"""ASI-048: стенд браузерных проверок ассистента (``scripts/assist_stand.py``).

Стенд запускается подпроцессом, как его зовёт человек: скрипт чистит окружение
``COD_DOC_*`` и подменяет ``COD_DOC_HOME`` сам, в процессе pytest это протекло бы.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from cod_doc.config import Config
from cod_doc.services.assist_service import protocol
from cod_doc.services.curator_ops import CURATOR_OPS
from tests._scripted_adapter import ScriptedAdapter

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "assist_stand.py"
SCENARIOS = REPO_ROOT / "scripts" / "assist_stand" / "scenarios"


def _stand(*args: str, real_db: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if real_db is not None:  # «настоящая» БД из окружения пользователя
        env["COD_DOC_DB_URL"] = f"sqlite:///{real_db}"
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _rows(db: Path, sql: str) -> list[tuple[Any, ...]]:
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as con:
        return con.execute(sql).fetchall()


def test_init_seeds_project(tmp_path: Path) -> None:
    stand = tmp_path / "stand"
    real_db = tmp_path / "real.db"
    first = _stand("init", "--dir", str(stand), real_db=real_db)
    assert first.returncode == 0, first.stderr
    # повторный init пересоздаёт каталог
    res = _stand("init", "--dir", str(stand), real_db=real_db)
    assert res.returncode == 0, res.stderr
    assert not real_db.exists(), "init писал в БД из COD_DOC_DB_URL окружения"
    db = stand / "repo" / ".cod-doc" / "state.db"
    assert _rows(db, "SELECT slug FROM project") == [("assist-demo",)]
    assert _rows(db, "SELECT question_id, owner FROM open_question") == [("Q-001", None)]
    assert _rows(db, "SELECT count(*) FROM open_question_option") == [(1,)]
    assert _rows(
        db,
        "SELECT count(*) FROM section JOIN document d ON d.row_id = section.document_id"
        " WHERE d.doc_key = 'guide'",
    ) == [(3,)]
    assert _rows(db, "SELECT status FROM document WHERE doc_key = 'guide'") == [("draft",)]
    assert _rows(
        db,
        "SELECT section.anchor FROM section JOIN document d ON d.row_id = section.document_id"
        " WHERE d.doc_key = 'guide' AND section.body = ''",
    ) == [("examples",)]
    assert _rows(
        db,
        "SELECT count(*) FROM section JOIN document d ON d.row_id = section.document_id"
        " WHERE d.doc_key = 'empty-doc'",
    ) == [(0,)]
    assert _rows(db, "SELECT count(*) FROM document WHERE doc_key = 'empty-doc'") == [(1,)]
    assert _rows(
        db,
        "SELECT c.anchor, c.status FROM doc_comment c JOIN document d ON d.row_id = c.document_id"
        " WHERE d.doc_key = 'guide'",
    ) == [("formats", "open"), ("formats", "open")]
    assert _rows(db, "SELECT count(*) FROM task WHERE coalesce(acceptance, '') = ''") == [(1,)]
    assert _rows(db, "SELECT count(*) FROM plan") == [(1,)]
    assert _rows(db, "SELECT count(*) FROM plan_section") == [(1,)]
    assert _rows(db, "SELECT story_id FROM user_story") == [("US-001",)]
    assert _rows(db, "SELECT count(*) FROM story_acceptance") == [(1,)]
    assert _rows(db, "SELECT adr_id, status FROM adr") == [("ADR-001", "proposed")]
    assert _rows(db, "SELECT source, status FROM finding") == [("routine", "open")]
    assert _rows(
        db,
        "SELECT section.anchor FROM section JOIN document d ON d.row_id = section.document_id"
        " WHERE d.doc_key = 'faq' AND section.body LIKE '%(old-guide.md)%'",
    ) == [("links",)]

    home = stand / "home"
    cfg = (home / "config.yaml").read_text()
    for line in ("agent_enabled: false", "llm_adapter: scripted", "api_key: sk-stand"):
        assert line in cfg, line
    assert json.loads((home / "adapters.json").read_text()) == [
        {"name": "scripted", "module": "tests._scripted_adapter", "class": "ScriptedAdapter"}
    ]
    assert json.loads((stand / "scenario.json").read_text()) == json.loads(
        (SCENARIOS / "answer.json").read_text()
    )
    assert f"serve --dir {stand} --port 8791" in res.stdout


def test_serve_env_drops_user_cod_doc_vars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = importlib.util.spec_from_file_location("assist_stand", SCRIPT)
    assert spec is not None and spec.loader is not None
    stand_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(stand_mod)
    monkeypatch.setenv("COD_DOC_DB_URL", "sqlite:////real/state.db")
    monkeypatch.setenv("COD_DOC_LLM_ADAPTER", "openai_compat")
    env = stand_mod.stand_env(tmp_path)
    assert "COD_DOC_DB_URL" not in env and "COD_DOC_LLM_ADAPTER" not in env
    assert env["COD_DOC_HOME"] == str(tmp_path / "home")
    assert env["COD_DOC_ASSIST_SCRIPT"] == str(tmp_path / "scenario.json")
    assert env["PYTHONPATH"].split(os.pathsep)[0] == str(REPO_ROOT)


def test_init_refuses_foreign_directory(tmp_path: Path) -> None:
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("чужое")
    res = _stand("init", "--dir", str(foreign))
    assert res.returncode != 0
    assert (foreign / "keep.txt").read_text() == "чужое"
    inside = _stand("init", "--dir", str(REPO_ROOT / "stand-inside-repo"))
    assert inside.returncode != 0
    assert not (REPO_ROOT / "stand-inside-repo").exists()


def test_scenario_switch_keeps_db(tmp_path: Path) -> None:
    stand = tmp_path / "stand"
    assert _stand("init", "--dir", str(stand)).returncode == 0
    db = stand / "repo" / ".cod-doc" / "state.db"
    before = db.stat().st_mtime_ns
    res = _stand("scenario", "--dir", str(stand), "clarify")
    assert res.returncode == 0, res.stderr
    assert db.stat().st_mtime_ns == before
    assert json.loads((stand / "scenario.json").read_text()) == json.loads(
        (SCENARIOS / "clarify.json").read_text()
    )
    assert _stand("scenario", "--dir", str(stand), "nope").returncode != 0


async def _chat(adapter: Any) -> Any:
    return await adapter.chat([], [], model="m", max_tokens=10)


async def test_scripted_adapter_from_config_reads_scenario(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "s.json"
    script.write_text(
        json.dumps(
            {
                "loop": True,
                "steps": [
                    {"text": "первый", "usage": {"prompt": 7, "completion": 3}},
                    {"json": {"action": "ready"}, "delay_ms": 1500},
                    {"tool_call": {"name": "question_get", "arguments": {"question_id": "Q-001"}}},
                    {"error": {"status": 500}},
                ],
            }
        )
    )
    monkeypatch.delenv("COD_DOC_ASSIST_SCRIPT", raising=False)
    with pytest.raises(RuntimeError, match="COD_DOC_ASSIST_SCRIPT"):
        ScriptedAdapter.from_config(Config())
    monkeypatch.setenv("COD_DOC_ASSIST_SCRIPT", str(script))

    first = await _chat(ScriptedAdapter.from_config(Config()))
    assert first.choices[0].message.content == "первый"
    assert (first.usage.prompt_tokens, first.usage.completion_tokens) == (7, 3)
    # следующий ход создаёт новый адаптер, сценарий продолжается с места
    adapter = ScriptedAdapter.from_config(Config())
    started = time.monotonic()
    second = await _chat(adapter)
    assert time.monotonic() - started >= 1.5
    assert json.loads(second.choices[0].message.content) == {"action": "ready"}
    third = await _chat(adapter)
    assert third.choices[0].message.tool_calls[0].function.name == "question_get"
    with pytest.raises(Exception, match="500"):
        await _chat(adapter)
    again = await _chat(adapter)  # loop: true — с начала
    assert again.choices[0].message.content == "первый"


#: Аргументы, которые ход дописывает из предмета сессии (``proposals._SUBJECT``): id ревизии
#: в сценарии не записать — стенд создаёт её при каждом прогоне.
_FROM_SUBJECT: dict[str, dict[str, str]] = {"revision_annotate": {"revision_id": "01J0REV"}}


@pytest.mark.parametrize(
    "name",
    [
        "answer",
        "stream_answer",
        "clarify",
        "propose",
        "adr_draft",
        "slow",
        "error",
        "expand",
        "apply_comments",
        "shorten",
        "check_doc",
        "fill_section",
        "story_tasks",
        "why_priority",
        "close_draft",
        "explain_revision",
        "annotate",
    ],
)
def test_scenarios_match_action_schema(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    path = SCENARIOS / f"{name}.json"
    data = json.loads(path.read_text())
    steps = data["steps"]
    assert steps
    for step in steps:
        if "json" in step:
            protocol.validate_action(step["json"])
            for prop in step["json"].get("proposals", ()):  # аргументы — по params операции
                pinned = _FROM_SUBJECT.get(prop["op"], {})
                CURATOR_OPS[prop["op"]].params.check({**pinned, **prop["args"]})
    monkeypatch.setenv("COD_DOC_ASSIST_SCRIPT", str(path))
    assert ScriptedAdapter.from_config(Config()).remaining == len(steps)


def test_e2e_scenarios_exist() -> None:
    """ASI-064: сценарии e2e лежат в стенде (валидность — в test_scenarios_match_action_schema)."""
    for name in ("clarify", "slow", "adr_draft", "shorten"):
        assert (SCENARIOS / f"{name}.json").is_file(), name
