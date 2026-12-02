#!/usr/bin/env python3
"""ASI-042 / RFC 37 §19.3 — замер ассистента страницы: набор ходов, прогон, отчёт.

Четыре команды (``--help`` у каждой):

* ``prepare`` — копия БД источника (``sqlite3.backup`` из ``mode=ro``), свой
  ``COD_DOC_HOME``, поднятые лимиты токенов, маркер ``bench.json``;
* ``select`` — воспроизводимый набор предметов (20 вопросов, 10 документов;
  задачи — ``--tasks N``, по умолчанию 0, пока нет линзы задачи) без случайности:
  отсортировать и взять равноотстоящие;
* ``run`` — предмет × режим через ``cod-doc ask turn --json``, ``generate``
  одобряется (``approval approve``), строки в ``runs-<метка>.jsonl`` по мере
  выполнения; повторный запуск пропускает записанные ячейки;
* ``report`` — Markdown с восемью метриками §19.3, порогами и вердиктом.

``--stream-probe`` (ASI-081) — время до первого чанка и число чанков потока
основной и lite-модели узла; ему, в отличие от команд, нужен пакет ``cod_doc``.

Ходы ``generate`` создают approval, а одобрение пишет правки в корпус, поэтому
``run`` работает только на копии из ``prepare`` (маркер ``bench.json``). Каждый
подпроцесс идёт с ``cwd=<workdir>`` (вне репозитория: иначе workspace discovery
найдёт настоящий проект) и ``COD_DOC_HOME``/``COD_DOC_DB_URL`` копии.

Только стандартная библиотека: скрипт работает без пакета ``cod_doc`` (на узле
он запускается рядом с контейнером). Команда ``cod-doc`` настраивается
``--cod-doc``: путь или многословная команда, например
``"docker compose exec -T -e COD_DOC_HOME -e COD_DOC_DB_URL cod-doc cod-doc"``
(``-e VAR`` без значения пробрасывает переменную из окружения подпроцесса;
``--workdir`` должен быть виден в контейнере по тому же пути).
"""

# ruff: noqa: ANN401, PERF401
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shlex
import sqlite3
import statistics
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MARKER = "bench.json"
BENCH_AUTHOR = "human:bench"
DEFAULT_TIMEOUT = 360.0  # дедлайн хода 5 мин (§18) плюс запас
MIN_PER_STRATUM = 5
EXCLUDED_DOC_STATUS = ("draft", "deprecated", "archived")
OPEN_TASK_STATUS = ("todo", "pending", "in_progress", "in-progress", "backlog")
TURNS_PER_DAY_ASSUMED = 20  # допущение калибровки: ходов участника в сутки
EXIT_USAGE = 2

#: Реплика хода фиксирована по (вид, режим).
PROMPTS: dict[tuple[str, str], str] = {
    ("question", "discuss"): "Чего не хватает, чтобы ответить на этот вопрос?",
    ("question", "generate"): "Предложи ответ на вопрос",
    ("document", "discuss"): "Какие разделы документа устарели или неполны?",
    ("document", "generate"): "Предложи правку самой слабой секции",
    ("document", "check"): "Проверь готовность документа к принятию",
    ("task", "discuss"): "Что неясно в постановке задачи?",
    ("task", "generate"): "Предложи критерии приёмки",
}

#: Пороги §19.3: ключ -> (название, порог текстом).
THRESHOLDS: dict[str, tuple[str, str]] = {
    "first_try": ("валидное действие с первой попытки", "≥ 80 %"),
    "after_repair": ("валидное действие после починки", "≥ 95 %"),
    "answered": ("ходы `answered`/`clarify`", "≥ 90 %"),
    "duration": ("длительность p50 / p95", "≤ 30 с / ≤ 90 с"),
    "tokens": ("медиана токенов на ход", "≤ 30 000"),
    "citations": ("блоки ответа с валидной цитатой", "≥ 70 %"),
    "applicable": ("предложения применяются без `stale_base` и ошибки", "≥ 90 %"),
    "masking": ("срабатывания второго рубежа маскировки", "0"),
}
_PCT_MIN = {"first_try": 0.80, "after_repair": 0.95, "answered": 0.90, "citations": 0.70}
_P50_MAX_S, _P95_MAX_S, _TOKENS_MAX = 30.0, 90.0, 30_000
_APPLICABLE_MIN = 0.90

Runner = Callable[[list[str], dict[str, str], Path, float], tuple[int, str]]


# ── подпроцессы ──────────────────────────────────────────────────────────────


