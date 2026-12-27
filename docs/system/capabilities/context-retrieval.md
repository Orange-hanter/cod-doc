---
type: capability
scope: context-retrieval
status: draft
source_of_truth: true
owner: cod-doc core
created: 2026-04-19
last_updated: 2026-09-26
related_docs:
  - ../ARCHITECTURE.md
  - ../DATA_MODEL.md
---

# Capability — Concentrated Context Retrieval

> Получение «минимально достаточного» контекста проекта по запросу. Замена ручному «прочитай весь Docs/obsidian/Modules/…».

## 0. As implemented (2026-09-27)

MCP `context_get` с depth `L0|L1|L2|L3`. Невалидный depth → `ValueError`.
L3 semantic — fail-open: нет эмбеддера → `related.semantic=[]`.
`hints.open_questions` (L1+) — до 3 открытых вопросов из сущности `open_question`
(OQM-005): связанные с целью, затем `critical`/`high` по проекту; запись —
`{question_id, title, status, priority, relation}`. На L0 — `[]`.
Пакет истории (COR-003, RFC 43 §3.3): `core.criteria[].scenarios` — сценарии с
ребром `verifies` на критерий, `related.scenarios` — на саму историю; у каждого
`{scenario_id, title, kind, status, evidence}`. `retired` не отдаются,
`evidence` — `null` до COR-024. При малом бюджете сначала идёт текст критериев.
`related.tasks` истории (COR-004) — задачи `implemented_by` (граф и прежний
`story_link`) и баги `fixes` на её сценарии: `status`, `type`, `priority`, открытые
первыми, затем приоритет и `task_id`. `blocked_by` открытой задачи (COR-053) —
незакрытые задачи, которых она ждёт: `{task_id, status}`. `related.questions` —
открытые и решённые вопросы `about`/`blocks` на историю, её критерии и задачи, а также
`addressed_by` на задачи (задача выполняет ответ);
решённые идут с `resolution` (до 600 символов) и `resolved_by_adr`, сначала те, что
стоят на самой истории и критериях. `why` —
`task:implemented_by`, `task:fixes`, `question:about:task:<id>`; у вопроса с
несколькими связями — ближняя цель. `hints.open_questions` истории — только её
вопросы, без срочных по проекту.
Связи истории, вопроса и ADR (COR-045) ограничены только бюджетом: урезанный слот
назван в `meta.related_total` с общим числом связей, `meta.truncated` — `true`.
Короткие слоты заполняются первыми, задачи идут открытыми вперёд; у задач в пакете
вопроса и ADR тоже есть `status`, `type` и `priority`.
L2 истории (COR-005) — след её задач, всех, а не только вошедших в бюджет:
`related.adrs` (`adr:via_task:<id>`, со `status`), `related.commits`
(`commit:<id>`) и документы задач в `related.documents` (`doc:via_task:<id>`, тело —
`task_doc_get`). Коммиты берутся из `task.completed_commit` и `commit_link`;
сокращённый и полный sha одного коммита — одна запись, `task_ids` называет все его
задачи. Отдаются 20 последних, общее число — в `meta.related_total.commits`. Ключа
`commits` на L1 нет. `related.vision` (COR-006, только L2) — разделы и документы, из
которых история выведена (связь `derived_from`), с `excerpt` до 600 символов и
`why` = `vision:derived_from`; на L1 та же связь стоит в `related.documents` без
выдержки. Не влез L2 целиком — `meta.effective_depth` = `L1`.
Тексты открытых задач (COR-053) добавляются на L2 последними и по одной задаче:
`description` и `acceptance` в записи `related.tasks`. `texts_truncated: true` — текст
урезан или не вошёл, полный отдаёт `task_get`; `null` при `false` — поле у задачи пустое.
Тексты не вытесняют ADR, коммиты и видение и не меняют `meta.effective_depth`.
`related.design` (COR-008) — связи истории, вопроса и ADR с узлом макета:
`design:<файл .pen>#<id узла>`; в `related.code` остаются код и url. У истории
(COR-009) это её макеты, `why` = `design:designed_in`, и макеты её критериев,
`design:designed_in:criterion:<ref>`; `note` связи говорит, что нарисовано.
`relate` отвергает макет, файла которого нет в рабочей копии проекта (COR-013);
без рабочей копии пишет без проверки, как `code:`.
CLI — `cod-doc ctx get <вид> <id>` (COR-005), тот же пакет, что у MCP.

