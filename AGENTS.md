# AGENTS.md — Гид для контрибьюторов (people & AI)

> **Кому это.** Любой автор PR'а в этом репо — человек или AI-агент. Прочесть до
> первого commit'а. Дополняет `MASTER.md` (что есть в проекте) ответом на «как
> с этим работать».

> ⚠️ **RFC 25 (2026-09-15): дефолтный агент — куратор документации, не
> исполнитель задач.** Скилл `orchestrator` запрещает `agent_pick` /
> `task_checkout` по feature/bug/refactor. Поверхность `agent` —
> curator-тулы (`agent_capabilities`, `curator_next`, `ctx_search`,
> `ctx_drift`, `context_get`, `agent_report`); `agent_capabilities()`
> отдаёт `role: "doc-curator"` и `forbidden: ["agent_pick",
> "task_checkout", "task_complete"]`; на `minimal`/`standard`/`full` тот
> же тул отдаёт `role: "coder"` без запретов (RFC 27, AFT-004). Своп сделан планом
> `doc-curator-2026-09` (CUR-007 — `ctx_search` с lazy reindex, CUR-008 —
> перекрой `AGENT_TOOLS`, CUR-016 — `ctx_docs` → `curator_next`: doc card
> вместо голого листинга документов). Старые task-centric тулы (`agent_pick`,
> `agent_get`, `agent_complete`, `agent_release`) остались
> зарегистрированы, но видны только на `--profile standard|full` — их
> зовёт человек или coding-агент.
> Cycle-5 bodies: `cod_doc/services/agent_service.py`, обёртки
> `cod_doc/mcp/tools/agent_tools.py`; doc card — `cod_doc/services/curator_service.py`
> + `cod_doc/mcp/tools/curator_tools.py`. Счётчики профилей — `python -m cod_doc.mcp.profile_counts`.

## 1. Цель проекта

COD-DOC — система управления документацией с MCP-интеграцией: docs, tasks,
plans, stories, links, revisions — все живут в SQLite + Markdown проекций.

Текущий приоритет — adoption через симбиоз с пилотами ZAIrgRush и
Orakul/ai-review (RFC 22, план `adoption-2026-08`) и подготовка M6 «Hub +
кросс-проектность»; M1–M5 и агент-куратор (RFC 25) закрыты. Phase 3
paperclip-adoption (Section C) закрыта 2026-05-08. См. `MASTER.md` →
«Текущий статус» и `docs/system/roadmap/ROADMAP.md`.

## 2. Прочесть в первую очередь

1. [`MASTER.md`](MASTER.md) — карта проекта, Quick Actions, навигация.
2. [`docs/system/MASTER.md`](docs/system/MASTER.md) — index системной документации.
3. [`docs/system/ARCHITECTURE.md`](docs/system/ARCHITECTURE.md) — слои и инварианты.
4. [`docs/system/DATA_MODEL.md`](docs/system/DATA_MODEL.md) — схема БД.
5. [`cod_doc/skills/orchestrator/SKILL.md`](cod_doc/skills/orchestrator/SKILL.md) —
   heartbeat-протокол агента (proposal 01).
6. Если работаешь с RFC — [`proposals/README.md`](proposals/README.md); номер нового RFC — `scripts/next_number.py proposals --new <slug>`.

## 3. Карта репо

```
cod_doc/
├── agent/         # оркестратор + LLM, prompts, skills runtime
├── api/           # FastAPI + web pages + websocket
├── cli/           # click CLI
├── core/          # доменные модели и контракты (TaskStatus, EntityKind, …)
├── domain/        # entities (StrEnum + dataclasses)
├── infra/         # SQLAlchemy: models, migrations, repositories, sql helpers
├── mcp/           # MCP сервер + tools (один файл = одна tool-семья)
├── services/      # бизнес-логика — пишется в Python, тесты в tests/services/
├── skills/        # YAML-frontmatter Markdown инструкции для агента
└── tui/           # textual TUI (legacy)
proposals/         # RFC-проекты (numbered: 01-skills-layer.md, …)
docs/system/       # canonical system docs (audit/, capabilities/, roadmap/)
tests/             # pytest suites: services/ + mcp/ + api/ + agent/ + …
```

## 4. Dev setup

```bash
uv sync --extra dev             # the exact CI environment from uv.lock
alembic upgrade head            # init/upgrade local SQLite schema
pytest tests/ -n auto --dist loadfile -v --tb=short   # run the suite
```

`-n auto --dist loadfile` — так же, как в CI. Один тест/модуль в отладке гоняй
без них: воркеры глотают `-s`, `--pdb` и ломают пошаговую отладку.

При первом старте задайте `COD_DOC_DB_URL` или используйте default
`sqlite:///./cod-doc.db`.