def subprocess_runner(
    argv: list[str], env: dict[str, str], cwd: Path, timeout: float
) -> tuple[int, str]:
    """(код возврата, stdout; при пустом stdout — stderr). Таймаут бросает TimeoutExpired."""
    p = subprocess.run(
        argv, env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
    )
    return p.returncode, p.stdout if p.stdout.strip() else p.stderr


def bench_env(workdir: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "FORCE_COLOR"}
    env["COD_DOC_HOME"] = str(workdir / "home")
    env["COD_DOC_DB_URL"] = f"sqlite:///{workdir / 'state.db'}"
    return env


def _call(runner: Runner, argv: list[str], workdir: Path, timeout: float) -> tuple[int | None, str]:
    """Один вызов; таймаут -> ``(None, "timeout")``."""
    try:
        return runner(argv, bench_env(workdir), workdir, timeout)
    except subprocess.TimeoutExpired:
        return None, "timeout"


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        start = text.find("{")
        if start < 0:
            return None
        try:
            return json.JSONDecoder().raw_decode(text[start:])[0]
        except ValueError:
            return None


def _ro(db: Path) -> sqlite3.Connection:
    """Только чтение; не ``immutable=1``: он скрывает WAL и отдаёт устаревшую картину."""
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


# ── prepare ──────────────────────────────────────────────────────────────────


def _rewrite_config(text: str, name: str, path: Path, db_url: str) -> str:
    """Убрать блок ``projects:`` (верхний ключ yaml.dump) и дописать запись копии."""
    out: list[str] = []
    skipping = False
    for line in text.splitlines():
        if line.startswith("projects:"):
            skipping = True
            continue
        if skipping and (line.startswith((" ", "-")) or not line.strip()):
            continue
        skipping = False
        out.append(line)
    out += ["projects:", f"- name: {name}", f"  path: {path}", f"  db_url: {db_url}"]
    return "\n".join(out) + "\n"


def prepare(
    *,
    source_db: Path,
    source_home: Path,
    workdir: Path,
    project: str,
    cod_doc: Sequence[str],
    tokens_per_day: int,
    tokens_per_member_day: int,
    runner: Runner = subprocess_runner,
) -> int:
    if (workdir / MARKER).exists():
        print(f"{workdir}: уже подготовлен (есть {MARKER})", file=sys.stderr)
        return EXIT_USAGE
    config_src = source_home / "config.yaml"
    if not config_src.is_file():
        print(f"нет {config_src}", file=sys.stderr)
        return EXIT_USAGE
    (workdir / "home").mkdir(parents=True, exist_ok=True)
    state = workdir / "state.db"
    src = _ro(source_db)
    dst = sqlite3.connect(state)
    try:
        src.backup(dst)
        row = src.execute("SELECT root_path FROM project WHERE slug = ?", (project,)).fetchone()
        if row is None:
            print(f"в БД нет проекта {project}", file=sys.stderr)
            return EXIT_USAGE
        version = src.execute("SELECT version_num FROM alembic_version").fetchone()
    finally:
        src.close()
        dst.close()
    root = workdir / "project"
    ignore = Path(row["root_path"]) / ".cod-doc" / "llm-ignore"
    (root / ".cod-doc").mkdir(parents=True, exist_ok=True)
    if ignore.is_file():
        (root / ".cod-doc" / "llm-ignore").write_text(ignore.read_text("utf-8"), "utf-8")
    (workdir / "home" / "config.yaml").write_text(
        _rewrite_config(config_src.read_text("utf-8"), project, root, f"sqlite:///{state}"), "utf-8"
    )
    base = list(cod_doc)
    rc, out = _call(
        runner,
        [
            *base, "ask", "policy", "set", "-p", project, "--level", "draft",
            "--tokens-per-day", str(tokens_per_day),
            "--tokens-per-member-day", str(tokens_per_member_day),
            "--by", BENCH_AUTHOR,
        ],
        workdir,
        DEFAULT_TIMEOUT,
    )  # fmt: skip
    if rc != 0:
        print(f"ask policy set: код {rc}: {out.strip()[:300]}", file=sys.stderr)
        return 1
    _, limits = _call(
        runner, [*base, "ask", "policy", "show", "-p", project, "--json"], workdir, 60
    )
    _, ver = _call(runner, [*base, "--version"], workdir, 60)
    marker = {
        "source_db": str(source_db), "created_at": datetime.now(UTC).isoformat(),
        "project": project, "alembic_version": version[0] if version else None,
        "cod_doc_version": ver.strip()[:200], "limits": _json(limits),
    }  # fmt: skip
    (workdir / MARKER).write_text(json.dumps(marker, ensure_ascii=False, indent=2), "utf-8")
    return 0


