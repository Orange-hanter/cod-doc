---
name: task-standard
description: |
  Стандарт постановки и оформления задач. Title-формат, обязательные и
  рекомендуемые поля, когда добавлять acceptance, как пользоваться
  blocked_by / story_id / affects_files, семантика priority, status-flow,
  когда дробить задачу, anti-patterns.
  Триггеры: task, task_create, add_task, update_task, поставить, задача,
  задачу, бэклог, decompose, breakdown, новая задача, постановка, plan task.
---

# Skill — Task standard

## Когда подгружается

Задачи, в которых LLM / пользователь **создаёт**, **разбивает** или
**ставит** задачу: `task_create`, `task_update_status`, `plan_create`,
ручная постановка через web / MCP. Триггер-keywords: `task`,
`task_create`, `add_task`, `update_task`, `acceptance`, `blocked_by`,
`story_id`, `affects_files`, `задача`, `задачу`, `бэклог`,
`decompose`, `breakdown`, `новая задача`, `постановка`, `plan task`.

## Принцип

Задача — узел графа исполнения. Она ДОЛЖНА быть атомарной (один
исполнитель, один merge), верифицируемой (есть DoD) и узнаваемой (имя
описывает действие, а не предметную область).

## 1. Title

- **Глагол первым**, императив: «Implement X», «Refactor Y»,
  «Fix Z», «Audit module Auth», «Migrate from A to B».
- **≤ 80 символов**, без точки в конце, без emoji.
- **Без vague-слов** («улучшить ui», «поправить», «доделать», «sort
  out»). Если непонятно ЧТО сделать — задача ещё не готова, верни в
  backlog с TODO в description.

## 2. Обязательные поля при создании

| Поле | Зачем |
|------|-------|
| `title` | См. §1 |
| `type` | `feature` / `bug` / `refactor` / `test` / `docs` / `chore` |
| `priority` | См. §4 — порядок внутри места в очереди работ |
| корень | Один из трёх — см. ниже; без корня `task_create` отказывает |

Корень задачи:

- **секция плана** — `plan_scope` + `section_letter`: работа по RFC или плану;
  `story_id` можно добавить к ней;
- **история** — один `story_id`: план выбирать не надо, но у истории должен
  быть модуль (`story_set_section`);
- **модуль** — `module` (ключ из `story_section_list`): поддержка и мелкие
  работы без истории.

Задача истории или модуля ложится в план `stream`, в секцию этого модуля;
сам план и секцию заводит `task_create`.

## 3. Рекомендуемые (почти обязательные) поля

| Поле | Когда обязательно |
|------|---------------------|
| `description` | Всегда для `feature` / `refactor`. Описывает ПОЧЕМУ + контекст; не пересказывает title. |
| `acceptance` | Для `priority >= medium`. Definition of Done — формат checklist'а. Без AC задача не закрывается. |
| `affects_files` | Если scope ограничен ≤ 5 файлами. Используется аудитом drift. |
| `blocked_by` | Task_id'ы, которые ДОЛЖНЫ завершиться раньше. Не «было бы хорошо», а технически невозможно начать без них. |
| `story_id` | Если задача реализует часть user-story — обязательно. Связывает execution с requirements. |

## 4. Priority semantics

Приоритет решает порядок внутри одного места очереди работ (история, план,
задача поддержки) и внутри `plan_ready`. Очередь проекта он не обгоняет:
`task_next_ready` и `agent_pick` берут готовую работу с её верха, и `critical`
внизу очереди ждёт. Срочное наверх ставит человек (`queue_move`).

- `critical` — инцидент / блокер релиза. Берёшь СЕГОДНЯ, всё остальное
  откладывается; место в очереди — наверх.
- `high` — первым среди задач своего места.
- `medium` — default.
- `low` — nice-to-have. Готов отложить на квартал. Не блокирует ни одну
  user-story.

Не более **20%** задач плана должны иметь `critical` / `high` — иначе
приоритеты обесцениваются.

## 5. Status flow

Каноническая 7-state taxonomy (proposal 08, единый источник —
`cod_doc/services/task_status_machine.py::ALLOWED_TRANSITIONS`):

```
backlog ─→ todo ─→ in_progress ─→ in_review ─→ done
                       │              │
                       ↓              ↓
                    blocked        cancelled
                       │
                       └──→ todo (после устранения blocker)
```

- `backlog` — в плане, но не приоритезирована.
- `todo` — ready to pick up.
- `in_progress` — взята в работу. Должны быть коммиты ≤ 24h.
  **Переход `todo → in_progress` идёт ТОЛЬКО через `task_checkout`**
  (proposal 06, PCA-200) — `task_update_status` его отклонит.