## 5. Core engineering rules

1. **Drift-verified docs.** Любое изменение `doc.body` на диске →
   `cod-doc doc import`; устаревание ловит `cod-doc doc drift`. Гибридные
   ссылки в `MASTER.md` хэшей не хранят (`📁 /path | 🗃️ doc:key`, DEBT-001):
   хранимый `🔑 sha:` дублировал дрейф БД и требовал правки `MASTER.md` при
   каждой правке документа. Формат с хэшем по-прежнему поддерживается.
2. **Snowball Protocol.** Грузить контекст по уровням L0/L1/L2 (см.
   `docs/system/capabilities/context-retrieval.md`).
3. **Атомарный checkout.** `todo → in_progress` только через
   `task_checkout` (proposal 06, PCA-200). **Enforce включён** (ADO-039,
   Phase 2): прямой `update_status(todo→in_progress)` бросает
   `StatusTransitionError` на всех поверхностях; web-форма идёт через
   `checkout_service.checkout`.
4. **`run_id` — телеметрия, не контракт** (ADR-012, ADO-044). Правило
   «run-id на всех мутациях» **снято**: `run_scope(...)` открывает только
   встроенный раннер (`agent/orchestrator.py`), а работа идёт через MCP,
   где скоуп не открывается. Замер 2026-09-06: `revision` 2166/2166 и
   `activity_event` 1114/1114 с `run_id IS NULL`. Колонка оставлена
   nullable — не пиши код, который рассчитывает на её непустоту.
   Кто сделал мутацию, несёт `author` / `actor_id`, а не `run_id`.
5. **Validate transitions.** `task_status_machine.validate_transition`
   вызывается в `task_service.update_status` — добавляешь новый статус →
   обнови `ALLOWED_TRANSITIONS`.
6. **Activity events на каждой мутации.** Любой новый MCP-write-tool
   эмитит `activity_service.emit(...)` в той же транзакции (proposal 09).
   Не покрытые сейчас тулы — Section F backlog (PCA-912).
   `actor_kind` **всегда** выводится через
   `domain.entities.actor_kind_for_author(author)` — единственную точку
   вывода (ADR-012); собственная эвристика на call-site'е
   (`author.startswith("agent")`, `"run" in agent`) запрещена и ловится
   `tests/test_actor_kind_single_source.py`. Канонический формат
   `author` / `actor_id` — `<kind>:<id>` (`human:dakh`,
   `agent:claude-opus-5`, `routine:doc_drift_daily`); словарь ролей —
   `domain.entities.ActorKind`.
7. **MCP-tool контракты.** Регистрация в `cod_doc/mcp/server.py`
   синхронно с реализацией; docstring идёт в `tools/list`. Для тестов —
   `tests/test_mcp.py::test_mcp_lists_tools` smoke-проверяет имена.
8. **MCP echo-without-persist gap.** При добавлении новых полей в
   `task_create` / `doc_create` — проверь, что они **персистятся** в
   связанных таблицах (dependency / story_link / affected_file), а не
   только эхо-возвращаются. См. `tests/services/test_task_create.py`
   (полное покрытие после PCA-936).
9. **MCP server profiles** (PCA-951, cycle-4 default-switch). Запуск:
   ```
   cod-doc-mcp                                # agent (default)
   cod-doc-mcp --profile minimal              # cold-start, курированный CRUD
   cod-doc-mcp --profile full                 # все тулы, включая legacy
   COD_DOC_PROFILE=full cod-doc-mcp           # через env
   ```
   - ``agent`` — **default**: curator-тулы (RFC 25 §3.2/§3.5,
     CUR-008 + CUR-016): `agent_capabilities`, `curator_next`,
     `ctx_search`, `ctx_drift`, `context_get`, `agent_report`. Роль —
     доступность документации и поиск, не исполнение продуктовых задач.
     Вход в работу — `curator_next(project=...)`: дрейф, битые ссылки,
     протухшие хэши MASTER.md и findings одной очередью с готовой
     командой на каждый пункт. Старые task-centric тулы
     (`agent_pick`…`agent_release`) остались зарегистрированы, но видны
     только на `standard`/`full` — их зовёт человек или coding-агент.
     Актуальный allowlist — `cod_doc/mcp/profiles.py::AGENT_TOOLS`.
   - ``minimal`` — cold-start surface для свежих интеграций.
   - ``standard`` — DB-backed тулы без legacy YAML.
   - ``full`` — все тулы, включая legacy. Только для админ-сценариев
     и обратной совместимости с до-cycle-3 интеграциями.
   Числа тулов — `python -m cod_doc.mcp.profile_counts` (DEBT-001); в прозу их не пишут, кроме
   докстринга `profiles.py` и `docs/mcp-integration.md`, где их пересчитывает
   `scripts/regen.sh` из pre-commit.
   См. `cod_doc/mcp/profiles.py`.
