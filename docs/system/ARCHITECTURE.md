---
type: architecture
scope: cod-doc-system
status: draft
source_of_truth: true
owner: cod-doc core
created: 2026-04-19
last_updated: 2026-10-20
related_code:
  - cod_doc/core/
  - cod_doc/agent/
  - cod_doc/api/
  - cod_doc/mcp/
  - cod_doc/cli/
---

# COD-DOC — Architecture

Многослойная модульная архитектура. Ни один слой не ссылается на слой выше себя.

```text
┌─────────────────────────────────────────────────────────────┐
│  Presentation                                               │
│   CLI (click)   TUI (textual)   REST API (FastAPI)   MCP    │
└──────────────┬──────────────┬────────────┬────────────┬─────┘
               │              │            │            │
               ▼              ▼            ▼            ▼
┌─────────────────────────────────────────────────────────────┐
│  Application / Services                                     │
│   DocService    TaskService   PlanService   GraphService    │
│   ContextService  RevisionService  LinkService  StoryService│
└──────────────┬──────────────────────────────────────────────┘
               │
               ▼
┌─────────────────────────────────────────────────────────────┐
│  Domain                                                     │
│   Document  Task  Link  Revision  UserStory  Dependency     │
│   Plan  Section  Tag  Project  Module                       │
└──────────────┬──────────────────────────────────────────────┘
               │
               ▼
┌─────────────────────────────────────────────────────────────┐
│  Infrastructure                                             │
│   SQLite/Postgres  FS (markdown projections)   Git hooks    │
│   Embeddings store (sqlite-vss / pgvector)  LLM provider    │
└─────────────────────────────────────────────────────────────┘
```

## 1. Presentation layer

| Поверхность | Назначение | Ограничения |
|-------------|-----------|-------------|
| CLI `cod-doc` | Человек-оператор, скрипты, CI | Нет прямых SQL-запросов; только через сервисы |
| TUI `cod-doc wizard`/`dashboard` | Интерактивная работа, онбординг | Использует тот же CLI-слой через in-process вызовы |
| REST API (`cod_doc/api`) | Веб-клиенты, внешние интеграции | Стейтлесс, аутентификация через токен проекта |
| MCP (`cod_doc/mcp`) | LLM-агенты | Пара tools на каждое сервисное действие; без intermediate shell |

Все четыре поверхности — **равные**: если функциональность добавлена в сервис, она обязана появиться в CLI и MCP минимум через пол-часа, чтобы агент и человек имели тождественный интерфейс (правило, взятое из Restate: `task-plan-ecosystem.md §6.4` — «CLI остаётся канонической альтернативой MCP»).

## 2. Application layer (сервисы)

Основные сервисы; полный список — [`cod_doc/services/`](../../cod_doc/services/)
(на 2026-09-26 — больше полусотни модулей и пакетов).

| Сервис | Ответственность |
|--------|----------------|
| `DocService` | CRUD документов, генерация skeleton, импорт/экспорт markdown |
| `TaskService` | CRUD задач, валидация формата (ID, type, title-verb-pattern) |
| `PlanService` | Пересчёт `tasks_done`/`tasks_total`, Progress Overview, Next Batch |
| `GraphService` | Зависимости, критический путь, циклы, reverse chain |
| `ContextService` | Сборка «концентрированного контекста» по запросу (L0/L1/L2) |
| `RevisionService` | Запись ревизий, diff-генерация, rollback |
| `LinkService` | Резолвинг внутренних ссылок, обнаружение битых, обновление при переименовании |
| `StoryService` | User stories, связывание историй с tasks и модулями |

Сервисы транзакционны: любая операция либо целиком коммитится, либо откатывается. Каждое write-действие сопровождается записью в `Revision`.

## 3. Domain layer

Чистые сущности — см. [DATA_MODEL.md](DATA_MODEL.md). Не имеют внешних зависимостей (никаких SQLAlchemy-моделей в домене; репозитории живут на уровне инфраструктуры и возвращают dataclass-сущности).

## 4. Infrastructure layer