# ── select ───────────────────────────────────────────────────────────────────


def evenly[T](items: list[T], n: int) -> list[T]:
    """Равноотстоящие элементы; ``len(items) <= n`` — все."""
    if len(items) <= n:
        return list(items)
    if n <= 1:
        return items[:n]
    return [items[round(i * (len(items) - 1) / (n - 1))] for i in range(n)]


def _doc_ignored(rules: list[str], key: str) -> bool:
    """Правила ``doc:<ключ>`` из llm-ignore; последнее совпавшее побеждает.

    Расхождение с ``services/llm_privacy.py``: там glob с ``**``/``*`` без ``/``; здесь
    ``fnmatch`` (``*`` захватывает и ``/``) — на ключах документов это строже, не мягче.
    """
    verdict = False
    for line in rules:
        neg = line.startswith("!")
        pat = line[1:] if neg else line
        if not pat.startswith("doc:"):
            continue
        pat = pat[4:].strip("/")
        if fnmatch.fnmatch(key, pat) or fnmatch.fnmatch(key, pat + "/*"):
            verdict = not neg
    return verdict


def select(workdir: Path, *, questions: int = 20, documents: int = 10, tasks: int = 0) -> dict:
    marker = json.loads((workdir / MARKER).read_text("utf-8"))
    project = marker["project"]
    con = _ro(workdir / "state.db")
    try:
        pid = con.execute("SELECT row_id FROM project WHERE slug = ?", (project,)).fetchone()[0]
        items: list[dict[str, str]] = []
        # вопросы: два слоя (с вариантами / без), доли пропорциональны, минимум 5 из слоя
        qrows = con.execute(
            "SELECT question_id, EXISTS(SELECT 1 FROM open_question_option o "
            "WHERE o.question_row_id = q.row_id) AS has FROM open_question q "
            "WHERE project_id = ? AND status = 'open' ORDER BY question_id",
            (pid,),
        ).fetchall()
        with_o = [r["question_id"] for r in qrows if r["has"]]
        without = [r["question_id"] for r in qrows if not r["has"]]
        total = len(qrows)
        qa = len(with_o)
        if total > questions:
            qa = max(
                min(MIN_PER_STRATUM, len(with_o)),
                min(len(with_o), round(questions * len(with_o) / total)),
            )
            qb = max(min(MIN_PER_STRATUM, len(without)), min(len(without), questions - qa))
            qa = min(len(with_o), questions - qb)
        else:
            qb = len(without)
        for ref in evenly(with_o, qa):
            items.append({"kind": "question", "ref": ref, "stratum": "with_options"})
        for ref in evenly(without, qb):
            items.append({"kind": "question", "ref": ref, "stratum": "without_options"})
        # документы: три терциля размера
        ignore = workdir / "project" / ".cod-doc" / "llm-ignore"
        rules = (
            [x.strip() for x in ignore.read_text("utf-8").splitlines()] if ignore.is_file() else []
        )
        marks = ",".join("?" * len(EXCLUDED_DOC_STATUS))
        docs = [
            (r["doc_key"], r["size"])
            for r in con.execute(
                "SELECT d.doc_key, SUM(LENGTH(s.body)) AS size FROM document d "
                "JOIN section s ON s.document_id = d.row_id "
                f"WHERE d.project_id = ? AND d.status NOT IN ({marks}) "
                "GROUP BY d.row_id ORDER BY size, d.doc_key",
                (pid, *EXCLUDED_DOC_STATUS),
            )
            if not _doc_ignored(rules, r["doc_key"])
        ]
        base = documents // 3
        quotas = [base, documents - 2 * base, base]
        third = len(docs) / 3
        for i, quota in enumerate(quotas):
            part = docs[round(i * third) : round((i + 1) * third)]
            for key, _ in evenly(part, quota):
                items.append({"kind": "document", "ref": key, "stratum": f"size_t{i + 1}"})
        # задачи
        marks = ",".join("?" * len(OPEN_TASK_STATUS))
        trows = [
            r[0]
            for r in con.execute(
                "SELECT task_id FROM task WHERE project_id = ? "
                f"AND status IN ({marks}) AND TRIM(COALESCE(description, '')) <> '' "
                "ORDER BY task_id",
                (pid, *OPEN_TASK_STATUS),
            )
        ]
        for ref in evenly(trows, tasks):
            items.append({"kind": "task", "ref": ref, "stratum": "all"})
    finally:
        con.close()
    want = {"question": questions, "document": documents, "task": tasks}
    counts = Counter(i["kind"] for i in items)
    manifest = {
        "project": project,
        "created_at": datetime.now(UTC).isoformat(),
        "items": items,
        "counts": {k: counts.get(k, 0) for k in want},
        "shortfall": {k: want[k] - counts.get(k, 0) for k in want if counts.get(k, 0) < want[k]},
    }
    (workdir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), "utf-8"
    )
    return manifest


