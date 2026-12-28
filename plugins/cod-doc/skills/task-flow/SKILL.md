---
name: task-flow
description: |
  Работа с задачами cod-doc: атомарный checkout → работа → complete с
  commit-sha → release, создание задач и секций плана, grooming. Порядок
  инструментов: MCP-тулы → CLI. Триггеры: задача, task, checkout, complete,
  закрой задачу, возьми задачу, plan ready, секция плана, plan section,
  очередь задач, blocked_by, связать задачу, relate, relations.
---

# Task flow — статус задачи живёт в БД

Источник истины — `<project>/.cod-doc/state.db`, не markdown. Закрытие задачи
правкой .md — не закрытие, а расхождение: проекция скажет «done», очередь и
`blocked_by` останутся прежними.

## Профиль

Роль выводит `agent_capabilities()` по профилю MCP-сервера (RFC 27, AFT-004):

| Профиль | Где | `role` | `forbidden` | Скилл |
|---|---|---|---|---|
| `standard` / `full` / `minimal` | демон `:8801` — `standard` | `coder` | пуст | применяется: checkout → работа → complete законны |
| `agent` | демон `:8802` | `doc-curator` | `agent_pick`, `task_checkout`, `task_complete` | **не применяется**: вход в работу — `curator_next` |

Сомневаешься — вызови `agent_capabilities` и следуй `role`.

Слаг проекта нужен почти в каждом вызове. Определи один раз:
`cod-doc project list --json` (`[{slug, root_path, db_url}]`).
Мутирующий ad-hoc SQL по этой БД — запрещён: мимо него не пишутся ревизии и
activity events.

## Цикл

1. **Очередь** — `task_next_ready` по проекту или `plan_ready(project, plan_scope)`
   внутри одного плана. Зависимости уже учтены, бери верх. По проекту порядок даёт
   единая очередь (`queue_list`, `roadmap_get`), а не приоритет: `critical` внизу
   очереди ждёт, срочное наверх ставит человек (`queue_move`). В `plan_ready` —
   приоритет, затем task_id. CLI (по плану):
   `cod-doc plan ready <scope> -p <slug> --json`.
2. **Захват — атомарный `task_checkout(project, task_id, agent="agent:<модель>")`**
   (CLI: `cod-doc task checkout <TASK_ID> -p <slug> --agent <имя>`).
   Не голый status-переход: `todo → in_progress` через `task_update_status`
   падает по протоколу. Идемпотентен для того же `agent`; чужой лок даёт
   конфликт, а не перетирание.
3. **Работа.** Промежуточный прогресс — `task_log_progress`, не комментарий в
   markdown. Гейт проекта — до закрытия, не после.
4. **Коммит** — conventional + ID задачи: `feat(scope): TASK-ID — суть`.
5. **Закрытие** — `task_complete(project, task_id, commit_sha=..., author="agent:<модель>")`
   (CLI: `cod-doc task complete <TASK_ID> -p <slug> --commit <sha>`).
   Валидирует `blocked_by`, из `todo` сам делает checkout-ногу
   `todo → in_progress` (ADO-038), пишет revision + activity event.
   Замок checkout снимает сам.
6. **Не закончил работу** — `task_release(project, task_id, agent=...)`
   (CLI: `cod-doc task release <TASK_ID> -p <slug> --agent <имя>`), а не тихо
   брошенный лок: иначе задача числится захваченной, и всё, что читает замок
   (фильтр `locked` в `task_next_ready`, предупреждение `task_in_progress` в
   `task_add_dep`), видит её занятой.

**Автор.** Формат `author` и `agent` — `<вид>:<имя>`: агент пишет
`agent:<модель>`, человек — `human:<имя>`. Строка не по формату (`claude-sync`)
ложится в журнал как `unknown`. На сервере с токенами имя — handle владельца токена:
`agent:<владелец>/<агент>` (`agent:dakh/claude-code`); `author` там можно не
передавать, подставится владелец токена, а чужой отклоняется с SYNC-202. `agent` в
`task_checkout` и `task_release` нужен всегда. В CLI — `--author agent:<модель>`: без
него в журнале останется только `cli`.

## Что где лежит

