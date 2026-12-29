# COD-DOC: интеграция с LLM и Copilot

> Как подключить cod-doc к VS Code Copilot, Claude Desktop, Claude Code
> и другим LLM-системам для работы с документацией проектов.

---

## Обзор интерфейсов

cod-doc предоставляет 4 слоя доступа:

| Слой | Для кого | Когда использовать |
|------|----------|-------------------|
| CLI | Разработчик в терминале | Ручная работа, скрипты, CI/CD |
| TUI | Разработчик интерактивно | Первичная настройка, wizard |
| REST API | Внешние системы | Dashboards, CI, веб-интерфейсы |
| **MCP** | **LLM-клиенты** | **Copilot, Claude, агенты** |

MCP (Model Context Protocol) — стандартный протокол для подключения LLM
к внешним инструментам. cod-doc реализует MCP server с **242 инструментами**
(точная цифра валидируется тестом `tests/test_mcp_integration_doc.py`),
сгруппированных в 4 профиля.

---

## Agent profile — 12-tool curator surface (RFC 25 §3.2, по умолчанию)

> **RFC 25 (2026-09-15), своп выполнен планом `doc-curator-2026-09`**
> (CUR-007 — `ctx_search` с lazy reindex, CUR-008 — перекрой allowlist,
> CUR-016 — `ctx_docs` → `curator_next`: doc card вместо голого листинга).
> Дефолтный AI-агент — куратор документации и поиска, не исполнитель
> задач. `agent_capabilities()` на профиле `agent` отдаёт
> `role: "doc-curator"` и `forbidden: ["agent_pick", "task_checkout",
> "task_complete"]`; на `minimal`/`standard`/`full` — `role: "coder"`,
> пустой `forbidden` и подсказку checkout → complete (RFC 27, AFT-004).
> Coding-агент ходит на демон профиля `standard` (`:8801`), а не на
> `:8802` — профиль выбирается портом, не флагом клиента.