# ── run ──────────────────────────────────────────────────────────────────────


def cells(manifest: dict) -> list[tuple[str, str, str]]:
    """(вид, ref, режим): каждый предмет × discuss/generate, документы ещё × check."""
    out = []
    for it in manifest["items"]:
        modes = (
            ("discuss", "generate", "check")
            if it["kind"] == "document"
            else ("discuss", "generate")
        )
        out += [(it["kind"], it["ref"], m) for m in modes]
    return out


def _turn_stats(workdir: Path, session_id: str, turn_no: int) -> dict[str, Any]:
    """Поля, которых нет в ``--json`` хода: из ``assist_turn`` и события ``assist.turn``."""
    empty: dict[str, Any] = dict.fromkeys(
        ("protocol", "model", "lite_model", "llm_calls", "steps", "invalid_actions", "repairs",
         "error_code", "duration_ms", "masked", "masked_guard", "refused"),
        None,
    )  # fmt: skip
    try:
        con = _ro(workdir / "state.db")
        try:
            t = con.execute(
                "SELECT t.* FROM assist_turn t JOIN assist_session s ON s.row_id = t.session_id "
                "WHERE s.session_id = ? AND t.turn_no = ?",
                (session_id, turn_no),
            ).fetchone()
            ev = con.execute(
                "SELECT payload FROM activity_event WHERE kind = 'assist.turn' "
                "AND json_extract(payload, '$.session_id') = ? "
                "AND json_extract(payload, '$.turn_no') = ? ORDER BY row_id DESC",
                (session_id, turn_no),
            ).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return empty
    if t is not None:
        out = {k: t[k] for k in empty if k in t.keys()}  # noqa: SIM118 — sqlite3.Row
        if t["started_at"] and t["finished_at"]:
            delta = datetime.fromisoformat(t["finished_at"]) - datetime.fromisoformat(
                t["started_at"]
            )
            out["duration_ms"] = round(delta.total_seconds() * 1000)
        empty.update(out)
    if ev is not None:
        payload = json.loads(ev["payload"])
        for key in ("masked", "masked_guard", "refused"):
            empty[key] = payload.get(key)
    return empty


def _blocks(result: dict) -> tuple[int, int]:
    total = confirmed = 0
    for m in result.get("messages", []):
        if m.get("kind") == "text" and m.get("role") == "agent":
            for b in (m.get("payload") or {}).get("blocks", []):
                total += 1
                confirmed += bool(b.get("confirmed"))
    return total, confirmed


def _approve(
    runner: Runner, base: list[str], workdir: Path, project: str, approval_id: str, timeout: float
) -> dict[str, Any]:
    op = None
    try:
        con = _ro(workdir / "state.db")
        try:
            r = con.execute(
                "SELECT json_extract(payload_json, '$.op') FROM approval WHERE approval_id = ?",
                (approval_id,),
            ).fetchone()
        finally:
            con.close()
        op = r[0] if r else None
    except sqlite3.Error:
        pass
    rc, out = _call(
        runner,
        [*base, "approval", "approve", approval_id, "-p", project, "--by", BENCH_AUTHOR, "--json"],
        workdir, timeout,
    )  # fmt: skip
    data = _json(out) if rc == 0 else None
    if isinstance(data, dict) and "approval" in data:
        status = data["approval"].get("status")
        comment = data["approval"].get("decision_comment")
        return {"approval_id": approval_id, "op": op, "apply": status,
                "error": comment if status == "expired" else None}  # fmt: skip
    return {"approval_id": approval_id, "op": op, "apply": "error", "error": out.strip()[:300]}


