---
type: capability
scope: audit-and-ci
status: draft
source_of_truth: true
owner: cod-doc core
created: 2026-04-19
last_updated: 2026-09-26
related_docs:
  - ../audit/2026-04-19-initial-audit.md
  - ../audit/2026-04-28-section-c-capabilities.md
---

# Capability — Audit & CI

> Сводный каталог проверок `cod-doc audit` и схема интеграции с git/CI.

## 0. As implemented (2026-09-15)

`validate_*` бросает; `audit_*` собирает issues. `doc_service.create`
эскалирует FM-002/FM-003 в `ValidationError`. Drift-гейт: MCP
`ctx_drift_gate` / CLI `cod-doc ctx drift --comment|--pr`. FM-006 reserved,
не код. CLI `cod-doc audit`.

## 1. Уровни запуска

| Уровень | Команда | Использование |
|---------|---------|---------------|
| **soft** | `cod-doc audit` | Возвращает warning + error, exit 0 |
| **strict** | `cod-doc audit --strict` | Любая ошибка → exit 1 (CI) |
| **staged** | `cod-doc audit --strict --staged` | Только изменённые в git stage файлы (pre-commit) |
| **deep** *(planned, флага нет)* | `cod-doc audit --deep` | + verify external URLs, code-drift, embeddings freshness |

Живые флаги `cod-doc audit` (`cod_doc/cli/cmd_audit.py`): `--strict`, `--staged`,
`--drift` (DR-003), `--web-routes` (WR-*), `--json`.

## 2. Каталог проверок

### 2.1 Frontmatter (см. [standards/frontmatter.md](../standards/frontmatter.md))

Коды и severity синхронизированы с [`cod_doc/services/validation/`](../../../cod_doc/services/validation/) (COD-020 + последующие).

| ID | Severity | Описание | Где реализовано |
|----|----------|----------|------------------|
| FM-001 | error | Неизвестное значение `type` (вне enum) | domain enum upstream |
| FM-002 | error | `status=active` при пустом `owner` | `audit_frontmatter` |
| FM-003 | error | `source_of_truth=false` без `canonical_source` | `audit_frontmatter` |
| FM-004 | warning | `last_updated` в будущем | `audit_frontmatter` |
| FM-005 | warning | `last_updated` старше 180 дней при `status=active` | `audit_frontmatter` |
| FM-006 | error | Несовместимая пара `type`/`status` (см. [frontmatter.md §2a](../standards/frontmatter.md)) | reserved (COD-031) |
| FM-007 | warning | Отсутствует `sensitivity` для `module-spec`/`architecture`/`standard` | `audit_frontmatter` (COD-025) |
| TY-001 | error | Документы всё ещё на дефолте импорта (`module-spec`+`draft` без авторского `type:`) | `audit_import_fallback` |

### 2.2 Task plan (см. [standards/task-plan.md](../standards/task-plan.md))

| ID | Severity | Описание |
|----|----------|----------|
| TP-001 | error | task ID не уникален |
| TP-002 | error | title не соответствует verb-pattern |
| TP-003 | error | type / priority / status вне enum |
| TP-004 | error | Цикл в зависимостях |
| TP-005 | error | `done` task имеет `pending` депенденс |
| TP-006 | error | section letter не соответствует frontmatter |
| TP-007 | warning | feature/bug/refactor без `affected_files` |
| TP-008 | warning | secion-файл > 400 строк |
| TP-009 | warning | inline-plan > 600 строк |
| TP-010 | warning | план ≥ 20 задач без `completed_log` |
| TP-011 | warning | Progress Overview расходится с БД |

### 2.3 Links (см. [standards/document-link.md](../standards/document-link.md))

| ID | Severity | Описание |
|----|----------|----------|
| LK-001 | error | Новая ссылка не резолвится (write-path) |
| LK-002 | warning | Существующая ссылка стала битой |
| LK-003 | warning | Fuzzy-matched ссылка (Lev ≤ 2) |
| LK-004 | warning | Plaintext-упоминание ID без ссылки |
| LK-005 | info  | Внешний URL не отвечает 200 (только `--deep`) |