### 4.1 Хранилище

Два профиля:

| Профиль | СУБД | Назначение |
|---------|------|-----------|
| `embedded` | SQLite в `.cod-doc/state.db` | Один локальный проект, без сервера |
| `server` | PostgreSQL | Командная работа, CI, несколько клиентов на один проект |

Схема БД — общая; различаются диалекты (`JSON` vs `JSONB`, `TEXT` vs `VARCHAR`, `INTEGER` vs `BIGINT`). Миграции — Alembic.

### 4.2 Markdown projection

Проекция пишется прямо в рабочее дерево проекта (`<root_path>/<doc path>.md`),
отдельного каталога `.cod-doc/mirror/` нет. Markdown — не исходники, а **артефакт**. Правила:

- `export` регенерирует все файлы детерминированно.
- `import` парсит файлы и пытается применить изменения через сервисы (не через прямую запись в БД).
- Hash каждого файла хранится в `Document.projection_hash`. Если на диске hash не совпадает с последним exported-hash — файл считается edited-in-place, запускается reconciliation.

### 4.3 Embeddings

Для concentrated-context retrieval (`ContextService`, уровень L3) хранится векторный индекс документов. Реализация — ChromaDB (`PersistentClient` в `chroma_path`, коллекция `cod_doc`, косинусная метрика); ранее заявленные `sqlite-vss`/`pgvector` не реализованы.

**Провайдер эмбеддингов — выбор конфига и отдельная ось от LLM (ADO-071).** `cod_doc/core/embeddings/` — реестр адаптеров (`EmbeddingAdapter` + `registry.py`, внешние плагины из `~/.cod-doc/embeddings.json`), устроенный так же, как реестр LLM-адаптеров. Встроенные: `openai` (любой OpenAI-совместимый endpoint), `openrouter` (свой ключ, `dimensions`, `usage.cost`), `local` (sentence-transformers), `mock`. Ядро (`core/reindex.py`) принимает `EmbeddingSettings` и не знает ни одного провайдера по имени.

Идентичность коллекции фиксируется подписью `<backend>:<model>@<dimensions>` в её metadata: векторы разных моделей несравнимы, поэтому расхождение конфига с непустым индексом — явная ошибка с требованием пересобрать индекс, а не тихая деградация.

Индексация — по явному вызову (`reindex_project`), поиск fail-open: любая ошибка бэкенда даёт пустой список, а громкий сигнал даёт `cod-doc embed status/probe`.

### 4.4 LLM provider

Выбор провайдера — конфиг (OpenRouter, Anthropic API, local Ollama). Домен и сервисы не знают о конкретном провайдере; агент/оркестратор — знает. Это наследуется из текущего cod-doc (см. `cod_doc/agent/orchestrator.py`, `cod_doc/config.py`). Провайдер эмбеддингов выбирается **независимо** (§4.3): у чат-провайдера может не быть `/embeddings` вовсе.

## 5. Потоки данных

### 5.1 Создание задачи

```text
human|agent
   │  task create ...
   ▼
CLI/MCP ──► TaskService.create()
               │
               ├─► валидирует формат (task-plan.md §5)
               ├─► вычисляет ID в пределах section range
               ├─► пишет Task в БД
               ├─► пишет Revision
               ├─► триггерит PlanService.recalc(plan_id)
               └─► триггерит LinkService.reindex(doc=section_file)
```

### 5.2 Изменение документа

```text
DocService.apply_patch(doc_id, patch)
   │
   ├─► применяет diff к canonical body (в БД)
   ├─► перерезолвит outgoing links (LinkService)
   ├─► пишет Revision(diff, author, reason)
   ├─► ставит задачу в очередь на re-embedding
   └─► при export — обновляет markdown projection
```

### 5.3 Запрос контекста агентом

```text
MCP: context.get(module="M1-auth", depth="L1")
   │
   ▼
ContextService.build(target, depth)
   │
   ├─► L0: только MASTER + explicit target
   ├─► L1: + прямые связи (module-spec, открытый task-plan, последние 3 открытых stories)
   ├─► L2: + depends_on-цепочки, ближайшие open questions, cross-module dependencies
   │
   └─► возвращает JSON + markdown-excerpts под token budget
```