def run_cell(
    kind: str, ref: str, mode: str, *, workdir: Path, label: str, project: str,
    base: list[str], runner: Runner, timeout: float, apply: bool,
) -> dict[str, Any]:  # fmt: skip
    row: dict[str, Any] = {
        "cell": f"{kind}:{ref}:{mode}", "kind": kind, "ref": ref, "mode": mode, "label": label,
        "session_id": None, "turn_no": None, "exit_code": None, "wall_ms": None, "stopped": None,
        "protocol": None, "model": None, "lite_model": None, "llm_calls": None, "steps": None,
        "invalid_actions": None, "repairs": None, "tokens_in": None, "tokens_out": None,
        "masked": None, "masked_guard": None, "refused": None, "blocks": None, "blocks_confirmed": None,
        "error_code": None, "duration_ms": None, "proposals": [], "error": None,
    }  # fmt: skip
    t0 = time.monotonic()
    rc, out = _call(
        runner,
        [*base, "ask", "turn", f"{kind}:{ref}", PROMPTS[(kind, mode)], "--mode", mode,
         "-p", project, "--by", BENCH_AUTHOR, "--json"],
        workdir, timeout,
    )  # fmt: skip
    row["wall_ms"] = round((time.monotonic() - t0) * 1000)
    row["exit_code"] = rc
    data = _json(out)
    if rc is None:
        row["error"] = "timeout"
    elif rc != 0:
        msg = (data or {}).get("error", {}).get("message") if isinstance(data, dict) else None
        row["error"] = f"exit {rc}: {msg or out.strip()[:300]}"
    elif not isinstance(data, dict):
        row["error"] = f"exit 0: ответ не JSON: {out.strip()[:200]}"
    if isinstance(data, dict) and "session_id" in data:
        row.update(
            session_id=data["session_id"], turn_no=data.get("turn_no"), stopped=data.get("stopped"),
            tokens_in=data.get("tokens_in"), tokens_out=data.get("tokens_out"),
        )  # fmt: skip
        row["blocks"], row["blocks_confirmed"] = _blocks(data)
        row.update(_turn_stats(workdir, data["session_id"], data.get("turn_no") or 0))
        if rc == 6:  # noqa: PLR2004 — ход завершился stopped=error
            row["error"] = f"exit 6: {row['error_code'] or 'error'}"
        if apply and mode == "generate":
            row["proposals"] = [
                _approve(runner, base, workdir, project, a, timeout)
                for a in data.get("proposals", [])
            ]
        # новая сессия на каждую ячейку: иначе следующий режим унаследует историю
        crc, cout = _call(
            runner,
            [*base, "ask", "close", data["session_id"], "-p", project, "--no-summarize",
             "--by", BENCH_AUTHOR],
            workdir, timeout,
        )  # fmt: skip
        if crc != 0:
            row["close_error"] = cout.strip()[:200]
    return row


def _set_top_key(text: str, key: str, value: str) -> str:
    new, n = re.subn(rf"^{re.escape(key)}:.*$", f"{key}: {value}", text, flags=re.M)
    if not n:
        raise SystemExit(f"в {MARKER}-копии config.yaml нет ключа верхнего уровня {key}")
    return new


def run(
    *, workdir: Path, label: str, cod_doc: Sequence[str], model: str | None = None,
    lite_model: str | None = None, limit: int | None = None, apply: bool = True,
    timeout: float = DEFAULT_TIMEOUT, runner: Runner = subprocess_runner,
) -> int:  # fmt: skip
    if not (workdir / MARKER).is_file():
        print(f"{workdir}: нет {MARKER} — рабочий каталог не из `prepare`, отказ", file=sys.stderr)
        return EXIT_USAGE
    if not (workdir / "manifest.json").is_file():
        print("нет manifest.json — сначала `select`", file=sys.stderr)
        return EXIT_USAGE
    marker = json.loads((workdir / MARKER).read_text("utf-8"))
    manifest = json.loads((workdir / "manifest.json").read_text("utf-8"))
    cfg = workdir / "home" / "config.yaml"
    for key, value in (("model", model), ("lite_model", lite_model)):
        if value:
            cfg.write_text(_set_top_key(cfg.read_text("utf-8"), key, value), "utf-8")
    out_path = workdir / f"runs-{label}.jsonl"
    done: set[str] = set()
    if out_path.is_file():
        for line in out_path.read_text("utf-8").splitlines():
            parsed = _json(line)
            if isinstance(parsed, dict) and "cell" in parsed:
                done.add(parsed["cell"])
    todo = [c for c in cells(manifest) if f"{c[0]}:{c[1]}:{c[2]}" not in done]
    if limit is not None:
        todo = todo[:limit]
    base = list(cod_doc)
    for i, (kind, ref, mode) in enumerate(todo, 1):
        row = run_cell(
            kind, ref, mode, workdir=workdir, label=label, project=marker["project"], base=base,
            runner=runner, timeout=timeout, apply=apply,
        )  # fmt: skip
        with out_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        print(f"[{i}/{len(todo)}] {row['cell']} {row['stopped'] or row['error']}", file=sys.stderr)
    return 0


# ── report ───────────────────────────────────────────────────────────────────


def _quantile(values: list[float], pct: int) -> float:
    if len(values) < 2:  # noqa: PLR2004
        return values[0]
    return statistics.quantiles(values, n=100, method="inclusive")[pct - 1]