| Тул | Что делает |
|-----|------------|
| `agent_capabilities()` | L0 entry-point: server version, `role: "doc-curator"` (на `agent`; на остальных профилях — `coder`), `forbidden`, доступные skills, валидные TaskStatus, default_project, `next_action_hint` → `ctx_drift` → `ctx_search`. <4KB. |
| `curator_next(project, limit?, include_skill_bodies?, skip_links?)` | **Doc card** (CUR-016, AFT-002): `{card{drift{issues, advisory{count, doc_keys}}, links, master, findings, unplaced}, priority[{kind, ref, reason, suggested_action}], navigation{applicable_skills[{name, description}], next_actions, success_criteria}, meta{generated_at, truncated, counts{drift_issues, drift_advisory, pending_proposals, …}, not_collected?}}`. `drift.issues` — только не-`in_sync`; расхождения frontmatter и осиротевшие секции у `in_sync`-документов — в `drift.advisory`. Тела скиллов — только при `include_skill_bodies=true`, описания — строкой меню, как в `agent_capabilities`. Строка `links` — `{doc_key, code, body}`: заголовок уже в `priority[].reason`, якорь — в `body` и `priority[].ref`. `skip_links=true` не собирает `links`, и тогда `meta.not_collected = ["links"]`. Порядок очереди: `missing` → `conflict` → `edited_in_place` → `LINK-BROKEN` → hash `BROKEN` → hash `STALE` → `stale_export` → finding. Read-only, идемпотентен. |
| `ctx_search(project, query, scope?, limit?)` | FTS-поиск по doc/adr/story/task: `{query, total, by_kind: {doc, adr, story, task: [...]}}`. Lazy reindex пустого индекса (CUR-007). |
| `ctx_drift(project, limit?)` | Дрейф markdown ↔ БД по всему проекту: `edited_in_place` / `stale_export` / `missing` / `conflict` (ACU-001: правили и БД, и файл — `doc export` откажет по guard'у) (`= doc_drift_all`). Сканируется весь корпус; `limit` режет только `issues`, `truncated: true` — строк больше, чем показано; `problem_count`/`counts` — по всему корпусу (AFT-003). |
| `context_get(project, target_kind, target_id, depth?)` | Snowball-пакет (L0/L1/L2) под token budget. CLI — `cod-doc ctx get <вид> <id>`. |
| `agent_report(project, task_id, kind, message, agent_id?, payload?)` | Dispatcher. `kind ∈ {progress, blocker, approval_request, needs_context}` — эскалация человеку. |
| `relations(project, ref, direction?, types?, include_derived?)` / `relation_types(project, from_kind?, to_kind?)` | Навигация по графу связей (RFC 39): все связи сущности `kind:key` одной лентой и словарь допустимых отношений. Лента единая: записанные связи, бэкенды (`dependency`, ADR), прежние таблицы связей и (при `include_derived`) ссылки из прозы и коммиты задачи; `source` у каждой записи. Только чтение; запись связей — `relate` на профиле standard/full. |

### Жизненный цикл куратора (canonical)

```text
1. agent_capabilities()                    # роль, forbidden, skills, hint
2. curator_next(project)                   # doc card: очередь «за что браться»
3. ctx_drift(project) | ctx_search(project, query) | context_get(...)
   ↓ (починить документацию: import, hashes, links, body)
4a. self_check, зафиксировать в БД (doc import / hash update)   # готово
4b. agent_report(kind='approval_request', ...)                  # нужна политика человека
```

`agent_pick` / `agent_get` / `agent_complete` / `agent_release` (cycle-5
task-centric surface, таблица ниже) остаются зарегистрированы, но не входят
в allowlist профиля `agent` — видны только на `standard`/`full`, для
coding-агента.

### Task-centric тулы (standard/full — не agent)

| Тул | Что делает |
|-----|------------|
| `agent_pick(project, agent_id, plan_scope?)` | Атомарно: верх очереди работ (порядок `roadmap_get`; `critical` её не обгоняет) → checkout → assemble **task card** = `{task, context{plan, story, related_docs, siblings, affected_files, recent_history}, navigation{applicable_skills (с ТЕЛАМИ), next_actions, success_criteria, legal_status_transitions}}`. Идемпотентен. |
| `agent_get(project, task_id, what, ref?)` | Opt-in deep fetch. `what ∈ {full_doc_body, related_task, story_full, plan_export}`. |
| `agent_complete(project, task_id, agent_id, commit_sha?, summary?)` | Guarded done + release lock в одной транзакции. |
| `agent_release(project, task_id, agent_id, reason?)` | Drop lock без done; status → todo. |

Их жизненный цикл (coding-агент на `standard`/`full`) не изменился:

```text
1. agent_capabilities()              # кто я / какой профиль
2. agent_pick(project, agent_id)     # task + context + navigation card
   ↓ (выполнить работу)
3a. agent_complete(...)              # успех
3b. agent_report(kind='blocker',..)  # застрял
3c. agent_release(reason=...)        # отказ без done
```

### Запуск под agent-профилем

```bash
cod-doc-mcp                              # agent (default) — 12 curator tools
cod-doc-mcp --profile minimal            # 21 cold-start tools
cod-doc-mcp --profile standard           # 238 CRUD tools (без legacy)
cod-doc-mcp --profile full               # все 242 (включая legacy)
COD_DOC_PROFILE=full cod-doc-mcp         # через env
# CLI equivalent (ADO-079): same catalog filter
cod-doc mcp --profile standard
```

Всё перечисленное — запуск stdio. У постоянного демона профиль задаётся не
флагом клиента, а портом: `:8801` отдаёт `standard`, `:8802` — `agent`
(см. «Как cod-doc подаётся клиентам»). `cod-doc mcp` применяет
`--profile` / `COD_DOC_PROFILE` (по умолчанию `agent`) так же, как
`cod-doc-mcp` — это давно не нефильтрованный каталог.

Не подключайте клиентов через `docker exec … cod-doc mcp`: том контейнера —
другая БД, не та, что лежит в чекауте.

Про абсолютный путь к бинарю: это требование stdio-эпохи, когда процесс
резолвил проект от своего cwd. Демон так не делает — проект приходит
аргументом `project`, а его разрешение идёт только через реестр
`~/.cod-doc/config.yaml`. Проект, которого нет в реестре, демону недоступен,
даже если `.cod-doc/state.db` лежит рядом с чекаутом: `cod-doc project add`.

### Migration guide (cycle-3/4 → cycle-5 curator, RFC 25 §3.2)

Если ваша интеграция уже зовёт `task_checkout` / `context_get` /
`task_complete` напрямую — она продолжит работать под `--profile standard`
или `--profile full`. Никаких deprecation на самих CRUD-тулах нет.

Для **curator-интеграций** (документация/поиск, дефолтный профиль `agent`):

| Cycle-3/4 паттерн (6 calls) | Curator-эквивалент |
|---|---|
| `capabilities()` → `skill_list()` → `skill_get('orchestrator')` → `list_projects()` → ... | `agent_capabilities()` |
| `cod-doc ctx drift` / прямой `doc_drift_all` | `ctx_drift(project)` |
| `cod-doc ctx search` / прямой `search_service.search` | `ctx_search(project, query)` |
| `task_set_blocker()` + `task_update_status(blocked)` + `activity_emit()` | `agent_report(kind='blocker', message=...)` |

Для **coding-агента** (исполнение задач; профиль `standard`/`full`, не
`agent`) паттерн не изменился:

| Cycle-3/4 паттерн (6 calls) | Cycle-5 эквивалент (3 calls) |
|---|---|
| `task_next_ready()` → `task_checkout()` → `context_get('task',id)` → `skill_get('task-standard')` | `agent_pick(project, agent_id)` — только `standard`/`full` |
| `task_complete()` → `task_release()` → `activity_emit()` | `agent_complete(project, task_id, agent_id)` — только `standard`/`full` |

---

## Как cod-doc подаётся клиентам

Сервер — **один постоянный HTTP-демон на машину**, а не субпроцесс на сессию
(ADO-171). Раньше каждый клиент порождал свой stdio-процесс: на одной машине
их набиралось восемь, из двух разных сборок, а плагин и проектный `.mcp.json`
подключались одновременно и удваивали каталог.

| Демон | Адрес | Профиль | Тулов |
|---|---|---|---|
| `com.cod-doc.mcp` | `http://127.0.0.1:8801/mcp` | `standard` | 238 |
| `com.cod-doc.mcp-agent` | `http://127.0.0.1:8802/mcp` | `agent` | 12 |

Установка, апгрейд и управление — `deploy/launchd/cod-doc-services.sh`
(`upgrade | install | restart | status | version | rollback | uninstall | render`;
тем же скриптом живёт и веб-сервис `com.cod-doc.web`), подробности —
[`deploy/launchd/README.md`](../deploy/launchd/README.md). Демон работает
поверх пиннованной non-editable сборки в `~/.cod-doc/runtime`: editable-инстал
рабочего дерева означал, что любая правка или незавершённый ребейз мгновенно
уезжают во все харнессы машины сразу.

Два следствия, ломающих привычки stdio-эпохи:

- **Профиль выбирается портом, а не флагом клиента.** `apply_profile`
  удаляет записи из уже зарегистрированного каталога, поэтому один процесс
  отдаёт ровно один профиль. `--profile` в клиентский конфиг больше не пишется.
- **`project` обязателен в каждом DB-туле.** Под stdio процесс был равен
  сессии, и `set_default_project` хранил дефолт в памяти процесса. У общего
  демона этого равенства нет — `stateless_http` создаёт транспорт на запрос,
  но состояние модуля общее. Поэтому дефолта нет вовсе: `set_default_project`
  отказывает, а вызов без `project` возвращает внятную ошибку вместо тихой
  работы не с той БД. `capabilities()` показывает это в
  `session.shared_server`. См. `cod_doc/mcp/tools/_workspace.py`.

---

## Регистрация: одна на харнесс, не на проект

Блок одинаковый везде:

```json
{ "type": "http", "url": "http://127.0.0.1:8801/mcp" }
```

| Харнесс | Область | Как |
|---|---|---|
| Claude Code | user scope | `claude mcp add --transport http cod-doc http://127.0.0.1:8801/mcp -s user` |
| Cursor | глобально | блок выше в `~/.cursor/mcp.json` |
| Claude Desktop | глобально | Settings → Developer → Edit Config |
| VS Code Copilot | по проекту | `.vscode/mcp.json`, корневой ключ `servers`, а не `mcpServers` |

Проектный `.mcp.json` **в дополнение** к глобальному конфигу — это дубль:
клиент подключится дважды и каталог удвоится. Ровно так и возникли 224 тула
вместо 112 до ADO-171. Проверка, что регистрация одна:

```bash
claude mcp list        # ожидается ровно одна строка cod-doc, транспорт HTTP
```

### Что можно спрашивать

После подключения доступна вся MCP-поверхность. Примеры:

- «Покажи статус проекта weather-cli»
- «Какие задачи не закрыты?»
- «Есть ли устаревшие ссылки в MASTER.md?»
- «Добавь задачу: написать документацию для модуля auth»
- «Найди в документации всё про обработку ошибок»

Клиент сам выбирает инструменты и вызывает их — но слаг проекта нужно
называть явно, иначе тул вернёт ошибку о том, что `project` обязателен.

### Дополнение: copilot-instructions.md

Для лучшей работы Copilot создайте `.github/copilot-instructions.md`:

```markdown
## Документация проекта

Этот проект документирован через cod-doc.
- Навигатор документации: MASTER.md (читай его первым)
- Структура: specs/ (требования), arch/ (архитектура), docs/ (прочее)
- Поиск по докам — MCP-тул `ctx_search`; слаг проекта передавай явно
- Перед изменением доков — проверь дрейф через `doc_drift`
```

Это даёт Copilot контекст об организации документации даже без MCP.

---

## Удалённый сервер: доступ по токену

Развёрнутый cod-doc (сервер команды за reverse proxy) пускает в MCP по
Bearer-токену (RFC 29 §3.8, CLO-034/036). Локальные демоны `:8801`/`:8802` это
не трогает: пока на машине нет хранилища доступа (`$COD_DOC_HOME/access.db`),
гейт выключен.

**Участнику** администратор выдаёт токен (`cdt_…`, показывается один раз).
Регистрация — тот же блок, что выше, плюс заголовок:

```bash
claude mcp add --transport http cod-doc https://cod-doc.example.dev/mcp -s user \
  --header "Authorization: Bearer cdt_…"
```

```json
{ "type": "http", "url": "https://cod-doc.example.dev/mcp",
  "headers": { "Authorization": "Bearer cdt_…" } }
```

Что проверяет сервер:

| Что | Без права |
|---|---|
| токен жив, владелец не отключён | 401 `SYNC-201` |
| владелец — участник проекта из `project` | ошибка тула `SYNC-202 … не участник проекта` |
| роль `reader`/`responder`: только тулы чтения (`cod_doc/mcp/access_policy.py`, deny по умолчанию) плюс «ответ на вопрос» (`question_resolve`, `question_option_add`) | ошибка тула `SYNC-202 … не из списка чтения/ответов` |
| ответ на вопрос слабой ролью: `responder` отвечает на любой вопрос проекта, `reader` — только на адресованный ему (вопрос заведён с `owner` = его handle, голым — без префикса вида) | ошибка тула `SYNC-202 … не адресован <handle>` |
| запись: роль `writer`/`admin` | ошибка тула `SYNC-202 … роль 'reader' не позволяет запись` |
| `author` — свой handle или handle своего агента, вид в префиксе совпадает (`human:alice`, `agent:alice/claude-code`) | ошибка тула `SYNC-202 author … не принадлежит токену`; запись откатывается целиком |
| частота: 10 неудачных попыток с адреса, 600 запросов на токен в минуту | 429 `SYNC-204` + `Retry-After` |

Дефолтный `author="mcp"` у write-тулов под токеном не проходит — агенту нужно
передавать свой handle явно. Legacy YAML-тулы (профиль `full`) удалённому
вызывающему закрыты.

Роль `responder` (0057) — между `reader` и `writer`: читает всё, пишет только
ответы на вопросы. Для PO/бизнес-аналитика, который закрывает вопросы, но не
трогает документы и задачи; либо адресуйте вопросы reader'у через
`question_update(owner=...)` — отвечать сможет только он.

**Администратору** — команды на сервере (в контейнере — через `docker compose
exec`), в MCP их нет намеренно:

```bash
cod-doc access init                                   # включить гейт
cod-doc member add alice -p cod-doc --role writer     # роль: reader | responder | writer | admin
cod-doc actor agent alice claude-code                 # агент alice/claude-code, не выше владельца
cod-doc token create alice --label macbook            # печатает токен один раз
cod-doc token list | cod-doc token revoke <uid>       # отзыв действует на следующем запросе
cod-doc actor disable alice                           # гасит и токены её агентов
```

Развёртывание за Caddy — [`deploy/sync-remote/README.md`](../deploy/sync-remote/README.md).

---

## stdio — когда он всё-таки нужен

Демон покрывает обычную работу, но stdio остался и не изменился: процесс на
сессию, дефолтный проект через `set_default_project` работает как раньше.
Он нужен, когда демона нет — в контейнере, на чужой машине, в одноразовом
окружении CI:

```json
{
  "mcpServers": {
    "cod-doc": {
      "type": "stdio",
      "command": "cod-doc-mcp",
      "args": ["--profile", "standard"]
    }
  }
}
```

Через контейнер:

```json
{ "type": "stdio", "command": "docker", "args": ["exec", "-i", "cod-doc", "cod-doc", "mcp"] }
```

Профиль сервера по умолчанию — `agent` (12 curator-тулов: `agent_capabilities`,
`curator_next`, `ctx_search`, `ctx_drift`, `context_get`, `agent_report`,
`relations`, `relation_types`), а не
`standard`, поэтому coding-агенту под stdio его указывают явно
(`--profile standard`). Поднять HTTP-эндпоинт вручную, без launchd:

```bash
cod-doc mcp --transport streamable-http --host 127.0.0.1 --port 8801
```

Наружу порт не выставлять: аутентификации у MCP-эндпоинта нет, единственный
контроль — bind на loopback.

---

## REST API (без MCP)

Для систем, не поддерживающих MCP:

```bash
cod-doc serve  # → http://localhost:8765
```

Доступные endpoints:
```
GET  /api/config
GET  /api/projects
POST /api/projects
GET  /api/projects/{name}/status
GET  /api/projects/{name}/tasks
POST /api/projects/{name}/tasks
WS   /ws/projects/{name}/run     # запуск агента через WebSocket
```

### Пример: GitHub Actions

```yaml
- name: Check documentation freshness
  run: |
    cod-doc serve &
    sleep 2
    STATUS=$(curl -s http://localhost:8765/api/projects/myproject/status)
    STALE=$(echo $STATUS | jq '.stale_refs')
    if [ "$STALE" -gt 0 ]; then
      echo "::warning::Documentation has $STALE stale references"
    fi
```

---

## Только MASTER.md (без сервера)

Даже без запущенного MCP-сервера, MASTER.md полезен для LLM:

1. **Copilot instructions** → указать "читай MASTER.md первым"
2. **Контекстное окно** → скопировать MASTER.md в чат с любым LLM
3. **@workspace в Copilot** → Copilot найдёт MASTER.md через поиск по файлам

MASTER.md v0.2 спроектирован как двухслойный:
- Верхняя часть — таблицы, диаграммы, чеклист (понятно человеку)
- `<details>` блок — метаданные, хэши, протоколы (понятно LLM)

LLM может разобрать MASTER.md и выстроить карту проекта даже без MCP.

---

## Каталог MCP-инструментов

> Источник истины — `tools/list` MCP-клиента и `skill_list` для гайдов.
> Эта таблица — навигатор «что в каком семействе» на текущий релиз.
> Числа в колонке «Кол-во» и ИТОГО производные: pre-commit пересчитывает их
> по перечисленным в строке тулам (`python -m cod_doc.mcp.profile_counts
> --write`, DEBT-001). Добавил тул — впиши его имя в строку семейства,
> число руками не трогай.

| Семейство | Кол-во | Назначение | Ключевые тулы |
|-----------|-------:|------------|---------------|
| **doc.\*** | 20 | DB-backed документы | `doc_list`, `doc_body`, `doc_create`, `doc_rename`, `doc_update`, `doc_add_section`, `doc_patch_section`, `doc_delete_section`, `doc_move_section`, `doc_rename_section`, `doc_delete`, `doc_export`, `doc_drift`, `doc_drift_all`, `doc_get`, `doc_section_get`, `doc_accept`, `doc_update_status`, `doc_backfill_projection`, `doc_restore_titles` |
| **task.\*** | 21 | DB-backed задачи (lifecycle). Корень `task_create` — один из трёх (COR-032): `plan_scope` + `section_letter`, `story_id` (модуль берётся у истории) или `module` (поддержка без истории); без плана задача ложится в план `stream`, в секцию модуля. `task_list(module=…)` — задачи этой секции, в строке задачи — `module_key`. В `task_create_many` план и секция обязательны. `task_next_ready` отдаёт готовую задачу с верха очереди работ, в порядке `roadmap_get`: блокер места выше идёт на этом месте, `critical` очередь не обгоняет, срочное поднимает `queue_move` (COR-043) | `task_create`, `task_create_many`, `task_set_estimate`, `task_get`, `task_list`, `task_next_ready`, `task_update_status`, `task_update`, `task_move_to_section`, `task_move_to_plan`, `task_complete`, `task_set_blocker`, `task_add_dependency`, `task_remove_dependency`, `task_find_duplicate`, `task_log_progress`, `task_clear_blocker`, `task_list_blocked`, `task_stale`, `task_summary`, `task_heartbeat_context` |
| **task_doc.\*** | 5 | Артефакты, связанные с задачей | `task_doc_put`, `task_doc_get`, `task_doc_list`, `task_doc_revisions`, `task_doc_revert` |
| **task_checkout / task_release** | 2 | Атомарный захват задачи (PCA-200) | `task_checkout`, `task_release` |
| **plan.\*** | 16 | Планы исполнения и графы зависимостей. **Breaking (ADO-199, RFC 26 §3.3):** дефолтный слаг секции в `plan_create`/`plan_section_create` — `plan_section_slug` (`{LETTER}-{Kebab}`, напр. `F-Structure-protocol-RFC-24`), а не заголовок целиком; явный слаг вне конвенции, буква вне `^[A-Z]{1,2}$`, отрицательная позиция и управляющие символы в заголовке отклоняются. HTML-сущности в заголовке (`&amp;`) — не ошибка, а `warnings` в ответе. Уже лежащие в БД слаги вне конвенции читаются как прежде | `plan_create`, `plan_move`, `plan_freeze`, `plan_section_create`, `plan_section_update`, `plan_section_move`, `plan_section_delete`, `plan_list`, `plan_sections_list`, `plan_ready`, `plan_progress`, `plan_critical_path`, `plan_forward_chain`, `plan_reverse_chain`, `plan_audit`, `plan_export` |
| **story.\*** | 21 | User stories + acceptance criteria + секции. Состояния (COR-033): `draft` → `ready` → `in_progress` → `in_review` → `accepted` → `delivered`, в стороне `deferred`; `accepted` — «человек принял результат»: через MCP не ставится ни с каким `author`, только на странице истории или в CLI, «согласована, можно брать» — `ready` | `story_create`, `story_list`, `story_get`, `story_link`, `story_add_criterion`, `story_update_criterion`, `story_remove_criterion`, `story_supersede_criterion`, `story_set_criterion_met`, `story_update_status`, `story_coverage`, `story_section_create`, `story_section_list`, `story_section_update`, `story_section_merge`, `story_section_delete`, `story_set_section`, `story_tag_set`, `story_set_personas`, `story_persona_normalize`, `story_persona_apply` |
| **persona.\* (RFC 42 §3.4)** | 6 | Справочник ролей историй: исполнители (`acted_by`) и адресаты (`concerns`). Роль адресуется ключом, названием или алиасом; `persona_merge` переносит рёбра и имена `src` на `dst`, `persona_delete` — только роль без рёбер. `story_create`/`story_set_personas` принимают `acted_by`/`concerns`; неизвестная роль — ошибка с подсказками, роли заодно с историей не создаются. Только профили standard/full; `persona_list`/`persona_get` доступны reader'у | `persona_list`, `persona_get`, `persona_create`, `persona_update`, `persona_merge`, `persona_delete` |
| **milestone.\* (RFC 43 §8.7)** | 4 | Вехи: результат, горизонт (`now`, `next`, `later`), обязательные и необязательные пункты — истории или секции плана. Даты нет; `reached` выводится: обязательные истории `delivered`, в обязательных секциях закрыты все задачи. Прогноз вехи — в `timeline_get`. Только профили standard/full; `milestone_list` доступен reader'у | `milestone_list`, `milestone_create`, `milestone_update`, `milestone_delete` |
| **release.\* (RFC 43 §8.5)** | 3 | Выкаченные версии: версия, дата выкатки, состав. Релиз — факт, плановой даты у него нет; повторная запись той же версии обновляет её (`1.12.0` и `v1.12.0` — один релиз). Состав — рёбра `ships` к задачам и историям, со стороны задачи виден в `relations` как `shipped_in`. Только профили standard/full; `release_list` доступен reader'у | `release_list`, `release_record`, `release_delete` |
| **link.\*** | 4 | Гибридные ссылки между документами | `link_list`, `link_sync`, `link_verify`, `link_suggest_for_section` |
| **revision.\*** | 4 | История изменений сущностей. `revision_list` без `kind`/`ref` отдаёт проектную ленту (фильтры `since`/`author`/`entity_kind`); `revision_summary` — агрегат ленты по `day`/`entity_kind`/`author` за период одним вызовом (ADO-228) | `revision_list`, `revision_get`, `revision_revert`, `revision_summary` |
| **run.\*** | 1 | Инспекция прогонов встроенного оркестратора (ADR-012) | `run_get` |
| **approval.\*** | 5 | Human-in-the-loop одобрения | `approval_request`, `approval_list`, `approval_get`, `approval_resolve`, `approval_cancel` |
| **activity.\*** | 2 | Единый audit-таймлайн + GROUP BY агрегаты (RFC 27 F9) | `activity_list`, `activity_summary` |
| **routine.\*** | 7 | Cron-style health checks | `routine_create`, `routine_list`, `routine_get`, `routine_update_status`, `routine_delete`, `routine_run_now`, `routine_history` |
| **skill.\*** | 2 | Каталог skill-инструкций для агента | `skill_list`, `skill_get` |
| **agent.\* (cycle-5)** | 6 | Cycle-5 task-flow surface. На профиле `agent` (RFC 25 §3.2) в allowlist остались только `agent_capabilities`/`agent_report`, курс задают `ctx_*`/`context_get` из семейства ниже; task-centric `agent_pick`/`agent_get`/`agent_complete`/`agent_release` видны на `standard`/`full` | `agent_capabilities`, `agent_pick`, `agent_get`, `agent_report`, `agent_complete`, `agent_release` |
| **adr.\* (ADR-002)** | 18 | Architecture Decision Records: CRUD + supersede DAG + связи «уточняет»/«опирается на» (ARG-001) + полки (ARG-008) + task links + Mermaid diagrams + deprecate + projection sync | `adr_create`, `adr_get`, `adr_list`, `adr_update`, `adr_sync_body`, `adr_add_diagram`, `adr_supersede`, `adr_relate`, `adr_unrelate`, `adr_topic_list`, `adr_topic_create`, `adr_topic_update`, `adr_topic_move`, `adr_topic_delete`, `adr_set_topic`, `adr_deprecate`, `adr_link_task`, `adr_graph` |
| **context / capabilities / session** | 9 | Admin: snowball-сборка контекста, L0 bootstrap, tool discovery + per-tool describe, change-log, safe-call envelope, workspace defaults | `context_get`, `capabilities`, `tool_search`, `tool_describe`, `tools_diff`, `tool_call_safe`, `set_default_project`, `get_default_project`, `clear_default_project` |
| **check_config** | 1 | Самодиагностика сервера | `check_config` |
| **Legacy (YAML агент)** | 3 | Остаток legacy-surface после STB-002 (2026-06-08): resume-вход + context-хелперы. YAML CRUD (проекты/задачи/MASTER/поиск + hash/verify) удалён — БД источник истины. | `run_agent_once`, `get_agent_context`, `clear_agent_context` |
| **finding.\* (RFC 22)** | 4 | Внешние находки (ai-review / ZAIrgRush / routines): triage и промоушен в задачи. Только профили standard/full | `finding_list`, `finding_get`, `finding_promote`, `finding_dismiss` |
| **ctx.\* (RFC 22 / RFC 25 §3.2)** | 4 | Контекст для внешних потребителей: `ctx_docs` = `doc_list`, `ctx_search` = `search_service.search` с lazy reindex пустого FTS-индекса (CUR-007) и необязательным `projects=[слаг, …]` — кросс-проектный поиск в пределах одной (hub) БД, чужой `db_url` = ошибка (CUR-013), `ctx_drift` = `doc_drift_all` (SYM-006D); `ctx_search` и `ctx_drift` входят в дефолтный профиль `agent`, а `ctx_docs` с CUR-016 уступил там место `curator_next`. `ctx_drift_gate` — детерминированный гейт документации по файлам PR с идемпотентным PR-комментарием (SYM-010), только standard/full | `ctx_docs`, `ctx_search`, `ctx_drift`, `ctx_drift_gate` |
| **curator.\* (RFC 25 §3.5, RFC 28)** | 3 | Doc card куратора (CUR-016): дрейф проекции, нерезолвящиеся ссылки, протухшие записи реестра хэшей MASTER.md и открытые findings — одной очередью с готовой командой на каждый пункт; входит в дефолтный профиль `agent`, зеркало в CLI — `cod-doc ctx next`. Прогон куратора `curator_sweep` (ACU-004/006): в БД сам через общий исполнитель `project_repair`, файлы — только в клон куратора, прочее — в `reported`; по умолчанию сухой (`apply=false`), зеркало — `cod-doc ctx sweep`. `curator_sync` (ACU-003): выгрузка в клон `<COD_DOC_HOME>/curator/<slug>` и draft PR `curator/sync`, чекаут владельца и `main` не трогаются; зеркало — `cod-doc ctx sync`. Прогон и выгрузка — только профили standard/full | `curator_next`, `curator_sweep`, `curator_sync` |
| **scenario.\* (RFC 24 §9)** | 9 | Сценарии тестирования: авторская половина RFC 24 — что должно быть верно (вид, предусловия, шаги, ожидаемый результат, якорь в capability-документе) и проекция в `docs/system/scenarios/`. Вердикты покрытия сюда не попадают: это доказательства producer'а (STR-002). Только профили standard/full | `scenario_create`, `scenario_get`, `scenario_list`, `scenario_update`, `scenario_retire`, `scenario_set_steps`, `scenario_link`, `scenario_export`, `scenario_coverage` |
| **story_verification.\* (COR-046)** | 3 | Проверка истории человеком через сценарии: сводка по истории, список непроверенных и теги версий, на которых проверяют. Только чтение: подтверждение сценария и результаты прогона записывает человек в CLI (`cod-doc scenario confirm`, `cod-doc scenario run`). Не путать с `structure_scenarios`: там доказательства из тестов | `story_verification_get`, `story_verification_list`, `story_verification_versions` |
| **question.\* (OQM)** | 14 | Открытые вопросы — сущность БД, в markdown не проецируется: вопрос, контекст, варианты ответа, статус `open/resolved/dropped`, ссылки на документы/секции/код/задачи/ADR с проверкой существования. Только профили standard/full | `question_create`, `question_get`, `question_list`, `question_update`, `question_resolve`, `question_drop`, `question_reopen`, `question_delete`, `question_option_add`, `question_option_update`, `question_option_remove`, `question_link`, `question_verify`, `question_import` |
| **relation.\* (RFC 39)** | 7 | Граф связей между сущностями проекта: `kind:key` на обоих концах, словарь отношений (встроенный и проектный, без миграции), обратные имена и алиасы, ссылки вперёд, проверка `code:`/`url:`. `relate` на ошибке перечисляет допустимые типы пары и даёт готовый пример вызова. `relations` и `relation_types` видны и на профиле `agent` (навигация куратора); запись — только standard/full | `relate`, `unrelate`, `relations`, `relation_types`, `relation_type_define`, `relation_type_deprecate`, `relation_verify` |
| **assist.\* (RFC 37)** | 10 | Ассистент страницы. Чтение без расхода LLM — `assist_gaps` (карточка пробелов предмета, правила), `assist_get` (тред сессии), `assist_list`, `assist_policy_get` (уровень и лимиты): видно на профиле `agent` («треды читают другие агенты») и роли `reader`. Ход и управление — только standard/full: `assist_turn` (`wait=True` отдаёт результат, `wait=False` — билет; ход исполняет демон, итог читается `assist_get`; события шины веба от хода через MCP не приходят — панель обновляется опросом, RFC 37 §16.4), `assist_open`, `assist_turn_cancel`, `assist_context_set`, `assist_close`, `assist_policy_set`. `project` обязателен; `author` у `assist_open`/`assist_turn`/`assist_close` обязателен (они тратят токены узла, квота считается на автора), под токеном он сверяется с владельцем (SYNC-202). `ASSIST_TURN_TOOLS` (`assist_open`, `assist_turn`, `assist_turn_cancel`, `assist_context_set`) — второе объектное исключение для слабых ролей рядом с `QUESTION_ANSWER_TOOLS`: reader ходит только по своему вопросу, responder — по любому, решает `assist_service`; `assist_close` и `assist_policy_set` слабым ролям закрыты. Ошибки ассистента — конвертом `{ok: false, error: {code, …}}`. Демон при старте закрывает зависшие ходы, при остановке ждёт фоновые. Ретеншн сессий — рутина `assist_sweep` (заводится как прочие: `routine_create`) | `assist_gaps`, `assist_get`, `assist_list`, `assist_policy_get`, `assist_open`, `assist_turn`, `assist_turn_cancel`, `assist_context_set`, `assist_close`, `assist_policy_set` |
| **structure.\*** | 5 | Pinned code-structure snapshots, drift, scenarios and BFS context (not projection drift; not ai_review findings) | `structure_get`, `structure_context`, `structure_drift`, `structure_scenarios`, `structure_diff` |
| **doc_tree.\* / doc_node.\* (ADO-116)** | 8 | Дерево документации как данные: разделы с намерением и порядком, детерминированная раскладка по правилам и Инбокс для того, что правилам не подошло. `doc_tree_classify` по умолчанию `dry_run=true` и не трогает то, что человек разложил руками. Только профили standard/full | `doc_tree_get`, `doc_tree_unplaced`, `doc_tree_init`, `doc_tree_classify`, `doc_set_node`, `doc_node_create`, `doc_node_update`, `doc_node_delete` |
| **doc_node_health.\* / doc_node_intent.\*** | 3 | Пробелы в наполненности разделов: пусто, ниже `min_docs`, без `intent`, вырожденная типизация корпуса, пачка безымянных индексов. Дерево отвечает «где лежит», это — «чего не написано». `doc_node_health_sync` пишет находки в общую таблицу `finding`, поэтому пробел виден `curator_next` и промоутится в задачу. Детерминированная часть без LLM; `doc_node_intent_analyze` — вердикт модели «покрывают ли документы раздела его intent», в своей партиции находок, чтобы упавший проход не закрыл детерминированные. Только профили standard/full | `doc_node_health_get`, `doc_node_health_sync`, `doc_node_intent_analyze` |
| **repair.\* (ADO-192)** | 2 | Фаза D команды `cod-doc update`: починка состояния проекта по карточке `curator_next` — `edited_in_place` → `doc import`, протухший реестр хэшей `MASTER.md` → пересчёт, нерезолвящиеся derived-ссылки → resync секций, замки старше TTL → снятие, незаведённое дерево разделов (проект старше ADO-116) → засев дефолтного без раскладки. Остальное (`stale_export`, `conflict`, `missing`, hash `BROKEN`, `unplaced`, findings) уходит счётчиками в `reported_only`. `dry_run=true` по умолчанию: тул, молча переписывающий десяток документов на спекулятивном вызове, — мина. Фазы A–C на MCP не выставлены, см. абзац ниже. Только профили standard/full. `master_hash_update` (DEBT-009) — зеркало `cod-doc hash update`: реестр `MASTER.md`, заведённый документом, пересчитывается в БД, файл не трогается; по умолчанию сухой | `project_repair`, `master_hash_update` |
| **sync.\* (RFC 29 §10.7)** | 5 | Синхронизация проекта с remote: `sync_status` — голова реплики и remote, ahead/behind (делает fetch), неотправленные операции, открытые конфликты, restricted-документы, `verify=true` сверяет дайджест состояния (§3.7); `sync_pull` — fetch + слияние с хвостом (`dry_run`), конфликты — в `PullResult.conflicts`; `sync_push` — упаковка хвоста журнала в changeset и CAS `refs/main`; `sync_conflicts` — конфликты слияния (`status=open\|resolved\|all`): в БД «наше», «их» лежит в конфликте; `sync_resolve` — разрешение `take=ours\|theirs\|<текст>` с операцией, ревизией и событием `sync.conflict_resolved`, ответ — конфликт плюс `revision_id`. Ошибки — `ValueError` с кодом `SYNC-NNN` в начале сообщения. Remote заводит человек (`cod-doc remote add`), в MCP настройки remote нет намеренно. Только профили standard/full; на `agent` сигнал о конфликтах — пункт очереди `curator_next` | `sync_status`, `sync_pull`, `sync_push`, `sync_conflicts`, `sync_resolve` |
| **roadmap.\* / timeline.\* (RFC 36)** | 2 | Дорожная карта: порядок работ всего проекта (в работе → место в очереди работ → секция → приоритет, блокер подтягивается к задаче, которую держит, в том числе из другого плана) и прогноз по недельной пропускной способности — вилка p50/p85 «когда очередь дойдёт до задачи», **не срок**. Ничего не пишет; цикл в графе — `ValueError` с циклами. Чьё место несёт задачу — `queue_item` строки. Порядок меняют `queue_move` и `plan_move`; в нём же готовую работу берут `task_next_ready` и `agent_pick`, и цикл их не останавливает — блокеры тогда не подтягиваются. `timeline_get` (COR-055) — факт рядом с прогнозом: по планам, а с `plan_scope` и по задачам — отрезки в статусе `in_progress` из журнала событий, закрытие, p50/p85, план из снимка прогноза и сдвиг в днях (COR-056), релизы, вехи; у цикла в графе есть факт и нет прогноза. Только профили standard/full | `roadmap_get`, `timeline_get` |
| **queue.\* (COR-033)** | 2 | Единая очередь работ: истории (`ready`/`in_progress`/`in_review`), планы RFC с открытыми задачами и задачи поддержки (план `stream`, без истории) в одном порядке. `queue_list` отдаёт места и `transfer_hints` — задачи, которых ждёт история, стоящая раньше владельца; `queue_move` ставит место `before`/`after` другого (`story:US-014`) или на `position`: одна ревизия, событие `queue.moved`. Только профили standard/full; `queue_list` доступен reader'у | `queue_list`, `queue_move` |
| **flow.\* (RFC 33)** | 1 | Метрики потока: `flow_metrics_rebuild` пересчитывает `task_metrics` закрытых задач — время в `in_progress` и `blocked` — из журнала переходов `activity_event` (FLW-003); дубли `task.status_changed` без `old_status` игнорируются, задачи старше журнала остаются без длительностей. Идемпотентно, `dry_run`; одно событие `metrics.rebuilt`. Только профили standard/full | `flow_metrics_rebuild` |
| **ИТОГО** | **242** | | |

Legacy-семейство дублирует часть DB-поверхности (например `add_task` ↔
`task_create`, `list_tasks` ↔ `task_list`) и помечено `DEPRECATED` в
docstring соответствующих тулов. Для новых интеграций — игнорируй legacy
и опирайся на DB-поверхность; будущий профиль `--profile standard` (PCA-951)
скроет legacy полностью.

### Почему на MCP выставлена только фаза D `cod-doc update`

У команды `cod-doc update` четыре фазы: A — своп рантайма
(`~/.cod-doc/runtime` + `launchctl kickstart -k`), B — миграции схемы,
C — верификация, D — автопочинка состояния проекта. На MCP выставлена
ровно D (`project_repair`). Остальные три — не «пока не сделали», а
не могут там жить:

1. **Тул не сможет вернуть собственный результат.** Своп рантайма плюс
   `launchctl kickstart -k com.cod-doc.mcp` завершает ровно тот процесс,
   который исполняет вызов. Клиент получит обрыв транспорта, а не ответ.
   Инструмент, у которого нет обратного пути к вызвавшему, инструментом не
   является.
2. **Проверить исход нечем.** Поверхность, через которую проверяют, и есть
   подменяемая: после свопа спрашивать «что получилось» не у кого, пока
   демон не поднимется заново — а поднимется он уже вне вызова.
3. **У фазы A нет проектного скоупа.** Она про рантайм машины, а не про
   проект, тогда как контракт `cod_doc/mcp/tools/_db.py` — «`project`
   обязателен в каждом DB-туле» (демон общий, дефолтного проекта у него
   нет вовсе). Тул с обязательным и при этом бессмысленным аргументом врёт
   о том, что делает.
4. **Миграции из MCP-тула — ровно тот баг, ради которого построен
   subprocess-relay.** Тул по построению исполняется старым кодом и накатит
   старую alembic-голову: процесс держит в памяти модули той сборки, с
   которой стартовал, и `alembic upgrade head` из него — это head до
   обновления.

Фаза D под эти ограничения не попадает: она работает с данными проекта,
имеет осмысленный `project`, ничего не подменяет под собой и возвращает
результат тому же клиенту.

## MCP Resources

| URI | Тип | Описание |
|-----|-----|---------|
| `cod-doc://config` | Статический | Текущая конфигурация |
| `cod-doc://projects` | Статический | Список проектов |
| `cod-doc://project/{name}/master` | Шаблон | MASTER.md проекта |
| `cod-doc://project/{name}/tasks` | Шаблон | Задачи проекта |

## MCP Prompts

| Промпт | Назначение | Параметры |
|--------|-----------|-----------|
| `doc_review` | Ревью документации | `project_name`, `focus?` |
| `doc_plan` | План документирования | `project_name` |
| `onboard_project` | Онбординг нового проекта | `project_name` |

---

## Сравнение вариантов

| Критерий | MCP (HTTP-демон) | MCP (stdio) | REST API | Только MASTER.md |
|----------|------------------|-------------|----------|-------------------|
| Процессов на машине | 1 на профиль | 1 на клиентскую сессию | 1 | 0 |
| Настройка | Один раз, глобально | В каждом клиенте | Простая | Никакой |
| Copilot Chat | ✅ | ✅ | ❌ | Частично |
| Claude Desktop | ✅ | ✅ | ❌ | Через copy-paste |
| CI/CD | ✅ | ❌ | ✅ | ❌ |
| Кол-во инструментов | 155 | 155 | ~8 | 0 |
| Семантический поиск | ✅ | ✅ | ❌ | ❌ |
| `project` в вызове | обязателен | можно через дефолт | — | — |
| Дефолтный проект | нет (общий процесс) | есть (процесс = сессия) | — | — |

---

## Рекомендации

**По умолчанию:** HTTP-демон, одна регистрация на харнесс. Это единственный
вариант, при котором число процессов не растёт с числом открытых окон, а
каталог тулов не удваивается от случайного второго конфига.

**stdio:** когда демона нет и поднимать его некуда — контейнер, чужая машина,
одноразовое окружение CI.

**REST API:** для систем без поддержки MCP. Проверка свежести документации,
автосоздание задач при обнаружении stale refs.

**Только MASTER.md:** нулевая настройка, Copilot находит файл через
@workspace. Годится для быстрого старта и чужих репозиториев.

## Как я предлагаю учиться дальше

Хороший следующий цикл обучения:

1. Я показываю тебе живой smoke test MCP-клиентом.
2. Потом мы вместе добавляем ещё один tool.
3. Потом ты сам формулируешь, чего не хватает документационному workflow.
4. После этого уже решаем, оставлять ли нативный MCP server или делать bridge поверх REST.