## 6. Контракты между слоями

- Presentation → Application: typed DTO (pydantic).
- Application → Domain: dataclass-сущности.
- Domain → Infrastructure: абстрактные репозитории (`Protocol`), реализации в инфре.

Нельзя:

- В MCP-сервере писать SQL напрямую.
- В домене зависеть от `sqlite3`/`psycopg`.
- В CLI дублировать бизнес-логику, которой нет в сервисе (если понадобилось — сначала сервис).

## 7. Inversion of dependencies

> **Миграция выполнена (ADO-217, 2026-09-26):** шаги 1–5 сделаны — `cod_doc/domain/`,
> `cod_doc/services/`, `cod_doc/infra/repositories/` на месте, presentation ходит
> через сервисы (гейт `tests/services/test_services_layering.py`). Шаг 6 не
> буквален: `cod_doc/core/` жив как набор утилит (`hash_calc`, `embeddings`,
> `reindex`, `project`). Список ниже — исходный план.

`cod_doc/core/project.py` уже реализует часть домена (Task, TaskStatus). Миграция к целевой архитектуре:

1. Выделить `cod_doc/domain/` с чистыми сущностями.
2. Оставить `cod_doc/core/` как backward-compat shim, пока не переехали все потребители.
3. Ввести `cod_doc/services/` (Doc, Task, Plan, …).
4. Ввести `cod_doc/infra/repositories/` с адаптерами под SQLite/Postgres.
5. Переписать `cod_doc/cli/`, `cod_doc/mcp/`, `cod_doc/api/` на сервисы.
6. Удалить shim.

Порядок — итеративный, см. [roadmap/cod-doc-task-plan.md](roadmap/cod-doc-task-plan.md).

## 8. Деплой и среды

| Профиль | Когда | БД | MCP | Auth | Projection |
|---------|-------|-----|-----|------|------------|
| **embedded** | один разработчик | SQLite `.cod-doc/state.db` | stdio или localhost HTTP | implicit OS user | проекция в рабочем дереве |
| **реплика + remote** | несколько машин или людей (RFC 29) | SQLite на каждой реплике; обмен changeset'ами | localhost HTTP | `file://` — ФС, `s3://` — ключи бакета, `https://` — Bearer + роль (§12.2) | проекция у каждой реплики |
| **узел команды** | общий сервер, к нему ходят клиенты | SQLite проектов на узле + хранилище доступа | streamable-http за reverse proxy (TLS у Caddy) | Bearer + роль в проекте (§12.2) | проекция на узле |
| **server (Postgres)** | опционально: одна БД на всех | Postgres (`COD_DOC_DB_URL`) | stdio и/или localhost HTTP | как у узла команды | FS volume |

> **Postgres опционален** (ADR-016, RFC 29). Командная работа строится на
> репликах SQLite с remote или на узле команды — общая Postgres не нужна; профиль
> `server (Postgres)` остаётся для тех, кому нужна одна БД. Узел команды —
> `deploy/sync-remote/` (compose + Caddy): MCP и `/api/v1`, `/api/sync/v1`
> (умный remote) за Bearer-гейтом, веб-UI и legacy `/api/*` наружу не
> выставляются. Проект, переехавший на узел, на прежней машине помечается
> `moved_to` в реестре — локальные поверхности его БД не открывают.

- **Local embedded**: нет REST, только CLI + MCP.
- **Shared Postgres (server)**: docker-compose стек, REST API активен;
  MCP может жить на машине пользователя и ходить в общий Postgres.
- **Cloud agent plane** (цель): один team-узел в облаке; несколько
  независимых ИИ-клиентов (Cursor Cloud, Claude, orchestrator) —
  децентрализованные воркеры через remote MCP; SoT = БД; markdown —
  опциональная проекция. См.
  [capabilities/cloud-agent-plane.md](capabilities/cloud-agent-plane.md)
  и [roadmap/cloud-agent-plane-task-plan.md](roadmap/cloud-agent-plane-task-plan.md).