def _ratio(num: int, den: int) -> float | None:
    return num / den if den else None


def compute(rows: list[dict]) -> dict[str, Any]:
    """Восемь метрик §19.3; ``None`` — нет данных."""
    ok = [r for r in rows if r.get("error") is None and r.get("invalid_actions") is not None]
    repairable = [
        r for r in rows
        if (r.get("error") is None or r.get("error_code") == "protocol")
        and (r.get("invalid_actions") is not None or r.get("error_code") is not None)
    ]  # fmt: skip
    durations = [r["duration_ms"] / 1000 for r in rows if r.get("duration_ms") is not None]
    tokens = [
        r["tokens_in"] + r["tokens_out"]
        for r in rows
        if r.get("tokens_in") is not None and r.get("tokens_out") is not None
    ]
    answered = [r for r in rows if r.get("stopped") == "answered"]
    blocks = sum(r.get("blocks") or 0 for r in answered)
    props = [p for r in rows if r.get("mode") == "generate" for p in r.get("proposals") or []]
    # второй рубеж — шлюз; payload до masked_guard — «нет данных», а не сумма обоих рубежей
    guard = [r["masked_guard"] for r in rows if r.get("masked_guard") is not None]
    first = [
        r["masked"] - r["masked_guard"]
        for r in rows
        if r.get("masked") is not None and r.get("masked_guard") is not None
    ]
    return {
        "first_try": _ratio(sum(r["invalid_actions"] == 0 for r in ok), len(ok)),
        "after_repair": _ratio(
            sum(r.get("error_code") != "protocol" for r in repairable), len(repairable)
        ),
        "answered": _ratio(
            sum(r.get("stopped") in ("answered", "clarify") for r in rows), len(rows)
        ),
        "duration": (_quantile(durations, 50), _quantile(durations, 95)) if durations else None,
        "tokens": statistics.median(tokens) if tokens else None,
        "citations": _ratio(sum(r.get("blocks_confirmed") or 0 for r in answered), blocks),
        "applicable": _ratio(sum(p.get("apply") == "approved" for p in props), len(props)),
        "masking": sum(guard) if guard else None,
        "masking_first": sum(first) if first else None,
        "cells": len(rows),
    }


def verdict(key: str, value: Any) -> str:
    if value is None:
        return "нет данных"
    if key in _PCT_MIN:
        good = value >= _PCT_MIN[key]
    elif key == "duration":
        good = value[0] <= _P50_MAX_S and value[1] <= _P95_MAX_S
    elif key == "tokens":
        good = value <= _TOKENS_MAX
    elif key == "applicable":
        good = value >= _APPLICABLE_MIN
    else:
        good = value == 0
    return "выполнен" if good else "не выполнен"


def fmt(key: str, value: Any) -> str:
    if value is None:
        return "нет данных"
    if key == "duration":
        return f"{value[0]:.1f} / {value[1]:.1f} с"
    if key == "tokens":
        return f"{value:.0f}"
    if key == "masking":
        return str(value)
    return f"{100 * value:.1f} %"


def _load(workdir: Path, label: str) -> list[dict]:
    path = workdir / f"runs-{label}.jsonl"
    rows = [_json(line) for line in path.read_text("utf-8").splitlines() if line.strip()]
    return [r for r in rows if isinstance(r, dict)]


def _most(rows: list[dict], key: str) -> str:
    seen = Counter(r[key] for r in rows if r.get(key))
    return ", ".join(sorted(seen)) or "нет данных"