| Нужда | MCP | CLI |
|---|---|---|
| checkout | `task_checkout` | `cod-doc task checkout <TASK_ID> -p <slug> --agent <имя>` |
| release | `task_release` | `cod-doc task release <TASK_ID> -p <slug> --agent <имя>` (`--force` — чужой лок) |
| создание в секции плана | `task_create(plan_scope, section_letter, …)` | `cod-doc task create --plan <scope> --section <L> … -p <slug>` |
| создание в истории или модуле, без выбора плана | `task_create(story_id=…)` / `task_create(module=…)` | `cod-doc task create --story US-7 …` / `--module <KEY> …` |
| задачи модуля | `task_list(module=…)` | `cod-doc task list --module <KEY>`, поддержка — `cod-doc story section show <KEY>` |
| закрытие | `task_complete` | `cod-doc task complete <TASK_ID> -p <slug> --commit <sha>` |
| секция плана | `plan_section_create(project, plan_scope, letter, title)` | `cod-doc plan section create PLAN_SCOPE LETTER TITLE -p <slug>` |
| grooming (description / acceptance / priority / affects_files) | `task_update` | `cod-doc task update` |
| перенос в другую секцию того же плана | `task_move_to_section` | `cod-doc task move TASK_ID… -p <slug> --plan <scope> --section <L>` |
| перенос в другой план (ADO-243) | `task_move_to_plan` | `cod-doc task move-plan TASK_ID… -p <slug> --plan <scope> --section <L>` (`--from-section scope:L` — всю секцию) |
| смена title | по дизайну нет: `cancel` с причиной + новая задача | — |
| поиск дубля перед созданием | `task_find_duplicate` | — |
| зависшие задачи | `task_stale`, `task_list_blocked` | — |

MCP недоступен → CLI (`cod-doc task …`); ad-hoc скрипты по `state.db`
запрещены.

Корень задачи — один из трёх: секция плана, история (у неё должен быть модуль,
`story_set_section`) или модуль — для поддержки без истории. Задача без плана
ложится в план `stream`, в секцию модуля; заводить их руками не нужно. `module`
вместе с планом — ошибка.

## Связи задачи

Задача ↔ история, вопрос, ADR, документ, сценарий, код — граф связей
(RFC 39): один тул на все пары, адрес сущности — `kind:key`
(`task:ADO-012`, `story:US-007`, `document:<doc_key>`). Подробно — скилл
cod-doc `relations` (`skill_get`).

| Нужда | MCP | CLI |
|---|---|---|
| что уже связано | `relations(project, ref="task:X-1")` | `cod-doc rel ls task:X-1 -p <slug>` |
| допустимые типы пары | `relation_types(project, from_kind, to_kind)` | `cod-doc rel types --from story --to task -p <slug>` |
| связать / развязать | `relate` / `unrelate(project, from_ref, type, to_ref, note=…)` | `cod-doc rel add story:US-7 implemented_by task:X-1 -p <slug>` / `rel rm …` |
| задача блокирует задачу | `task_add_dependency` — **не** `relate` | `cod-doc task add-dep` |

Тип не угадывай: на неверный `relate` отвечает списком допустимых типов и
готовым вызовом. `relates_to` (алиас `see_also`) — запасной, с `note`.
`blocked_by` между задачами `relate` отвергает и называет
`task_add_dependency`: только она держит ready-множество и запрет циклов.
`task_create(story_id=…)` по-прежнему сам пишет `implemented_by`.

## Разбор бэклога

Разросшийся план (секция-свалка без цели, внутри — самостоятельные треки)
распиливается на тематические планы **переносом**, а не пересозданием: перенос
сохраняет `task_id`, ревизии, документы задачи и зависимости, пересоздание их
теряет.

1. **Сначала зомби.** Сверь открытые задачи с кодом и историей коммитов:
   сделанное — `task_complete` с настоящим sha, устаревшее — `cancelled` с
   причиной. Переносить имеет смысл только живое.
2. **Целевой план — с явным префиксом:** `plan_create(project, scope,
   id_prefix="WEB", sections=[…])` (CLI: `cod-doc plan create <scope> -p <slug>
   --principle … --id-prefix WEB`). Без него новые задачи плана унаследуют
   префикс переехавших.
3. **Перенос с `dry_run=True`**, затем по-настоящему. Читай `warnings`: рёбра
   зависимостей между планами законны, но `plan_critical_path` /
   `plan_forward_chain` / `plan_reverse_chain` их не видят.
4. **Чужой замок не трогается.** Задача, захваченная другим агентом, в батче
   даёт ошибку; снимать её — решение владельца через `task_release --force`.
5. **Источник опустел — закрой его** audit-отчётом, как закрытую секцию.

## Статусы

Семь канонических bucket'ов: `backlog`, `todo`, `in_progress`, `in_review`,
`blocked`, `done`, `cancelled`; legacy-алиасы `pending` ≡ `todo`,
`in-progress` ≡ `in_progress`. Единственный источник истины по переходам —
`services/task_status_machine.py::ALLOWED_TRANSITIONS` в самом cod-doc; не
изобретай переходы по памяти, спроси `capabilities` / `tool_describe`.

## Перед закрытием

- Acceptance criterion выполнен буквально; «по смыслу» — это не выполнен.
- Гейт проекта зелёный.
- Закрыта последняя задача секции плана → audit-отчёт в `docs/system/audit/`,
  если проект держит эту конвенцию.