- **CI**: headless; CLI (`cod-doc audit`, `cod-doc plan next`,
  `cod-doc link verify`).

Переключение — через `COD_DOC_DB_URL` (Postgres), `remotes:` проекта в
`~/.cod-doc/config.yaml` (реплика + remote) и MCP transport / хранилище
доступа `cod-doc access init` (узел команды).

## 9. Безопасность

- Данные проекта не покидают БД без явного export.
- Встроенный LLM-клиент не видит содержимого документов сверх того, что ContextService положил в сессию.
- Audit-лог всех write-операций через MCP/REST/CLI/TUI — в таблицах `Revision` (что изменилось) и `ActivityEvent` (кто и что сделал), см. [DATA_MODEL.md §3.13](DATA_MODEL.md). Пишутся одним атомарным вызовом `activity_service.write_revision_and_emit_event` внутри транзакции мутации (ADO-040). Отдельной таблицы `AuditLog` больше нет — она была объявлена, но за всю историю проекта не получила ни одного writer'а и удалена по ADR-012.
- **Bearer-гейт** (RFC 29 §3.8, CLO-036; `cod_doc/api/auth.py`) закрывает `/api/v1`, `/api/sync/v1` и streamable-http MCP: токены и роли — из хранилища доступа (§12.2), а не единый `COD_DOC_API_TOKEN` из RFC 22 §3.3; sha256, constant-time compare, 401/403/429 в JSON, отказы — `auth.denied`. Без хранилища гейт выключен (локальная машина); `COD_DOC_REQUIRE_AUTH=1` делает узел fail-closed (503). Остальной `/api/*` закрывает `LegacyApiGate` (DEBT-108; `cod_doc/api/legacy_gate.py`): Bearer или кукисессия веба, права — `web_access.decide`; реестр проектов, конфиг, агент и вебхуки — только оператору узла. Открыты `/api/health` и `/api/webhook/github` (подпись GitHub).
- **SessionGate** (миграция 0056; `cod_doc/api/web_session.py`) — второй гейт, для веба: HTML-страницы, HTMX-фрагменты и websocket требуют кукисессию, выпущенную после входа через внешний OIDC-провайдер (Pocket ID, пасскей; `cod_doc/services/oidc_service.py`). Привязка `actor.oidc_sub` — явно (`cod-doc oidc link`), регистрации нет; ключ подписи сессии — в `oidc_meta` хранилища доступа. Issuer пуст — гейт выключен (локальная машина как раньше); включён без хранилища — fail-closed 503. Авторизация — `cod_doc/api/web_access.py` (F1 аудита 0056): роли владельца сессии читаются на каждый запрос, страница проекта (`/p/<slug>`, `/ws/projects/<slug>`, `/palette?project=`) открыта только участнику, запись — роли `writer`+ (`responder` — только ответ на вопрос), страницы узла (`/`, `/settings`, legacy JSON) — только `admin` всех проектов реестра; остальным `/` показывает только их проекты. Отказ — 403 и `auth.denied` SYNC-202. `request_identity` не биндится: веб-фрагменты пишут от `human:web`, кроме вопросов — те подписаны `human:<handle>` сессии. `/api/*` — не его пути, там `BearerGate` и `LegacyApiGate`.

## 10. Error Model

Единый набор исключений уровня домена/сервисов (`cod_doc.errors`). Все surface'ы (CLI, MCP, REST, TUI) маппят их в свой формат.

### 11.1 Иерархия

```
CodDocError
├── ValidationError       — нарушение формата (frontmatter, task verb-pattern, enum)
├── NotFoundError         — целевая сущность не существует
├── ConflictError         — состояние не позволяет операцию
│   ├── DependencyError   — неудовлетворённые depends_on
│   ├── CycleError        — попытка создать цикл в графе
│   └── OptimisticLockError — parent_revision_id устарел (см. §11)
├── AuthDeniedError       — actor не имеет права на инструмент / sensitivity
├── IntegrityError        — нарушение схемы / FK / уникальности
└── ExternalError         — провал внешнего сервиса (LLM, embeddings, git)
```