def report(workdir: Path, labels: list[str], *, today: str | None = None) -> str:
    today = today or datetime.now(UTC).date().isoformat()
    marker = (
        json.loads((workdir / MARKER).read_text("utf-8")) if (workdir / MARKER).is_file() else {}
    )
    manifest_path = workdir / "manifest.json"
    manifest = json.loads(manifest_path.read_text("utf-8")) if manifest_path.is_file() else {}
    data = {lb: _load(workdir, lb) for lb in labels}
    metrics = {lb: compute(rows) for lb, rows in data.items()}
    verdicts = {lb: {k: verdict(k, m[k]) for k in THRESHOLDS} for lb, m in metrics.items()}
    out = ["---", "type: audit", f"title: Замер ассистента на корпусе cod-doc — {today}", "---",
           f"# Замер ассистента на корпусе cod-doc — {today}", "", "## TL;DR"]  # fmt: skip
    for lb in labels:
        met = sum(v == "выполнен" for v in verdicts[lb].values())
        tools = met == len(THRESHOLDS) and "tools" in _most(data[lb], "protocol")
        out.append(
            f"{lb}: {met} из {len(THRESHOLDS)} порогов выполнены; "
            f"транспорт по умолчанию — {'tools' if tools else 'json'}."
        )
    out += ["", "## Условия", "",
            f"- источник БД: {marker.get('source_db')}; ревизия alembic: {marker.get('alembic_version')}",
            f"- cod-doc: {marker.get('cod_doc_version') or 'нет данных'}",
            f"- набор: {manifest.get('counts')}; недостача: {manifest.get('shortfall') or 'нет'}"]  # fmt: skip
    if not manifest.get("counts", {}).get("task"):
        out.append("- задачи не замерялись: линзы задачи ещё нет (секция F плана assist-2026-11)")
    for lb in labels:
        rows = data[lb]
        out.append(
            f"- {lb}: ячеек {len(rows)}; транспорт {_most(rows, 'protocol')}; "
            f"модель {_most(rows, 'model')}; lite {_most(rows, 'lite_model')}"
        )
    head = "| Метрика | Порог | " + " | ".join(f"{lb} | {lb}: вердикт" for lb in labels) + " |"
    out += ["", "## Метрики", "", head, "|---|---|" + "---|---|" * len(labels)]
    for key, (name, thr) in THRESHOLDS.items():
        cols = " | ".join(f"{fmt(key, metrics[lb][key])} | {verdicts[lb][key]}" for lb in labels)
        out.append(f"| {name} | {thr} | {cols} |")
    out.append("")  # первый рубеж (пакет, чтение, замечания) — обычная работа, не порог
    out += [
        f"- маскировка первого рубежа (информационно), {lb}: "
        f"{fmt('masking', metrics[lb]['masking_first'])}"
        for lb in labels
    ]
    out += ["", "## Разрез по режимам и видам"]
    for lb in labels:
        out += ["", f"### {lb}", "",
                "| вид / режим | ячеек | " + " | ".join(n for n, _ in THRESHOLDS.values()) + " |",
                "|---|---|" + "---|" * len(THRESHOLDS)]  # fmt: skip
        for kind, mode in sorted({(r["kind"], r["mode"]) for r in data[lb]}):
            part = [r for r in data[lb] if (r["kind"], r["mode"]) == (kind, mode)]
            m = compute(part)
            out.append(
                f"| {kind} / {mode} | {len(part)} | "
                + " | ".join(fmt(k, m[k]) for k in THRESHOLDS)
                + " |"
            )
    out += ["", "## Распределение `stopped`"]
    for lb in labels:
        dist = Counter(r.get("stopped") or "нет (ошибка вызова)" for r in data[lb])
        out += ["", f"### {lb}", "", "| stopped | ходов |", "|---|---|"]
        out += [f"| {k} | {v} |" for k, v in sorted(dist.items())]
    out += [
        "",
        "## Ошибки и отказы операций",
        "",
        "| метка | ячейка | stopped / error | текст |",
        "|---|---|---|---|",
    ]
    for lb in labels:
        for r in data[lb]:
            if r.get("error") or r.get("stopped") == "error":
                out.append(
                    f"| {lb} | {r['cell']} | {r.get('stopped') or r['error']} | {r.get('error') or ''} |"
                )
            out += [
                f"| {lb} | {r['cell']} | {p['apply']} ({p.get('op')}) | {p.get('error') or ''} |"
                for p in r.get("proposals") or []
                if p.get("apply") != "approved"
            ]
    out += ["", "## Калибровка", ""]
    limits = marker.get("limits") or {}
    per_turn = (limits.get("limits") or {}).get("tokens_per_turn")
    member_day = (limits.get("limits") or {}).get("tokens_per_member_day")
    for lb in labels:
        tokens = sorted(
            r["tokens_in"] + r["tokens_out"] for r in data[lb]
            if r.get("tokens_in") is not None and r.get("tokens_out") is not None
        )  # fmt: skip
        if not tokens:
            out.append(f"- {lb}: нет данных по токенам")
            continue
        p50, p90 = _quantile(tokens, 50), _quantile(tokens, 90)
        out.append(
            f"- {lb}: токенов на ход p50 {p50:.0f} / p90 {p90:.0f} / max {tokens[-1]} "
            f"против tokens_per_turn {per_turn if per_turn is not None else 'нет данных'}; "
            f"при {TURNS_PER_DAY_ASSUMED} ходах в сутки (допущение) участнику ~{p50 * TURNS_PER_DAY_ASSUMED:.0f} "
            f"токенов против tokens_per_member_day {member_day if member_day is not None else 'нет данных'}"
        )
    out.append("- срабатывания правил пробелов по предметам набора: замером не охвачено")
    return "\n".join(out) + "\n"