## 1. Зачем

Агент, начинающий сессию, в Restate тратит огромный бюджет на чтение больших файлов (`Architecture.md` 17K, `SYSTEM_OVERVIEW.md` 73K). Это известная боль (см. `AGENT_START.md`, Snowball Protocol). COD-DOC решает её **структурно**:

- Документ в БД — это набор секций, каждая с anchor, title, body и контекстом (tags, links, story-связи).
- Запрос на контекст возвращает JSON + цитатные фрагменты, подобранные под заданный token budget.
- Нет «прочитать всё и выкинуть 90%».

Идейная близость: Restate `MASTER.md` `context_depth: L0/L1/L2` формализован в сервисе.

## 2. Depth-уровни

| Level | Что включено | Когда |
|-------|--------------|-------|
| `L0` | MASTER + явный target документ (metadata only) | Старт сессии, высокоуровневый обзор |
| `L1` | L0 + body target + прямые связи (module spec, открытый task-plan, ≤ 3 open questions, ≤ 3 user stories) | Работа внутри одного модуля |
| `L2` | L1 + `depends_on`-цепочки, cross-module dependencies, соседние стандарты | Глубокая работа с границами |
| `L3` | L2 + semantic-search top-k по всему корпусу | Только по явному запросу; дорогой |

> L3 fail-open: если эмбеддер не настроен или недоступен, `related.semantic`
> приходит пустым, а не роняет ответ. Проверка — `cod-doc embed status`
> (резолв без сети) и `cod-doc embed probe` (живой вызов); провайдер
> эмбеддингов настраивается независимо от LLM, см. HANDBOOK §10.4.

## 3. Контракт `context.get`

```json
{
  "target": {
    "kind": "module" | "document" | "task" | "story" | "plan",
    "id":   "M1-auth" | "modules/M1-auth/overview" | "AUTH-025" | "US-014" | "M1-auth-module"
  },
  "depth": "L0" | "L1" | "L2" | "L3",
  "token_budget": 8000,
  "formats": ["json", "markdown"]
}
```

Ответ:

```json
{
  "target_summary": { "title": "...", "status": "...", "owner": "..." },
  "core": {
    "master_excerpt": "...",
    "target_body": "...",
    "sections": [{ "anchor": "data-model", "heading": "...", "excerpt": "..." }]
  },
  "related": {
    "documents": [{ "doc_key": "...", "title": "...", "why": "spec" }],
    "tasks":     [{ "task_id": "AUTH-025", "status": "pending", "why": "open" }],
    "stories":   [{ "story_id": "US-014", "why": "linked" }],
    "dependencies": [...]
  },
  "hints": {
    "next_best_reads": ["..."],
    "open_questions": [{ "question_id": "Q-021", "title": "...", "status": "open",
                         "priority": "high", "relation": "about" }]
  },
  "meta": {
    "depth": "L1",
    "tokens_used": 6412,
    "truncated": false,
    "generated_at": "2026-04-19T..."
  }
}
```

## 4. Алгоритм сборки (L1)

1. Резолв target.
2. Pull target body + frontmatter.
3. Если target — `module` или `document`:
   - включить plan-progress: Progress Overview (из `plan_totals`), Next Batch (из `ready_tasks`).
   - включить открытые вопросы, связанные с документом или его секциями
     (`open_question_link`), в `hints.open_questions`.
   - включить ≤ 3 user stories, linked через `story_link`.