Каждое исключение несёт:

```python
class CodDocError(Exception):
    code: str         # 'TP-004', 'FM-001', 'AUTHZ-001' — стабильный для интеграций
    message: str      # человекочитаемое
    details: dict     # структурированные поля (entity_id, suggestion, ...)
```

### 11.2 Маппинг по поверхностям

| Error → | CLI exit | MCP isError + payload | REST status | TUI |
|---------|---------:|------------------------|-------------|-----|
| ValidationError    | 2 | `{"code":"FM-001",...}` | 400 | inline form error |
| NotFoundError      | 3 | ↑ | 404 | toast |
| ConflictError      | 4 | ↑ | 409 | modal |
| AuthDeniedError    | 5 | ↑ | 403 | modal |
| IntegrityError     | 6 | ↑ | 500 | crash screen |
| ExternalError      | 7 | ↑ | 502 | retry-toast |
| Unknown / panic    | 1 | ↑ | 500 | crash screen |

### 11.2a Коды синхронизации и доступа `SYNC-NNN`

Синхронизация с remote и доступ к узлу (RFC 29 §10.10) не входят в иерархию
`CodDocError`: их исключения — потомки stdlib-классов с атрибутом `code`
(`cod_doc/infra/remote/errors.py` — то, что бросает транспорт;
`cod_doc/services/sync_service/errors.py` — реэкспорт и сервисные коды), текст
начинается с кода. При появлении `cod_doc/errors.py` их перевешивают на
`CodDocError` без смены кодов.

| Диапазон | Что | Примеры |
|---|---|---|
| `SYNC-0xx` | гейт полноты журнала | `SYNC-001` — bulk-запись в authored мимо `record`, restricted в changeset'е |
| `SYNC-1xx` | обмен с remote | `101` remote недоступен · `102` объекта нет / sha не совпал · `103` push не прошёл CAS · `104` схема · `105` эпоха remote новее · `106` незапушенное перед эпохой · `108`/`109` замок checkout · `110` remote не настроен |
| `SYNC-2xx` | доступ к узлу | `201` нет или неверный токен (401) · `202` роль не позволяет (403) · `203` `actor`/`author` changeset'а не владельца токена (422) · `204` частота (429) · `205` узел без хранилища доступа (503) |
| `SYNC-3xx` | разрешение конфликтов | `301` `take` не подходит к виду конфликта · `302` конфликт не найден |

Поверхности: CLI — exit 1 с текстом кода (`click.ClickException`), MCP — ошибка
тула (ValueError), REST `/api/sync/v1` — `{"error": {code, message, details}}` со
статусом из таблицы RFC.

### 11.3 Правило write-path

Любая ошибка в транзакции = полный rollback.
Никаких partial updates: либо весь набор изменений (task + dependency + revision + section_totals refresh) применился, либо ни одно.
След мутации (`revision` + `activity_event`) пишется **внутри** той же транзакции, что и сама мутация, — отдельного pre-commit-журнала нет (ADR-012). Ошибка write-path не оставляет записи вообще: транзакция откатывается целиком.

**Шаги оркестратора под это правило не подпадают, и это не исключение из него, а другой класс записи (ADO-115).** `agent.thinking` / `agent.tool_call` / `agent.tool_result` — телеметрия прогона: у шага нет парной ревизии и нет сущности, которую можно откатить. Правило §11.3 про то, что след мутации не должен разъезжаться с самой мутацией; у шага мутации нет вовсе, разъезжаться нечему.

Отсюда и отличия, намеренные: шаг пишется **своей** транзакцией, а не транзакцией чего-то ещё (долгоживущая пишущая транзакция на SQLite блокирует основного писателя — MCP-демон, — а между шагами оркестратор всё равно стоит на round-trip к LLM), и сбой записи шага **не роняет прогон** (`record_step` глотает ошибку в debug-лог). Это тот же degraded-контракт, что у best-effort строки `agent_run` рядом.