> **Целевой каталог (ADO-221).** Коды `LK-*` сегодня не эмитятся: резолвер пишет
> в `link.broken_reason` свободный текст (`link_service/resolver.py`), битые
> ссылки видны в `cod-doc link list` (поле `broken_reason`), через MCP `link_verify` и в очереди
> `curator_next`. `LK-005` зависит от несуществующего `--deep`.

### 2.4 Sensitivity (см. [standards/sensitive-data.md](../standards/sensitive-data.md))

| ID | Severity | Описание |
|----|----------|----------|
| SD-001 | error | Найден секрет-паттерн (regex + entropy) |
| SD-002 | error | `public` doc ссылается на `confidential` |
| SD-003 | warning | Документ без `sensitivity` |

### 2.5 Drift / freshness

| ID | Severity | Описание |
|----|----------|----------|
| DR-001 | warning | `implemented_in` указывает на несуществующий путь |
| DR-002 | warning | `last_updated` плана < `max(task.last_updated)` |
| DR-003 | warning | `projection_hash` не совпадает с диском |
| DR-004 | warning | `revision` для документа отсутствует > 180 дней при `status=active` |

> Из таблиц §2.4–§2.5 в коде есть `SD-001` (`audit_sensitivity`) и `DR-003`
> (`cod-doc audit --drift`); остальные коды — целевые (ADO-221).

## 3. Интеграция с git

Фактические хуки ставит `bash hooks/install.sh` (снять — `bash hooks/install.sh
--remove`); CLI-группы `cod-doc hooks` нет:

- `pre-commit` — формат гибридных ссылок `📁 … | 🗃️ … | 🔑 sha:…` в staged
  `.md` и строки 🔴 STALE/BROKEN в `MASTER.md`;
- `pre-push` — ветка: `scripts/gate.sh --affected` (ruff, format, mypy и тесты,
  до которых правка достаёт по импортам); `main`, `develop` и теги — полный
  `scripts/gate.sh`. Полный для ветки — `GATE_FULL=1 git push`, обойти —
  `SKIP_GATE=1`. Гейт идёт минуты: пушить в фоне или с таймаутом от 10 минут.
  Полный набор тестов на каждом PR гоняет CI.
  Шаг pytest идёт на arch через `test-remote`, если тот есть в PATH; на CI,
  при `GATE_LOCAL=1`/`TEST_LOCAL=1` и при недоступном arch — локально.

Снятый ранее `post-merge` (`cod-doc hash update MASTER.md` + авто-коммит)
удалён по DEBT-001 — хэши в ссылках `MASTER.md` больше не хранятся;
`hooks/install.sh` убирает его старую копию из `.git/hooks`.

*(planned, не реализовано)* `cod-doc hooks install` с `pre-commit: cod-doc audit
--strict --staged`, `post-commit: task sync_from_diff` и `prepare-commit-msg` —
команд `hooks`, `task sync_from_diff` и `projection freeze` в CLI нет
(ближайшие живые: `cod-doc plan freeze`, `cod-doc doc accept`).

## 4. Интеграция с CI

### 4.1 Текущий workflow (внутренний — для самого репо)

Активный workflow: [`.github/workflows/ci.yml`](../../../.github/workflows/ci.yml) (COD-024).

Джобы (на 2026-09-26):