# ── зонд потока (ASI-081) ────────────────────────────────────────────────────

PROBE_PROMPT = "Перечисли пять причин документировать решения, по абзацу на каждую."
PROBE_MAX_TOKENS = 1_024


def stream_probe() -> int:
    """Время до первого чанка и число чанков ``stream_chat`` основной и lite-модели узла.

    Единственная команда, которой нужен пакет ``cod_doc``: адаптер и модели — из конфигурации.
    """
    import asyncio

    from cod_doc.config import Config
    from cod_doc.services import llm_gateway

    cfg = Config()
    adapter: Any = llm_gateway.adapter_from_config(cfg)

    async def probe(model: str) -> dict[str, Any]:
        started = time.monotonic()
        first: float | None = None
        chunks, usage, estimated = 0, None, False
        messages = [{"role": "user", "content": PROBE_PROMPT}]
        async for c in adapter.stream_chat(
            messages, [], model=model, max_tokens=PROBE_MAX_TOKENS, reasoning="off"
        ):
            first = first if first is not None else time.monotonic() - started
            chunks += 1
            usage, estimated = c.usage or usage, c.usage_estimated or estimated
        return {
            "model": model,
            "first_chunk_s": round(first or 0.0, 2),
            "total_s": round(time.monotonic() - started, 2),
            "chunks": chunks,
            "tokens_out": usage.completion_tokens if usage else None,
            "usage_estimated": estimated,
        }

    async def both() -> None:
        for model in dict.fromkeys((cfg.model, llm_gateway.lite_model(cfg))):
            print(json.dumps(await probe(model), ensure_ascii=False))

    asyncio.run(both())
    return 0


# ── CLI ──────────────────────────────────────────────────────────────────────


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument(
        "--stream-probe", action="store_true", help="время до первого чанка потока (ASI-081)"
    )
    sub = p.add_subparsers(dest="cmd")

    def add(name: str, text: str) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=text)
        sp.add_argument("--workdir", type=Path, required=True)
        return sp

    def cli(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--cod-doc", default="cod-doc", help="команда cod-doc (путь или несколько слов)"
        )

    sp = add("prepare", "копия БД, home, лимиты, маркер")
    sp.add_argument("--source-db", type=Path, required=True)
    sp.add_argument("--source-home", type=Path, required=True)
    sp.add_argument("--project", required=True)
    sp.add_argument("--tokens-per-day", type=int, default=6_000_000)
    sp.add_argument("--tokens-per-member-day", type=int, default=6_000_000)
    cli(sp)
    sp = add("select", "манифест предметов")
    sp.add_argument("--questions", type=int, default=20)
    sp.add_argument("--documents", type=int, default=10)
    # shortfall: линзы задачи нет (секция F плана assist-2026-11), ячейки задач падают exit 1;
    # вернуть 5, когда она появится.
    sp.add_argument("--tasks", type=int, default=0)
    sp = add("run", "прогон матрицы")
    sp.add_argument("--label", required=True)
    sp.add_argument("--model")
    sp.add_argument("--lite-model")
    sp.add_argument("--limit", type=int)
    sp.add_argument("--apply", action=argparse.BooleanOptionalAction, default=True)
    sp.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    cli(sp)
    sp = add("report", "Markdown-отчёт")
    sp.add_argument("--label", action="append", required=True)
    sp.add_argument("--out", type=Path, required=True)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    a = parser.parse_args(argv)
    if a.stream_probe:
        return stream_probe()
    if a.cmd is None:
        parser.error("нужна команда или --stream-probe")
    if a.cmd == "prepare":
        return prepare(
            source_db=a.source_db, source_home=a.source_home, workdir=a.workdir,
            project=a.project, cod_doc=shlex.split(a.cod_doc),
            tokens_per_day=a.tokens_per_day, tokens_per_member_day=a.tokens_per_member_day,
        )  # fmt: skip
    if a.cmd == "select":
        if not (a.workdir / MARKER).is_file():
            print(f"нет {MARKER}: сначала `prepare`", file=sys.stderr)
            return EXIT_USAGE
        m = select(a.workdir, questions=a.questions, documents=a.documents, tasks=a.tasks)
        print(json.dumps({"counts": m["counts"], "shortfall": m["shortfall"]}, ensure_ascii=False))
        return 0
    if a.cmd == "run":
        return run(
            workdir=a.workdir, label=a.label, cod_doc=shlex.split(a.cod_doc), model=a.model,
            lite_model=a.lite_model, limit=a.limit, apply=a.apply, timeout=a.timeout,
        )  # fmt: skip
    a.out.write_text(report(a.workdir, a.label), "utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