### 11.4 Идемпотентность

- *(planned, не реализовано)* `task.create` принимает `idempotency_key` (опционально); повторный вызов с тем же ключом возвращает оригинальный результат. Сегодня `idempotency_key` есть только у `link_sync` (`cod_doc/mcp/tools/link_tools.py`).
- `doc.patch_section` идемпотентен по `parent_revision_id` — повторный apply того же патча с тем же parent даёт тот же revision_id (детерминированный ULID при флаге `--deterministic`).

## 11. Concurrency & Identity

### 12.1 Optimistic locking

Запись revision требует `parent_revision_id` — последнюю известную revision сущности. Если за это время появилась новая — `OptimisticLockError`. Клиент перечитывает state и повторяет.

### 12.2 Identity

Actor — сущность **сервера**, а не проекта (RFC 29 §3.8; CLO-034/036,
2026-10-19): один токен открывает все проекты, где его владелец участник.
Таблицы — миграция `0053_sync_access` (DDL — [DATA_MODEL §3.18.4](DATA_MODEL.md)),
строки живут в хранилище доступа узла (`services/access_service`,
`$COD_DOC_HOME/access.db`), а не в БД проекта:

| Таблица | Что |
|---|---|
| `actor` | человек (`human`) или его агент (`agent`, `handle` `<владелец>/<имя>`, роль не выше владельца) |
| `api_token` | Bearer-токен: хранится только sha256, показывается один раз, отзыв действует на следующем запросе |
| `project_member` | роль actor'а в проекте по `project.uid`: `reader` · `responder` · `writer` · `admin` |

- **Локальная машина** (хранилища нет): гейт выключен, неявный actor — человек
  за терминалом; провенанс несёт строка `author`/`actor_id`, роль выводится
  через `domain.entities.actor_kind_for_author` (ADR-012).
- **Узел команды**: REST, умный remote и MCP требуют `Authorization: Bearer
  <token>`; владелец токена привязан к запросу (`services/request_identity`),
  `author` записи обязан быть его handle или handle его агента с совпадающим
  видом. Администрирование — CLI на узле (`cod-doc access|member|token|actor`)
  или `--remote` через `/api/sync/v1` для admin проекта; в MCP его нет
  намеренно. Токен клиента — Keychain macOS или `~/.cod-doc/credentials`
  (`cod-doc remote login`).
- Исходная спека этого раздела (actor с `project_id`, `token_hash` в той же
  строке) заменена этой моделью; `agent_definition` по-прежнему только спека.

### 12.3 Authz

Перед каждым tool-call:

1. Резолв actor.
2. Проверка allowed_tools/denied_tools (см. [capabilities/agents-and-skills.md §3](capabilities/agents-and-skills.md)).
3. Проверка sensitivity_clearance vs target document (см. [standards/sensitive-data.md §3](standards/sensitive-data.md)).
4. При deny — `AuthDeniedError(code='AUTHZ-001'|'AUTHZ-002')`. Отказы в журнал пока не пишутся: `activity_event` фиксирует только состоявшиеся мутации, а `audit_log` удалён (ADR-012). Гейт неактивен — включается вместе с Bearer-гейтом `/api/v1`.

> **Что действует сейчас (CLO-036).** Пункты 2–3 не реализованы. Вместо них —
> роль проекта: вход в проект только участнику (`request_identity.enter_project`
> из MCP `session_factory` и маршрутов `/api/v1/projects/{slug}`), запись — роль
> не ниже writer и свой `author` (`request_identity.check_write` в
> `activity_service.emit`); отказ — `AccessDeniedError` `SYNC-202`. Отказы
> гейта (401/403/429) пишутся как `auth.denied` в журнал хранилища доступа.

## 12. Ссылки

- [VISION.md](VISION.md)
- [DATA_MODEL.md](DATA_MODEL.md)
- [capabilities/context-retrieval.md](capabilities/context-retrieval.md)
- [roadmap/cod-doc-task-plan.md](roadmap/cod-doc-task-plan.md)