10. **Презентация не пишет ORM** (RFC 26 §5.1, ADO-208). `cod_doc/mcp/`,
    `cod_doc/cli/`, `cod_doc/api/` пишут только через `services/`: ни
    `session.add/delete/merge`, ни `*Repository(...).add/update/delete`,
    в том числе через локальную переменную (`repo = XRepository(s);
    repo.add(...)`). Запись мимо слоя не оставляет ни ревизии, ни activity
    event, и сканер паритета её не видит — для него это не мутация: так
    `plan_create` и `plan_section_create` до RFC 26 писали через
    репозиторий. Правило сформулировано по получателю вызова, а не по имени
    метода: `routine_service.delete(session, …)` — законная запись через
    сервис. Стережёт `tests/services/test_presentation_no_orm_writes.py`;
    allowlist пуст и таким должен остаться — нужна запись, заведи
    сервисную функцию.

## 6. DB schema change workflow

1. Edit модель в `cod_doc/infra/models/<file>.py`.
2. Создать миграцию: `alembic revision -m "<name>"` →
   `cod_doc/infra/migrations/versions/<rev>.py`.
3. Заполнить `upgrade()` + `downgrade()` (обязательно симметрично).
4. `alembic upgrade head` локально + `alembic downgrade -1` smoke-test.
5. Если меняется enum / domain — обнови `cod_doc/domain/entities.py`.
6. Тесты: `tests/services/conftest.py::engine_with_schema` автоматом
   подхватит новую миграцию.

## 7. Verification before hand-off

```bash
ruff check cod_doc/ tests/
ruff format --check cod_doc/ tests/
mypy cod_doc/ tests/
pytest $(scripts/affected_tests.py) -n auto --dist loadfile --tb=short --timeout=120
```

Одной командой — `scripts/gate.sh --affected`; его же зовёт `pre-push`. Полный
набор тестов гоняет CI на каждом PR, до зелёного CI не вливаем.

Всё зелёное → готов PR. Если что-то не запускалось — явно отметь в
PR-описании «not run, because <reason>».

Политика качества (запрет голого `Any`, магических чисел, потолок сложности,
ratchet существующего долга) — в
[`docs/system/standards/code-quality.md`](docs/system/standards/code-quality.md);
конфигурация-истина — `pyproject.toml`.

## 8. Validation pattern

Из memory project (validation_pattern.md):

- **Структурная** — `validate_*()` raise. FM-002, FM-003 escalate
  через `approval_request(approval_type='fm_escalation', ...)` (PCA-121).
- **Advisory** — `audit_*()` collect issues. FM-004, FM-005 пишутся в
  audit-report или activity_log, не блокируют.

## 9. Audit cadence

- **Закрытая секция плана** (например, Section A → Section B → Section C)
  → `docs/system/audit/<date>-section-<X>-<name>.md` с TL;DR / deliverables /
  findings / acceptance / next step.
- **Открытие новой фазы** → kickoff brief в `docs/system/roadmap/`.
- **N циклов аудита подряд** на одном направлении → ровно N audit-отчётов
  с findings F1/F2/...; findings → backlog (Section F) в следующем цикле.

## 10. PR requirements

Шаблон — `.github/PULL_REQUEST_TEMPLATE.md`. Обязательные поля:

- **Что изменено** — bullet list
- **Зачем** — мотивация (ссылка на task / RFC)
- **Как проверить** — шаги
- **Риски** — что может сломаться
- **Model used** — модель / автор (или `human-authored`)
- **Checklist** — все пункты Definition of Done

## 11. Definition of Done

- [ ] Поведение соответствует acceptance criterion'у задачи или RFC.
- [ ] `scripts/gate.sh --affected` зелёный локально, полный набор — в CI.
- [ ] Контракты синхронизированы (модель ↔ migration ↔ MCP ↔ docs).
- [ ] Если изменение видимо в UI — приложен скриншот / описание.
- [ ] Activity events эмитятся при write-операциях (proposal 09 / PCA-912).
- [ ] Закрытие задачи в БД через `task_complete` или `task_update_status`.
- [ ] Если закрыта секция плана — audit-report в `docs/system/audit/`.

## 12. Скиллы для агента

Файлы под `cod_doc/skills/<name>/SKILL.md` — единый источник инструкций для
LLM. Frontmatter `name: …` + `description: …` определяет, когда скилл
активируется matcher'ом (см. `skill_matcher.py`). Пишешь новое поведение
агента → новый скилл (или обнови существующий), не правь системный prompt.