- `in_review` — код / док готов, ждёт решения человека. AC не помечен ✓ до review.
  Запрос одобрения (`approval_request`) переводит связанные задачи сам, и вопрос
  записан в approval. При ручном переводе напиши в `reason`, какого решения ждёшь
  (например, «ревью PR #12»): отдельного поля для этого нет.
- `blocked` — без причины не принимается (WRK-004). `task_update_status` требует
  `blocked_by` (id задач) или `waiting_for` (кого или что ждём) и `reason` — что
  должно произойти. Причина, записанная раньше (`task_set_blocker`, открытый
  блокер), годится. Возврат в `todo` / `in_progress` снимает `blocked_reason`.
- `done` — выполнено, AC checklist все ✓, drift-check (см. skill `module-audit`) пройден для модуля при необходимости.
- `cancelled` — отменено. Зачем — комментарий через `task_log_progress`.

### Legacy-алиасы

В старых задачах / `tasks.yaml` встретится 3-state набор. Они валидны
наравне с каноническими — `task_status_machine.normalise` коллапсирует их
в соответствующий bucket до проверки перехода:

| Legacy | Canonical |
|--------|-----------|
| `pending` | `todo` |
| `in-progress` (с дефисом) | `in_progress` (с underscore) |
| `done` | `done` |

При записи новых задач используй канонические имена; legacy остаётся
только для backward-compat.

### Правка уже созданной задачи (grooming)

Переформулировать скоуп и переоценить приоритет — штатная операция, а не
повод лезть в БД (ADO-067):

| Поверхность | Как |
|---|---|
| MCP | `task_update(project, task_id, description=…, acceptance=…, priority=…, affects_files=[…], affects_files_mode="replace"\|"add"\|"remove")` — любое подмножество полей; `affects_files_mode` по умолчанию `replace` (`affects_files=[]` очищает набор); ответ содержит `updated_fields` (и `warnings` для путей вне корня проекта) |
| CLI | `cod-doc task update TASK_ID -p SLUG --description … --acceptance … --priority … --affects-file PATH… --affects-mode replace\|add\|remove` (режим по умолчанию — `replace`; `--clear-affects-files` — очистить) |

Пути `affects_files` — метки локальности, а не файлы: пробелы по краям
срезаются, пустой путь и невидимые символы (управляющие, bidi, U+200B, BOM,
разделители строк) отвергаются — ZWJ/ZWNJ эмодзи и письменностей допустимы;
`../` и абсолютные пути пишутся как есть. Абсолютный путь вне корня проекта
(или при незаданном `root_path`) записывается, но ответ несёт `warnings` (AFT-012).
Код, который однажды начнёт резолвить `affects_files` в файловую систему, обязан
сам нормализовать путь и проверить, что он внутри корня: сервис этого не делает.

Каждое изменённое поле пишет ревизию и activity event
(`task.description_updated` / `task.acceptance_updated` /
`task.priority_changed` / `task.affects_files_updated`), поэтому `--reason`
стоит заполнять. Устаревшие `affects_files` правь сразу (AFT-021): по ним
считается локальность задачи в ready-выборке.

`title` тул не меняет: смена имени — это смена идентичности задачи, заводи
новую и отменяй старую. Статус живёт отдельно (`task_update_status` /
`task_checkout`).

## 6. Когда дробить задачу

Дроби на subtasks (через `blocked_by`), если выполняется ХОТЯ БЫ ОДНО:

- ≥ 1 рабочий день одного исполнителя
- > 3 файлов меняется одним merge
- AC раскладывается на «выполнить A» + «выполнить B» + «выполнить C»
- Разные типы (`feature` + `test` + `docs`) — каждое отдельной задачей

Subtask наследует `plan_id` / `section_id` родителя.

## 7. Anti-patterns

- ❌ «Улучшить документацию» — нет scope, нет DoD.
- ❌ in_progress без коммитов > 24h — назначь blocker или верни в todo.
- ❌ done без проверки AC — pencil-whip.
- ❌ blocked без `blocked_reason` — невозможно разблокировать.
- ❌ План ради одной мелкой задачи — возьми корнем историю или модуль.
- ❌ Все задачи priority=high — обесценивает фильтр.
- ❌ AC формата «должно работать» — не верифицируемо. Пиши как checklist:
      «✓ POST /api/x возвращает 201 с {id, created_at}; ✓ DB-row создан
      в таблице Y; ✓ тест в tests/api/test_x.py покрывает happy + 400-error».

## Связанное

- Полная спецификация формата: `docs/system/standards/task-plan.md`.
- Skill `plan-to-tasks` — как раскладывать execution-plan на узлы.
- Skill `module-audit` — что проверять при закрытии модуля.
- Skill `validation` — write-path валидация структуры задач.