4. Если target — `task`:
   - include section body + верхние 2 задачи depends_on + 2 reverse-dependents.
5. Сборка ответа, compress-stages:
   - a. Полный body target-секций (не урезается).
   - b. Для связанных документов — `summary` field или первые 600 символов.
   - c. Если бюджет превышен — секции связанных сортируются по tag-match, убираются с хвоста.
6. Меткой `truncated: true` маркируется, если что-то обрезано.

## 5. Semantic search (L3)

Используется только по явному запросу.

- Embeddings хранятся per-section (OpenAI/Anthropic-compatible или local-BGE, выбор — в конфиге).
- Индекс обновляется асинхронно по событию `RevisionCommitted`.
- Запрос возвращает top-k секций (default k=5) с distances и excerpts.
- Векторный индекс — ChromaDB (`cfg.chroma_path`, `cod_doc/core/embeddings`);
  `sqlite-vss` / `pgvector` не реализованы (ARCHITECTURE §4.3). Эмбеддинги
  считает настроенный провайдер; без него L3 деградирует молча (§0).

Идея скопирована у Restate `tools/lightrag`, но без внешнего сервиса — встроенный индекс сохраняет целостность.

## 6. Поверхности

| Поверхность | Команда |
|-------------|---------|
| MCP | `context_get(project, target_kind, target_id, depth="L1", token_budget=8000)` — основной интерфейс для агентов |
| REST | `GET /api/v1/projects/{slug}/context?target_kind=…&target_id=…&depth=…&token_budget=…` |
| CLI | `cod-doc ctx get <вид> <id> -p <slug> [--depth L2] [--token-budget 8000] [--json]` — тот же пакет, что у MCP |

## 7. Результат, пригодный для LLM-prompt

*(planned, не реализовано — ADO-221)* Отдельная команда `cod-doc context prompt --target module:M1-auth --depth L1`:

- Возвращает готовый markdown, где секции помечены заголовками `# Target`, `# Related Docs`, `# Task Progress`.
- Формат стабильный → агент умеет парсить.

## 8. Кэширование

- Ответ `context.get` кэшируется по `(target, depth, content_hash)`. Cache invalidation — при появлении новой revision на любом included объекте.
- TTL можно отключить в конфиге (`cache.context.ttl`), в embedded-профиле кэш по умолчанию — on-disk sqlite KV.

## 9. Интеграция с Snowball Protocol (наследие cod-doc)

Текущий `MASTER.md.j2` из cod-doc описывает уровни L0-L2 декларативно. В новом дизайне:

- MASTER по-прежнему существует и рендерится из БД.
- Но его «context_depth» больше не нужно читать руками — агент зовёт `context.get(depth=...)`, и ответ уже соответствует декларативному протоколу.
- Поле `MASTER.meta.context_depth` остаётся — для совместимости и как отображение того, что сейчас загружено в последнюю сессию.

## 10. Пример использования агентом

Запрос: «добавить rate-limit на logout в M1 AUTH».

```
1. context.get(target=module:M1-auth, depth=L1)
   → target_body: overview; sections: api-specification, auth-lifecycle;
     related.tasks: 3 open (AUTH-022 open, AUTH-024 pending, AUTH-050 tests);
     related.stories: US-014.
2. task.create(plan=M1-auth-module, title="Implement: logout rate-limit",
               type=feature, depends_on=[AUTH-022])
3. doc.patch_section(doc=modules/M1-auth/overview, anchor=api-specification,
                     new_body=... rate-limit mention...)
```

Всё — без чтения 70K байт и без ручного выбора «что релевантно».

## 11. Гарантии

- Ответ не включает контент других проектов, если target не cross-project.
- Ответ не включает ссылок на приватные секции (`audience: [internal]`) если вызов — `mcp:<external-client>`.
- Size bound: если `truncated: true`, `meta.related_total` называет урезанные слоты `related` истории, вопроса и ADR с общим числом связей; агент может запросить их через `relations` или с большим бюджетом.
