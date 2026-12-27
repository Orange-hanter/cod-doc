---
type: capability
scope: user-stories-graph
status: draft
source_of_truth: true
owner: cod-doc core
created: 2026-04-19
last_updated: 2026-12-16
related_docs:
  - ../DATA_MODEL.md
  - ../standards/task-plan.md
  - plan-management.md
---

# Capability — User Stories & Dependency Graph

> User stories как first-class сущности; граф зависимостей — между задачами, историями и модулями.

## 0. As implemented (2026-09-15)

MCP `story_create` / `story_add_criterion` / `story_link` / `story_coverage`
и CLI `cod-doc story …`. Coverage — derived (`CoverageStatus`), не
хранимый вердикт. Дубликат `story_id` → `StoryAlreadyExistsError`.

## 1. Проблема ручного подхода

В Restate: `Docs/obsidian/User Stories.md` — один огромный файл (~50K). Связь «какая задача реализует историю US-014» живёт только в голове автора. Связь «какие истории затрагивает модуль M1» — мучительный grep. При рефакторинге — частичный дрейф.

COD-DOC:

- Каждая story = запись в `user_story`.
- Связи с задачами/документами/модулями — в `story_link`.
- Acceptance criteria — отдельные записи, с флагом «met». Флаг
  выставляется с обеих машинных поверхностей: `story_set_criterion_met`
  (MCP) и `cod-doc story set-criterion` (CLI). До ADO-145 у
  `set_criterion_met` не было ни одного вызывающего: флаг существовал в
  схеме, но выставить его было нечем, и полное покрытие было
  недостижимо для любой истории с критериями.
- Секции (`story_section`) — реестр продуктовых модулей проекта; история
  ссылается на секцию через `user_story.section_id`. До ADO-143 секция
  угадывалась регексом по прозе нарратива и на нелатинском корпусе не
  угадывалась никогда.
- Всё ↔ всё — SQL-запросом.

## 2. Структура user story

```yaml
---
type: user-story
status: accepted
owner: product
story_id: US-014
persona: Agency Owner
priority: high
tags: [agency, onboarding]
---

## Narrative
As an **Agency Owner**, I want to onboard my team via invite link, so that I don't have to
manually register each agent.

## Acceptance Criteria

- [ ] Invite link expires in 7 days.
- [ ] Revoked invite cannot be used.
- [ ] Used invite increments `Agency.seats_used`.

## Linked implementations
- Module: [[doc:modules/M10-agencies/overview]]
- Plan: [[doc:plans/M10-agencies/M10-agencies-task-plan]]
- Tasks:
  - [[task:AGN-012]] — invite issuance
  - [[task:AGN-013]] — expiration check
```

## 3. Операции

Сервис — модуль-пакет `cod_doc/services/story_service/`, а не класс;
имена ниже сверены с `__all__`.

| Операция | Сервис |
|----------|--------|
| Создать историю | `story_service.create` |
| Добавить acceptance-критерий | `story_service.add_criterion` |
| Отметить критерий met/unmet | `story_service.set_criterion_met` |
| Связать с задачей/документом/модулем | `story_service.link` |
| Список покрытых историей задач | `story_service.list_tasks(story_id)` |
| Статус покрытия (derived) | `story_service.coverage(story_id)` |
| Завести секцию | `story_service.create_section` |
| Привязать историю к секции | `story_service.assign_section` |
| Секции проекта | `story_service.list_sections` / `section_keys` |

«Список историй, касающихся модуля» в этой таблице стоял как
`StoryService.by_module(module_id)` — такой функции нет и не было. Связи с
модулем живут в `story_link` (`to_kind='module'`), и разворачиваются
запросом, а не отдельным методом; заводить его — отдельное решение, а не
правка документа.

## 4. Состояния и покрытие

### 4.1. Состояния (COR-033)

Хранимое `user_story.status`; единственный источник переходов —
`cod_doc/services/story_status_machine.py`.

| Состояние | Смысл | Куда можно |
|---|---|---|
| `draft` | черновик | `ready`, `deferred` |
| `ready` | готова к работе: согласована, можно брать | `in_progress`, `draft`, `deferred` |
| `in_progress` | в работе | `in_review`, `ready`, `deferred` |
| `in_review` | на приёмке | `accepted`, `in_progress` (с причиной) |
| `accepted` | принята: человек принял результат | `delivered`, `in_progress` (с причиной) |
| `delivered` | доставлена | `accepted` (с причиной) |
| `deferred` | отложена | `draft`, `ready` |

- `accepted` ставит только явно названный человек — автор `human:<имя>`; `cli`,
  имена без префикса и пустой автор отвергаются (`may_accept`). В вебе автора
  ставит сервер (`human:web`), в CLI его называют сами: `--author human:<имя>`.
  Через MCP принять историю нельзя ни с каким автором. Возврат
  `delivered` → `accepted` — по тому же правилу. До COR-033 слово значило «требование согласовано» — теперь это `ready`.
- Создать историю можно в `draft`, `ready` и `deferred`.
- Checkout задачи, связанной `implemented_by`, переводит историю из `ready` в
  `in_progress` в той же транзакции; автор — взявший задачу. Так же работает
  `task_complete` из `todo`. Прочие состояния не трогаются.