| Job | Status |
|-----|--------|
| **Lint (ruff)** — `ruff check` + `ruff format --check` | ✅ blocking |
| **Typecheck (mypy)** — `mypy cod_doc/ tests/`, `cod_doc` strict | ✅ blocking |
| **Test py3.14** — агрегат трёх долей `Test py3.14 (i/3)`: `pytest -n auto --dist loadfile` с `COD_DOC_TEST_SHARD=i/3` (раскладка по файлам, хук в `tests/conftest.py`); матрица только 3.14 (ADO-097, переезд с 3.13 — 2026-10-05) | ✅ blocking |
| **Zsh completion** — дрейф артефакта + синтаксис | ✅ blocking |
| **Docker build** — сборка образа + smoke test | ✅ blocking |
| **Web routes drift** — `cod-doc audit --web-routes` | ⚠️ advisory (`continue-on-error`, ADO-011/012) |
| **AI code review** (`pr-review.yml`) — движок ai-reviewer по пину `ops/ai-reviewer-ref`, профиль `.ai-reviewer.json`; артефакт `pr-review-export-<PR>` для `cod-doc ingest ai_review --from-pr` | ⚠️ advisory (не в защите `main`; без секретов `OPENROUTER_API_KEY`/`AI_REVIEWER_SSH_KEY` пропускается; LLM — OpenRouter) |

Окружение во всех джобах — `uv sync --frozen` из закоммиченного `uv.lock` (кэш `astral-sh/setup-uv`); из того же лока собираются Docker-образ и рантайм `cod-doc update`. Concurrency-group отменяет суперседнутые прогоны PR; прогон `main` доводится до конца. Обязательные проверки закреплены защитой ветки `main`.

### 4.2 Внешний workflow для пользовательских проектов (целевой пример)

Для проектов, использующих `cod-doc` как утилиту (после COD-031):

```yaml
name: COD-DOC audit
on: [push, pull_request]
jobs:
  audit:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: '3.14' }  # requires-python >=3.14
      - run: pip install cod-doc
      - run: cod-doc audit --strict --json > audit.json
      - if: failure()
        run: cat audit.json
```

### 4.3 GitLab CI (пример)

```yaml
audit:
  image: python:3.14
  script:
    - pip install cod-doc
    - cod-doc audit --strict --json | tee audit.json
  artifacts:
    when: always
    paths: [audit.json]
```

### 4.4 Расширенные паттерны (DOC-ME-3)

- **Shared-token / pinned version.** Закрепляй версию: `pip install cod-doc==X.Y.Z`
  (или git-pin), чтобы CI не «поплыл» на минорном релизе. Токены/секреты для
  приватных индексов — через CI-secrets, не в YAML.
- **Кэш `state.db` между job-ами.** БД-проекция дорого пересобирается; кэшируй
  `.cod-doc/state.db` по ключу от хеша `docs/**`, чтобы audit/drift-jobs
  переиспользовали индекс:

  ```yaml
  - uses: actions/cache@v4
    with:
      path: .cod-doc/state.db
      key: coddoc-db-${{ hashFiles('docs/**', 'cod_doc/infra/migrations/**') }}
  ```

  Промах кэша → один `cod-doc doc import` пересобирает БД; попадание → job
  стартует с готовым индексом.
- **Fail-on-warning toggle.** По умолчанию warning'и не валят сборку
  (exit 0). Для строгих веток: `cod-doc audit --strict` (error → exit 1).
  Route-drift и подобные advisory-проверки (`--web-routes`) остаются
  non-blocking даже под `--strict` — они сигналят, но не блокируют merge.

## 5. JSON-формат отчёта

```json
{
  "project": "restate",
  "started_at": "2026-04-19T12:00:00Z",
  "checks_run": 28,
  "errors": [
    {"check":"TP-004","severity":"error","entity":"AUTH-025",
     "message":"Cycle: AUTH-025 → AUTH-020 → AUTH-025"}
  ],
  "warnings": [...],
  "info": [...],
  "exit_code": 1
}
```

Стабильный для машинной обработки (CI badges, Slack-уведомления).

## 6. Подавление false-positive

Локальное подавление — через frontmatter:

```yaml
audit_suppress:
  - check: FM-004
    reason: "Spec frozen pending compliance review; do not auto-stale"
    until: 2026-06-01
```

Подавление с истекшим `until` снова поднимает warning.
