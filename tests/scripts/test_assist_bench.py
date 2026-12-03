"""ASI-042: ``scripts/assist_bench.py`` (RFC 37 §19.3).

Модуль грузится по пути файла (скрипт вне пакета); исполнитель команд подменяется
записывающей заглушкой, БД-фикстура собирается настоящей миграцией и прямыми INSERT.
Эталон отчёта — числа, выведенные из ``fixtures/assist_bench_runs.jsonl`` вручную.
"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests._alembic import run_alembic

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "assist_bench.py"
FIXTURE = Path(__file__).parent / "fixtures" / "assist_bench_runs.jsonl"

_spec = importlib.util.spec_from_file_location("assist_bench", SCRIPT)
assert _spec is not None
assert _spec.loader is not None
bench = importlib.util.module_from_spec(_spec)
sys.modules["assist_bench"] = bench
_spec.loader.exec_module(bench)

_DEFAULTS = {"INTEGER": 0, "BOOLEAN": 0, "JSON": "{}", "DATETIME": "2026-01-01 00:00:00"}


def _insert(con: sqlite3.Connection, table: str, **values: object) -> int:
    """INSERT с заполнением NOT NULL-колонок без значения по типу."""
    row = dict(values)
    for _, name, typ, notnull, default, pk in con.execute(f"PRAGMA table_info({table})"):
        if name not in row and notnull and default is None and not pk:
            row[name] = _DEFAULTS.get(typ.split("(")[0].upper(), "")
    cols = ", ".join(row)
    cur = con.execute(
        f"INSERT INTO {table} ({cols}) VALUES ({', '.join('?' * len(row))})", tuple(row.values())
    )
    return int(cur.lastrowid or 0)


def _corpus(db: Path) -> None:
    run_alembic("upgrade", "head", db_url=f"sqlite:///{db}")
    con = sqlite3.connect(db)
    pid = _insert(con, "project", slug="p", title="p", root_path="/nonexistent/p")
    for i in range(40):  # нечётные — с вариантами
        qid = _insert(
            con, "open_question", project_id=pid, question_id=f"Q-{i:03d}", status="open",
            title="t", question="q",
        )  # fmt: skip
        if i % 2:
            _insert(con, "open_question_option", question_row_id=qid, position=0, title="o")
    _insert(con, "open_question", project_id=pid, question_id="Q-999", status="resolved")
    for i in range(25):
        status = "draft" if i == 0 else "active"
        did = _insert(
            con, "document", project_id=pid, doc_key=f"d/{i:02d}", status=status, type="spec",
            title="t", path=f"d{i}.md",
        )  # fmt: skip
        if i != 1:  # d/01 — без секций
            _insert(
                con, "section", document_id=did, anchor="a", heading="h", level=1, position=0,
                body="x" * (10 + i),
            )  # fmt: skip
    plan = _insert(con, "plan", project_id=pid, scope="s")
    sec = _insert(con, "plan_section", plan_id=plan)
    for i in range(12):
        _insert(
            con, "task", project_id=pid, task_id=f"T-{i:02d}", plan_id=plan, section_id=sec,
            title="t", status="todo", description="d" if i else "  ",
        )  # fmt: skip
    con.commit()
    con.close()


class Recorder:
    """Заглушка исполнителя: пишет вызовы, на `ask turn` отвечает JSON хода."""

    def __init__(self, *, turn_rc: int = 0, proposals: tuple[str, ...] = ()) -> None:
        self.calls: list[list[str]] = []
        self.envs: list[tuple[dict[str, str], Path]] = []
        self.turn_rc = turn_rc
        self.proposals = proposals

    def __call__(self, argv, env, cwd, timeout):
        self.calls.append(argv)
        self.envs.append((env, cwd))
        if "turn" in argv:
            if self.turn_rc not in (0, 6):
                return self.turn_rc, json.dumps({"ok": False, "error": {"message": "бюджет"}})
            mode = argv[argv.index("--mode") + 1]
            props = list(self.proposals) if mode == "generate" else []
            return self.turn_rc, json.dumps(
                {"session_id": "AS-1", "turn_no": 1, "stopped": "answered", "messages": [],
                 "proposals": props, "tokens_in": 10, "tokens_out": 5}
            )  # fmt: skip
        if "approve" in argv:
            return 0, json.dumps({"approval": {"status": "approved"}})
        return 0, "{}"

    def of(self, *words: str) -> list[list[str]]:
        return [c for c in self.calls if all(w in c for w in words)]


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    wd = tmp_path / "wd"
    wd.mkdir()
    _corpus(wd / "state.db")
    (wd / "bench.json").write_text(json.dumps({"project": "p", "source_db": "src"}))
    return wd


def test_select_is_deterministic(workdir: Path) -> None:
    ign = workdir / "project" / ".cod-doc"
    ign.mkdir(parents=True)
    (ign / "llm-ignore").write_text("doc:d/02\n")
    a, b = bench.select(workdir, tasks=5), bench.select(workdir, tasks=5)
    assert a["items"] == b["items"]
    assert a["counts"] == {"question": 20, "document": 10, "task": 5}
    assert a["shortfall"] == {}
    refs = {i["ref"] for i in a["items"] if i["kind"] == "document"}
    assert refs.isdisjoint({"d/00", "d/01", "d/02"})  # draft, без секций, llm-ignore
    assert "T-00" not in {i["ref"] for i in a["items"]}  # пустое описание
    strata = [i["stratum"] for i in a["items"] if i["kind"] == "question"]
    assert strata.count("with_options") == strata.count("without_options") == 10


def test_select_records_shortfall(workdir: Path) -> None:
    m = bench.select(workdir, questions=50)
    assert m["counts"]["question"] == 40
    assert m["shortfall"] == {"question": 10}


def test_run_calls_cli_per_matrix_cell(workdir: Path) -> None:
    bench.select(workdir, tasks=5)
    rec = Recorder(proposals=("ap-1",))
    assert bench.run(workdir=workdir, label="x", cod_doc=["cod-doc"], runner=rec) == 0
    turns = rec.of("ask", "turn")
    modes = [c[c.index("--mode") + 1] for c in turns]
    assert (len(turns), modes.count("discuss"), modes.count("generate"), modes.count("check")) == (
        80, 35, 35, 10,
    )  # fmt: skip
    assert len(rec.of("approval", "approve")) == 35  # по одному предложению на generate
    assert len(rec.of("ask", "close")) == 80
    assert all("--no-summarize" in c for c in rec.of("ask", "close"))
    env, cwd = rec.envs[0]
    assert cwd == workdir
    assert env["COD_DOC_HOME"] == str(workdir / "home")
    assert env["COD_DOC_DB_URL"] == f"sqlite:///{workdir / 'state.db'}"
    assert "FORCE_COLOR" not in env
    rows = [json.loads(x) for x in (workdir / "runs-x.jsonl").read_text().splitlines()]
    assert len(rows) == 80
    assert rows[1]["proposals"][0]["apply"] == "approved"


def test_run_resumes(workdir: Path) -> None:
    bench.select(workdir, tasks=5)
    first = Recorder()
    bench.run(workdir=workdir, label="x", cod_doc=["cod-doc"], runner=first, limit=30)
    assert len(first.of("ask", "turn")) == 30
    second = Recorder()
    bench.run(workdir=workdir, label="x", cod_doc=["cod-doc"], runner=second)
    assert len(second.of("ask", "turn")) == 50
    cells = [json.loads(x)["cell"] for x in (workdir / "runs-x.jsonl").read_text().splitlines()]
    assert len(cells) == len(set(cells)) == 80


def test_tasks_are_off_by_default_until_task_lens(workdir: Path) -> None:
    # замер: линзы задачи нет (секция F), каждая ячейка задачи падала с exit 1
    assert bench._parser().parse_args(["select", "--workdir", "w"]).tasks == 0
    m = bench.select(workdir)
    assert (m["counts"]["task"], m["shortfall"]) == (0, {})
    (workdir / "runs-e.jsonl").write_text("")
    assert "- задачи не замерялись: линзы задачи ещё нет" in bench.report(workdir, ["e"])


def test_run_refuses_live_db(tmp_path: Path) -> None:
    rec = Recorder()
    assert bench.run(workdir=tmp_path, label="x", cod_doc=["cod-doc"], runner=rec) == 2
    assert rec.calls == []


def test_cli_error_is_recorded_not_fatal(workdir: Path) -> None:
    bench.select(workdir)
    rec = Recorder(turn_rc=3)
    assert bench.run(workdir=workdir, label="x", cod_doc=["cod-doc"], runner=rec, limit=3) == 0
    rows = [json.loads(x) for x in (workdir / "runs-x.jsonl").read_text().splitlines()]
    assert len(rows) == 3
    assert all(r["exit_code"] == 3 and "бюджет" in r["error"] for r in rows)


def test_turn_stats_are_read_from_db(workdir: Path) -> None:
    con = sqlite3.connect(workdir / "state.db")
    pid = con.execute("SELECT row_id FROM project").fetchone()[0]
    sid = _insert(
        con, "assist_session", project_id=pid, session_id="AS-1", target_kind="question",
        target_ref="Q-000", lens="question", status="open",
    )  # fmt: skip
    _insert(
        con, "assist_turn", session_id=sid, turn_no=1, mode="discuss", status="done",
        protocol="json", llm_calls=4, steps=2, invalid_actions=1, repairs=1,
        started_at="2026-01-01 10:00:00.000000", finished_at="2026-01-01 10:00:12.500000",
    )  # fmt: skip
    _insert(
        con, "activity_event", project_id=pid, kind="assist.turn",
        payload=json.dumps({"session_id": "AS-1", "turn_no": 1, "masked": 3, "masked_guard": 1}),
    )  # fmt: skip
    con.commit()
    con.close()
    got = bench._turn_stats(workdir, "AS-1", 1)
    assert (got["protocol"], got["llm_calls"], got["invalid_actions"], got["duration_ms"]) == (
        "json", 4, 1, 12500,
    )  # fmt: skip
    assert (got["masked"], got["masked_guard"]) == (3, 1)


def test_masking_threshold_counts_gateway_guard_only() -> None:
    # первый рубеж (пакет, чтение, замечания) — обычная работа, порог его не считает
    m = bench.compute([{"masked": 4, "masked_guard": 0}, {"masked": 2, "masked_guard": 1}])
    assert (m["masking"], m["masking_first"]) == (1, 5)
    old = bench.compute([{"masked": 4}])  # payload до masked_guard: не подменяется суммой
    assert (old["masking"], old["masking_first"]) == (None, None)
    assert bench.verdict("masking", old["masking"]) == "нет данных"


def test_report_matches_fixture(workdir: Path) -> None:
    (workdir / "runs-tools-a.jsonl").write_text(FIXTURE.read_text())
    md = bench.report(workdir, ["tools-a"], today="2026-12-01")
    # доли: 6/8, 8/9, 7/10, 13/15, 4/5; p50 = 50 с, p95 = 80 + 0,6 * 20 = 92 с; медиана 12000
    for expected in (
        "75.0 %", "88.9 %", "70.0 %", "50.0 / 92.0 с", "| 12000 |", "86.7 %", "80.0 %",
        "| 0 | выполнен |", "tools-a: 3 из 8 порогов выполнены; транспорт по умолчанию — json",
        "≥ 80 %", "≤ 30 000", "type: audit",
    ):  # fmt: skip
        assert expected in md, expected
    assert md.count("не выполнен") == 5
    assert "| tools-a | task:T-1:generate | timeout | timeout |" in md
    assert "- маскировка первого рубежа (информационно), tools-a: 3" in md


def test_report_marks_missing_data(workdir: Path) -> None:
    (workdir / "runs-e.jsonl").write_text("")
    md = bench.report(workdir, ["e"])
    assert "нет данных" in md
    assert "e: 0 из 8" in md


def test_help_without_package() -> None:
    p = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--help"], capture_output=True, text=True, check=False
    )
    assert p.returncode == 0
    assert "prepare" in p.stdout


def test_prepare_copies_db_and_rewrites_registry(workdir: Path, tmp_path: Path) -> None:
    home = tmp_path / "src-home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "model: m\nlite_model: l\nprojects:\n- name: p\n  path: /real\n  db_url: null\n"
        "- name: other\n  path: /other\nzzz: 1\n"
    )
    wd = tmp_path / "new"
    rec = Recorder()
    code = bench.prepare(
        source_db=workdir / "state.db", source_home=home, workdir=wd, project="p",
        cod_doc=["docker", "exec", "cod-doc"], tokens_per_day=7, tokens_per_member_day=8,
        runner=rec,
    )  # fmt: skip
    assert code == 0
    cfg = (wd / "home" / "config.yaml").read_text()
    assert "/real" not in cfg
    assert "other" not in cfg
    assert f"db_url: sqlite:///{wd / 'state.db'}" in cfg
    assert "zzz: 1" in cfg
    assert json.loads((wd / "bench.json").read_text())["project"] == "p"
    policy = rec.of("policy", "set")[0]
    assert policy[:3] == ["docker", "exec", "cod-doc"]
    assert policy[policy.index("--tokens-per-day") + 1] == "7"
    assert sqlite3.connect(wd / "state.db").execute("SELECT COUNT(*) FROM project").fetchone() == (
        1,
    )
    assert bench.prepare(
        source_db=workdir / "state.db", source_home=home, workdir=wd, project="p",
        cod_doc=["x"], tokens_per_day=1, tokens_per_member_day=1, runner=rec,
    ) == 2  # fmt: skip