### 4.2. Покрытие (derived)

`draft`, `deferred`, `in_review`, `accepted`, `delivered` отдаются как хранятся:
приёмка и доставка — решения, из задач и отметок они не выводятся. При хранимом
`ready` или `in_progress`:

- `ready_for_review` — все реализующие задачи закрыты, хотя бы одна `done`, все
  действующие критерии met;
- `in_progress` — есть задача `done`, в работе или на проверке;
- `ready` — иначе.

Покрытие считается при чтении и нигде не хранится.

## 5. Граф зависимостей — общая модель

COD-DOC поддерживает **два вида рёбер**:

### 5.1 Task → Task (`dependency.kind=blocks`)

Основной граф, как в Restate. Используется для Progress Overview, Next Batch, critical path.

### 5.2 Story → X (`story_link`)

- `implemented_by` → Task
- `specified_in`  → Document (module-spec / section)
- `owned_by`      → Module
- `relates_to`    → Story
- `blocked_by`    → Story

Остальные связи истории пишет `relate` в граф RFC 39: `derived_from` → Document /
Section — раздел видения, из которого история выведена (COR-006),
`designed_in` → узел макета `.pen`, от истории или критерия (COR-009),
`depends_on` и `splits_into` → Story.

Позволяет строить «двойной граф»: история → задачи → модули.

## 6. Запросы к графу

Живые команды (ADO-221, 2026-09-26; группы `graph` в CLI нет):

```bash
cod-doc plan forward AUTH-025 -p <slug>
  # -> все задачи, которые нужно сделать ДО AUTH-025

cod-doc plan reverse AUTH-020 -p <slug>
  # -> что разблокируется, когда AUTH-020 станет done

cod-doc plan critical-path M1-auth-module -p <slug>
  # -> самая длинная цепочка блокеров

cod-doc story coverage US-014 -p <slug>
  # -> история + покрытие задачами и acceptance
```

MCP-зеркала: `plan_forward_chain`, `plan_reverse_chain`, `plan_critical_path`,
`story_coverage`.

*(planned)* `cod-doc graph story US-014` (дерево истории с цепочками blocks) и
`cod-doc graph module M10-agencies` (истории и задачи модуля).

## 7. SQL-основа

Прямое отражение БД:

```sql
-- Forward dependency chain
WITH RECURSIVE chain(row_id, depth) AS (
  SELECT row_id, 0 FROM task WHERE task_id = :start
  UNION ALL
  SELECT d.to_task_id, chain.depth + 1
  FROM dependency d
  JOIN chain ON chain.row_id = d.from_task_id
)
SELECT t.task_id, t.title, t.status, chain.depth
FROM chain
JOIN task t ON t.row_id = chain.row_id
ORDER BY chain.depth;
```

Аналогично reverse-chain / critical path (longest path DAG).

## 8. Visualization

- **Mermaid** — для проекций в markdown (план, story).
- **DOT (Graphviz)** — для внешних инструментов.
- **JSON** — для веб-UI / других клиентов.

Пример Mermaid для story:

```mermaid
graph TD
  US_014[[US-014: Invite link onboarding]]
  AGN_012((AGN-012 feature))
  AGN_013((AGN-013 feature))
  AGN_050{{AGN-050 test}}

  US_014 -->|implemented_by| AGN_012
  US_014 -->|implemented_by| AGN_013
  AGN_012 --> AGN_013
  AGN_013 --> AGN_050
```

## 9. Story-driven планирование

*(planned, не реализовано — ADO-221)* Сервис `PlanService.propose_tasks_for_story(story_id)`:

- Смотрит acceptance criteria.
- Предлагает LLM-сгенерированные draft-задачи (`type=feature|test`) с привязкой к модулю/плану.
- Автор/агент принимает — задачи создаются пакетно (сегодня это MCP
  `task_create_many`; `TaskService.bulk_create` нет).

Это не «магия» — это оркестратор, который использует уже существующие сервисы. Но это заменяет ручной процесс «прочитал US, придумал 5 задач, вписал в план».

## 10. Traceability-отчёт

*(planned, группы `report` нет)* `cod-doc report traceability`; частично
покрытие даёт `cod-doc story coverage` / MCP `story_coverage`:

- Список stories со статусом покрытия.
- Список модулей с количеством stories/tasks.
- Недоставленные acceptance criteria.
- Stories, потерявшие связи (`implemented_by` задача удалена).

## 11. Интеграция с другими capability

- **Task creation**: при создании задачи можно сразу указать `--story US-014`.
- **Doc evolution**: при rename story — все input-ссылки обновляются.
- **Context retrieval**: L1 ответа по модулю включает ≤ 3 stories; L2 — их acceptance criteria.
- **Plan management**: Next Batch внутри плана можно фильтровать по `--story US-014`.

## 12. Что не делаем

- Не превращаем story в тикет Plane/Jira — это задача `plane-sync` интеграции, отдельный capability (вне пакета).
- Не считаем «story points» — приоритезация только через `priority` (крит/хай/мед/лоу).
- Не генерируем story автоматически — слишком рискованно; продуктная валидация остаётся человеческой.
