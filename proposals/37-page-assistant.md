---
type: rfc
---

# 37 — Ассистент на странице: сессия с агентом, который собирает контекст, уточняет и разворачивает

> Категория: 🔵 Архитектура · Риск: средний · Зависимости: proposal 10
> (адаптеры LLM, `stream_chat`), proposal 12 (approvals), RFC 25 (роль
> куратора, `context_get`), RFC 28 (реестр `CURATOR_OPS`, бюджет и
> приватность LLM), RFC 29 §3.8 (роли reader/writer/admin)

## 1. Контекст

Запрос владельца (2026-10-25): на большинстве страниц — вопрос, документ,
задача, план, ADR, история — должна быть интерактивная сессия с агентом.
Человек задаёт вопрос по тому, что открыто; агент сам собирает недостающую
информацию из корпуса, переспрашивает то, чего в корпусе нет, и
разворачивает предмет: на странице вопроса — до полной карточки решения,
на странице документа — до недостающих разделов и деталей.

Сейчас каждая AI-кнопка веба — один запрос и один ответ без памяти:
модель видит то, что ей положил маршрут, не может дочитать соседний
документ и не может спросить. Встроенный оркестратор умеет многошаговый
цикл с тулами и `ask_human`, но он привязан к легаси-задачам YAML и к
тулам записи файлов и git, и в веб не выведен.

Порог RFC пройден по обоим условиям skill `rfc-authoring`: новые сущности
БД (`assist_session`, `assist_message`) и ≥ 5 задач.

## 2. Текущее состояние (проверено по коду 2026-10-25)

| Факт | Где | Следствие |
|---|---|---|
| Все вызовы LLM в `services/` — синхронный `openai.OpenAI(...)` на вызов, один `chat.completions.create`, без тулов | `services/ai_text.py:89,383`, `ai_generate.py:350-401`, `comment_service.py:268-300` | многошагового чтения в сервисах нет |
| `call_lite` выключает рассуждения, при 400 «Reasoning is mandatory» откатывается на `effort: minimal` | `ai_text.py:370-417` | лёгкий ярус уже работает на моделях Гермеса (PR #255) |
| Протокол `LLMAdapter.chat(messages, tools, …)`; `OpenAICompatAdapter` передаёт `tools` и `tool_choice="auto"` | `agent/adapters/base.py:118`, `openai_compat.py:58-80` | вызов тулов на уровне адаптера есть |
| Стриминг объявлен (`ChatChunk`, `supports_streaming`), реализован только в `MockAdapter` | `base.py:92,149`; `openai_compat.py:40`, `anthropic.py:48` — `streaming=False` | потокового ответа нет ни у одного боевого адаптера |
| Многошаговый цикл с тулами и `ask_human` — только `orchestrator._agent_loop` | `agent/orchestrator.py:466-625` | завязан на `core.project.Task` и тулы `write_file`/`git_commit`; для страниц не годится |
| Сущности «сессия / сообщение / диалог» нет; ближайшее — `agent_run` (`run_scope`) и `TraceCall` | `services/run_context.py:60`, `domain/entities.py:800` | историю разговора хранить негде |
| Веб — Jinja + HTMX; WebSocket `/ws/projects/{slug}` только сервер → клиент, шина в памяти, без повтора | `api/websocket.py:90`, `services/event_bus.py:1-20` | канал для шагов агента есть; SSE нет |
| AI-кнопки: `docs/suggest`, `docs/generate`, `docs/{key}/expand`, улучшение поля задачи, генерация историй и задач, `navigator/analyze`, применение комментариев — все одношаговые | `pages/docs.py:471,592,1321`, `fragments/tasks_fields.py:130`, `pages/stories.py:543,881`, `pages/navigator.py:104`, `pages/comments.py:168` | диалога нет нигде |
| На страницах вопроса, плана и ADR AI нет вовсе | `templates/web/project/question_show.html`, `pages/plans.py:60`, `pages/adr.py` | |
| `docs/{key}/expand` пишет секции сразу, с `author="ai:expand"` | `pages/docs.py:1369` | `actor_kind_for_author` относит этот префикс к `human`: правка модели в журнале выглядит как правка человека |
| `context_get` знает цели `document`/`task`/`plan`/`module`, глубина L0–L3, бюджет токенов | `services/context_service.py:836-862,935` | нет `question`, `adr`, `story` |
| `search_service.search` — FTS5/bm25 по task/doc/story/adr/finding/question | `search_service.py:691` | поиск для агента готов |
| `approval_service.request_doc_patch` + `resolve`: отпечаток, проверка устаревания по `base_revision_id`, исполнение в транзакции решения | `approval_service.py:291-349,410-510` | путь «модель предлагает, человек применяет» уже есть |
| `CURATOR_OPS` — три операции: `link_retarget`, `doc_set_node`, `question_link_retarget` | `curator_ops.py:188-192` | правку текста секции или вопроса через approval провести нельзя; RFC 28 §3.6 планирует `section_patch`, `section_add`, `question_create`, `question_link`, `task_create` |
| Вопрос: `context`, `options[]` (`position`, `title`, `body`, `chosen`), ссылки на document/section/task/adr/story/scenario/finding/code/url | `domain/entities.py:718-770` | у вопроса есть все поля, куда разворачивать |
| Комментарии — только к документам и секциям, без ревизий | `comment_service.py:5,44-55` | |
| `request_identity.check_write` требует writer+ и свой `author`; `READER_TOOLS` — allowlist чтения для reader | `services/request_identity.py:177-192`, `mcp/access_policy.py:23-99` | роли для сессии готовы |
| Ни в одном RFC 01–36 нет чата или ассистента в странице | `proposals/*.md` (grep «чат/chat/ассистент/диалог») | пересечения нет; RFC 10 §stream_chat реализован частично |

## 3. Предложение

### 3.1. Модель: сессия привязана к предмету

Сессия всегда открыта **на предмете** — вопросе, документе, секции,
задаче, плане, ADR, истории, находке — или на проекте целиком (страница
поиска). Предмет определяет **линзу**: какой контекст собрать до первого
вызова модели, какие пробелы проверить, какие правки агенту разрешено
предлагать.

Цикл одного хода:

1. **Сбор** — детерминированный пакет контекста линзы (§3.3) плюс
   карточка пробелов (§3.4). Модель ещё не вызвана.
2. **Чтение** — агент добирает недостающее read-тулами (§3.5), не больше
   `assist.max_steps` (по умолчанию 8) вызовов на ход.
3. **Уточнение** — если ответа нет в корпусе, агент задаёт вопросы
   человеку: не больше трёх за ход, у каждого — варианты быстрого ответа и
   «почему спрашиваю». Не может ждать — продолжает и выписывает
   допущения отдельным блоком.
4. **Разворот** — ответ в markdown со ссылками на прочитанное и пакет
   **предложений**: типизированные операции с diff (§3.6).
5. **Применение** — человек применяет предложения по одному или пакетом.
   Агент сам ничего не пишет.

Сессия не исполнитель. Код она не правит, задачи в работу не берёт,
статусы не двигает: это граница ADR-014 и RFC 27 (роль `doc-curator` на
профиле `agent`).

### 3.2. Данные

Миграция `0054_assist_session`:

```sql
CREATE TABLE assist_session (
  id            INTEGER PRIMARY KEY,
  project_id    INTEGER NOT NULL REFERENCES project(id),
  session_id    TEXT    NOT NULL,           -- AS-NNN, max+1 в проекте
  target_kind   TEXT    NOT NULL,           -- question|document|section|task|plan|adr|story|finding|project
  target_ref    TEXT    NOT NULL,           -- Q-021, doc_key, doc_key#anchor, ADO-070, …; '' для project
  lens          TEXT    NOT NULL,           -- имя линзы из реестра §3.3
  status        TEXT    NOT NULL,           -- open|closed|abandoned
  author        TEXT    NOT NULL,           -- кто открыл: human:dakh
  title         TEXT    NOT NULL,           -- первая реплика, обрезанная до 120 символов
  summary       TEXT,                       -- итог при закрытии (§3.7)
  tokens_in     INTEGER NOT NULL DEFAULT 0,
  tokens_out    INTEGER NOT NULL DEFAULT 0,
  created_at    TEXT    NOT NULL,
  updated_at    TEXT    NOT NULL,
  UNIQUE (project_id, session_id)
);

CREATE TABLE assist_message (
  id            INTEGER PRIMARY KEY,
  session_id    INTEGER NOT NULL REFERENCES assist_session(id) ON DELETE CASCADE,
  seq           INTEGER NOT NULL,           -- append-счётчик, адрес реплики
  role          TEXT    NOT NULL,           -- user|agent|tool
  kind          TEXT    NOT NULL,           -- text|clarify|evidence|proposal|step|error
  body          TEXT    NOT NULL,           -- markdown реплики
  payload_json  TEXT,                       -- clarify: [{ask, why, options[]}]; evidence: [{kind, ref, tokens}];
                                            -- proposal: {approval_id}; step: {tool, args, result_tokens}
  model         TEXT,
  tokens_in     INTEGER, tokens_out INTEGER,
  created_at    TEXT    NOT NULL,
  UNIQUE (session_id, seq)
);
```

- `seq` — адрес, а не порядок отображения: append-счётчик, как позиция
  критерия истории (§«Порядок — ранг» в CLAUDE.md). Ранг не нужен —
  реплики не переставляют.
- Расход пишется и в `agent_run` через `run_scope(kind="assist")`: одна
  запись на ход, `llm_calls`/`tokens_in`/`tokens_out` как у
  `curator_sweep`.
- Сессия — не содержимое проекта: ревизий у реплик нет. Ревизии и
  activity-события пишут только применённые предложения — через
  сервисы-владельцы. Сама сессия эмитит `assist.opened` /
  `assist.closed` через `activity_service.emit_for_write` (ADO-040).
- В FTS индексируется только `summary` закрытых сессий (вид `assist`):
  итог разговора находится поиском, сырой транскрипт — нет.

### 3.3. Линзы

Реестр `services/assist_service/lenses.py`: `Lens(name, target_kind,
context, gaps, ops, prompt)`. Линза — данные плюс функция сборки
контекста, не отдельный агент.

| Линза | Страница | Пакет контекста до вызова модели | Что разворачивает | Разрешённые операции |
|---|---|---|---|---|
| `question` | `/p/{slug}/questions/{qid}` | вопрос, варианты, разрешённые ссылки (`question_verify` + `code_excerpt`), связанные ADR и задачи, FTS по `title + question` (top 8) | `context` (предыстория, ограничения с цитатами), недостающие варианты, плюсы/минусы и цена каждого, что неизвестно и у кого спросить, кандидаты в ADR | `question_update`, `question_option_add`, `question_option_update`, `question_link`, `adr_create(status=proposed)` |
| `document` | `/p/{slug}/docs/{key}` | `context_get(document, L1)` + `doc_node_health` раздела + `doc_type_guides` для типа документа + открытые вопросы и findings на документ | недостающие по типу документа разделы, тонкие разделы, утверждения без ссылок, противоречия с соседями | `section_patch`, `section_add`, `question_create` |
| `section` | секция документа (кнопка у заголовка) | секция + соседние секции + входящие и исходящие ссылки + `link_suggest_for_section` | детали секции, примеры, ссылки на код (`path#symbol`) | `section_patch`, `question_create` |
| `task` | `/p/{slug}/tasks/{id}` | задача, acceptance, `task_doc`, блокеры, `addresses`-вопросы, секция плана, `context_get(task, L2)` | acceptance-критерии, что не определено, зависимости | `task_update(description\|acceptance)`, `task_add_dependency`, `question_create` |
| `plan` | `/p/{slug}/plans/{id}` | секции, `plan_progress`, `plan_critical_path`, `plan_ready`, родительский RFC (`plan.parent_doc_id`, RFC 30) | дыры в декомпозиции, задачи без acceptance, рёбра, которых не хватает | `task_create`, `task_add_dependency`, `question_create` |
| `adr` | `/p/{slug}/adr/{id}` | ADR, `adr_graph` на глубину 1, связанные задачи и вопросы, секции со ссылками на ADR | альтернативы, последствия, критерии пересмотра | `adr_update` (поля `proposed`-ADR), `adr_relate`, `question_create` |
| `story` | `/p/{slug}/stories/{id}` | история, критерии, `story_coverage`, сценарии | критерии приёмки, сценарии | `story_add_criterion`, `scenario_create`, `question_create` |
| `finding` | `/p/{slug}/proposals`, карточка находки | находка, предмет находки, история `times_seen` | причина и вариант починки | `question_create`, `task_create` |
| `project` | `/p/{slug}/search` | MASTER L0, `curator_next` (top 5), FTS по реплике | ответ по корпусу со ссылками | `question_create` |

Каждая операция линзы обязана быть в реестре `CURATOR_OPS` (§3.6); линза,
ссылающаяся на незарегистрированную операцию, роняет тест реестра.

### 3.4. Карточка пробелов: «собрать всё необходимое» детерминированно

«Агент собирает всю нужную информацию» сводится к двум вещам, и первая
от модели не зависит: **список того, чего у предмета не хватает**,
считается правилами до вызова модели и передаётся ей как задание хода.
Модель отвечает за вторую — найти недостающее в корпусе или спросить.

Правила `gaps` на линзу (примеры, пороги калибруются замером на живом
корпусе, как у `doc_node_health`):

| Линза | Пробел |
|---|---|
| `question` | `context` пуст или короче 200 символов; меньше двух вариантов; вариант без `body`; нет ни одной ссылки `about`; нет `owner`; есть битые ссылки; открыт дольше 30 дней без правок; есть принятый ADR, на который ссылается FTS-кандидат, но не сам вопрос |
| `document` | раздел, обязательный для типа (`doc_type_guides`), отсутствует; секция короче порога; утверждение-число без ссылки; открытые findings на документ; `drift != clean` |
| `task` | нет acceptance; acceptance без проверяемого критерия; `addresses`-вопрос закрыт, а задача открыта |

Карточка показывается человеку над полем ввода до первой реплики
(«Не хватает: варианта B, владельца, ссылки на код») — кнопка «Разобрать»
открывает сессию с репликой по умолчанию «закрой эти пробелы». Пустая
карточка — нормальное состояние: сессия всё равно доступна для вопроса.

### 3.5. Цикл чтения

Сервис `assist_service.turn(session, project_id, assist_session_id,
user_text, *, cfg) -> TurnResult` исполняет ход:

```python
@dataclass(frozen=True)
class TurnResult:
    messages: list[AssistMessage]      # step…, затем clarify | text, затем proposal…
    proposals: list[str]               # approval_id
    tokens_in: int
    tokens_out: int
    stopped: Literal["answered", "clarify", "max_steps", "budget", "error"]
```

- Тулы чтения вызываются **в процессе**, напрямую в сервисы, не через
  MCP: `context_get`, `ctx_search`, `doc_section_get`, `question_get`,
  `adr_get`, `task_get`, `story_get`, `structure_context`,
  `code_excerpt`. Набор — подмножество `READER_TOOLS`; тест сверяет, что
  каждый тул сессии там есть (иначе reader через сессию увидел бы то, что
  ему не выдано через MCP).
- Два служебных тула не читают корпус: `ask_user(items[])` завершает ход
  со `stopped="clarify"`; `propose(op, args, rationale)` кладёт
  предложение (§3.6) и продолжает ход.
- Модель — `cfg.model` для ответа, `lite_model` для ходов, где агент
  только отбирает, что читать (тот же двухъярусный подход, что RFC 28
  §3.9). Вызов — `LLMAdapter.chat(messages, tools)`; модель без вызова
  тулов (проверка по `model_catalog`) получает JSON-протокол
  `{"action": "read"|"ask"|"propose"|"answer", …}` с валидацией по схеме,
  как `curator_proposers._choose`.
- История в промпт идёт не целиком: последние `assist.history_turns` (6)
  реплик плюс пакет линзы плюс выжимка прочитанного; сырые результаты
  тулов прошлых ходов заменяются строкой `evidence` (ссылка + размер).
- Каждый вызов тула — реплика `role=tool, kind=step` и событие шины
  `assist.step` (§3.8).

Легаси `orchestrator._agent_loop` не переиспользуется: он несёт тулы
записи и модель задач YAML. Общий — только адаптер.

### 3.6. Предложения: approval, а не прямая запись

Агент пишет только предложения. Предложение — approval `doc_patch` с
`requested_by="agent:assist"` и `payload.session_id`, той же формы, что у
куратора (RFC 28 §3.6): `op`, `args`, `diff`, `rationale`,
`base_revision_id`, отпечаток. Отсюда бесплатно:

- проверка устаревания: человек поправил вопрос, пока агент думал, —
  предложение уходит в `expired(stale_base)`, а не затирает правку;
- дедупликация по отпечатку и подавление отклонённого на 30 дней;
- аудит: решение пишет `resolved_by=human:<кто>`, правка — ревизию и
  событие от сервиса-владельца с `author="agent:assist"`.

Чего не хватает — операций. Секция расширяет `CURATOR_OPS` теми, что RFC
28 §3.6 уже назвал (`section_patch`, `section_add`, `question_create`,
`question_link`, `task_create`), и добавляет `question_update`,
`question_option_add`, `question_option_update`,
`task_update`, `story_add_criterion`, `adr_update`, `adr_relate`. Каждая
— `CuratorOp(head, apply)` поверх существующей сервисной функции; новой
логики записи нет. Отдельной операции «добавить ссылку» нет и не
будет: ссылки документа выводятся парсером из тела секции, поэтому
предложить ссылку — это `section_patch`. Какой RFC добавит операцию первым — тот и добавляет,
второй переиспользует.

В вебе предложение рендерится в ленте сессии карточкой с diff и кнопками
«Применить» / «Отклонить» / «Править» (открывает diff в форме). Применить
— `approval_service.resolve(decision="approve", resolved_by=<человек>)`.
Те же предложения видны на странице «Предложения» с фильтром по
источнику. Потолок `assist.max_pending` (по умолчанию 10) на сессию: на
потолке агент отвечает текстом и не создаёт новых.

Применять может writer+; reader видит предложения и ответы, но кнопки
применения у него нет (`request_identity.check_write`).

### 3.7. Итог сессии

Закрытие сессии (кнопка или 24 ч без реплик) просит у `lite_model`
`summary` — три–пять строк: что спросили, что нашли, что применили,
что осталось открытым. Итог:

- пишется в `assist_session.summary` и в FTS;
- показывается на странице предмета блоком «Сессии» (последние 5);
- для линзы `question` — если человек отметил «добавить в контекст»,
  уходит предложением `question_update(context += …)`, а не тихо.

Неприменённые предложения закрытой сессии остаются `pending` до TTL
approval (48 ч) и истекают штатно.

### 3.8. Транспорт и веб

V1 — без потокового вывода токенов: у боевых адаптеров `streaming=False`.

- `POST /p/{slug}/assist` — открыть сессию (`target_kind`, `target_ref`),
  ответ — HTMX-фрагмент панели.
- `POST /p/{slug}/assist/{sid}/turn` — реплика; ход исполняется фоновой
  задачей, ответ сразу — фрагмент «агент думает» с id хода.
- Шаги приходят по существующему `/ws/projects/{slug}` событиями
  `assist.step` / `assist.turn_done` (`{session_id, seq, kind, summary}`);
  на `assist.turn_done` панель запрашивает `GET …/assist/{sid}/messages?after=<seq>`.
  Без WebSocket (шина в памяти, переподключение теряет события) панель
  опрашивает тот же GET раз в 2 с — источник истины всегда БД, не шина.
- Панель — правая колонка на страницах из §3.3, свёрнута по умолчанию,
  над полем ввода — карточка пробелов. Уточняющие вопросы — кнопки
  быстрых ответов плюс поле «свой ответ». Блок «Прочитано» сворачивает
  `evidence` со ссылками на источники.
- Прогрессивное улучшение (`web-frontend.md` §non-goals «не SPA»): без JS
  форма реплики работает обычным POST с редиректом на страницу сессии
  `/p/{slug}/assist/{sid}`.

Потоковый вывод (`stream_chat` в `OpenAICompatAdapter` + SSE) — V2,
отдельной задачей после замера: ход из 3–5 вызовов тулов на моделях
Гермеса и есть основная задержка, токены ответа — меньшая её часть.

### 3.9. Поверхности

Правило четырёх поверхностей — сервис `assist_service` выставлен и в CLI,
и в MCP; паритет стережёт `_surface_parity` (новый
`test_assist_mutation_surface_parity.py`).

| Действие | CLI | MCP | Веб |
|---|---|---|---|
| Открыть | `cod-doc ask <kind>:<ref> "реплика" -p <slug>` | `assist_open(project, target_kind, target_ref, text)` | панель на странице |
| Реплика | `cod-doc ask --session AS-012 "…"`; без реплики — интерактивный режим (REPL, `ask_user` — prompt с вариантами) | `assist_turn(project, session_id, text)` | поле ввода |
| Карточка пробелов | `cod-doc ask gaps <kind>:<ref>` | `assist_gaps(project, target_kind, target_ref)` | над полем |
| История | `cod-doc ask show AS-012` / `list [--target …]` | `assist_get` / `assist_list` | блок «Сессии» |
| Закрыть | `cod-doc ask close AS-012` | `assist_close` | кнопка |
| Применить предложение | `cod-doc approval approve <id>` (есть) | `approval_resolve` (есть) | кнопка в ленте |

MCP-тулы — на профилях `standard`/`full`; на `agent` — только
`assist_gaps` (детерминированный, без LLM-расхода): внешнему агенту
полезна карточка пробелов, а вложенный LLM-вызов внутри его собственного
цикла — двойная оплата. `assist_gaps`, `assist_get`, `assist_list` — в
`READER_TOOLS`; `assist_open`/`assist_turn` — нет (расходуют бюджет, §3.10).

### 3.10. Бюджет, приватность, доступ

- **Бюджет** — `assist.budget.tokens_per_turn` (по умолчанию 60k) и
  `assist.budget.tokens_per_day` на проект (400k), учёт — `agent_run` с
  `kind="assist"`. Отдельно от бюджета куратора RFC 28: ручная сессия не
  должна съедать ночной обход и наоборот. Исчерпан — ход завершается
  `stopped="budget"`, карточка пробелов продолжает работать.
- **Приватность** — тот же `.cod-doc/llm-ignore` и маскировка секретов,
  что RFC 28 §3.9; `code_excerpt` для файла из списка отдаёт отказ, а не
  фрагмент. Проект с `assist.llm: off` показывает только карточку пробелов.
- **Доступ** — открыть сессию и сделать ход может writer+ (ход стоит
  денег владельца узла); reader — только читать сессии и карточку. Сессия
  видна всем участникам проекта: транскрипт — рабочий материал проекта,
  а не личный чат.
- **Автор** — `agent:assist` для предложений и `assist.*`-событий,
  `actor_kind_for_author` выводит `agent` без правок. Под токеном RFC 29
  автор применения — владелец токена, как сейчас.

### 3.11. Попутная починка: `ai:expand` пишется как человек

`pages/docs.py:1369` пишет секции от `author="ai:expand"`, а
`actor_kind_for_author` относит неизвестный префикс к `human`. Это
отдельная задача, не ждущая RFC: автор → `agent:expand`, плюс
регрессионный тест на `actor_kind` записи. Кнопка «Развернуть документ»
после фазы C становится входом в сессию линзы `document` с предложениями
вместо прямой записи.

## 4. Фазы

| Фаза | Содержание | Выход |
|---|---|---|
| A. Ядро | миграция 0054; `assist_service` (`open`, `turn`, `close`, `get`, `list`, `gaps`); реестр линз с `question` и `document`; `context_get` для целей `question`/`adr`/`story`; цикл чтения с JSON-фолбэком; бюджет и приватность; CLI `cod-doc ask`; MCP `assist_*` | сессия по вопросу из терминала, предложений ещё нет |
| B. Предложения | операции §3.6 в `CURATOR_OPS`; `propose` → `request_doc_patch`; применение из CLI | правка вопроса и секции через approval |
| C. Веб | панель на страницах вопроса и документа, карточка пробелов, WS-шаги с опросом, карточки предложений, блок «Сессии»; `docs/{key}/expand` → сессия | сценарий владельца целиком в браузере |
| D. Остальные линзы | `section`, `task`, `plan`, `adr`, `story`, `finding`, `project` | панель на всех страницах §3.3 |
| E. Поток (V2) | `stream_chat` в `OpenAICompatAdapter`, SSE-маршрут хода | только после замера задержек фаз A–C |

## 5. Миграция / обратная совместимость

- Две новые таблицы, существующие не трогаются; `batch_alter_table` не
  нужен (правило про `document` в CLAUDE.md не задето).
- RFC 29: таблицы `local` — не реплицируются. Сессии живут на узле, где их
  открыли (на Гермесе — общий узел, видят все участники); реплицируются
  только последствия — правки через сервисы-владельцы. Причина: журнал
  синхронизации для реплик-ноутбуков не должен везти транскрипты.
- Существующие одношаговые AI-кнопки остаются до фазы C; `expand` меняет
  поведение (предложения вместо записи) — заметка в release notes.
- `agent_report` не меняется: он task-scoped и про coding-агента.

## 6. Риски и что не делаем

**Риски.**

- *Модель Гермеса не вызывает тулы надёжно* (`glm-5.3-flash`,
  `minimax-m3.1-flash`, обязательные рассуждения). Смягчение —
  JSON-протокол с валидацией по схеме и потолок шагов; замер на 20
  вопросах живого корпуса до фазы C.
- *Агент выдумывает факты в развороте.* Требование промпта: каждое
  утверждение о корпусе — со ссылкой на `evidence` этого хода; ссылка на
  непрочитанный источник вырезается при рендере и помечается.
- *Шум предложений.* Потолок на сессию, отпечатки, подавление
  отклонённого — механика approval, а не новая.
- *Стоимость.* Ход — до `max_steps + 1` вызовов; суточный лимит и
  writer-only на ходы.

**Не делаем.**

- Агент не пишет в БД мимо approval и не правит код — ни в одной линзе.
- Не чат-бот без предмета: даже `project` — линза с пакетом контекста и
  единственной операцией `question_create`.
- Не берёт задачи в работу, не двигает статусы, не зовёт
  `task_checkout`/`task_complete` (граница ADR-014).
- Нет памяти между сессиями помимо `summary` и применённых правок; нет
  персонализации под пользователя.
- Нет совместной сессии в реальном времени (двое печатают в одну ленту) —
  сессия последовательна, второй участник видит её после хода.
- Нет потокового вывода в V1 и нет SSE до фазы E.
- Не заменяет куратора RFC 28: тот работает в фоне по событиям, сессия —
  по запросу человека на одном предмете. Общие у них только операции и
  approval.
- Не переиспользует и не чинит легаси-оркестратор.

## 7. Открытые вопросы

| # | Вопрос | Варианты |
|---|---|---|
| Q1 | Сколько жить транскрипту | бессрочно / TTL 90 дней с сохранением `summary` / удалять при закрытии |
| Q2 | Ход для reader | запрещён (как в §3.10) / разрешён в пределах отдельной суточной квоты на участника |
| Q3 | Где панель на узких экранах | нижний лист / отдельная страница сессии |
| Q4 | Выносить ли линзы в скиллы `cod_doc/skills/` | промпт линзы в коде / промпт линзы — SKILL.md, правка поведения без релиза (CLAUDE.md: «новое поведение агента → скилл») |

## 8. Оценка

| Фаза | Задач | Недель |
|---|---|---|
| A | 6 | 1 |
| B | 3 | 0,5 |
| C | 4 | 1 |
| D | 4 | 1 |
| E | 2 | 0,5 |
| Итого | 19 | ~4 (V1 = A–D, ~3,5) |

План — `assist-2026-11`, префикс задач `ASI`, по секции на фазу; после
принятия — skill `plan-to-tasks`. Плюс одна задача вне плана — §3.11.

## 9. Архитектура: расширение RFC 37 (ревизия 2026-11-28)

Раздел заменяет §3.2, §3.6 (в части автора правки), §3.9, §3.10, §4, §7 и §8
RFC 37 и дополняет §3.3–§3.5, §3.8. Причины ревизии:

1. Макет 08 (2026-11-26) вводит три режима, вызов `⌘J` с любого экрана, две
   новые линзы (очередь куратора, ревизия/дифф), чипы контекста и модель прав
   «read по умолчанию, draft по приглашению». RFC 37 этого не описывает.
2. Код ушёл вперёд: миграции `0054`–`0058` заняты, появились роль `responder`,
   веб-логин по OIDC, граф связей RFC 39, дизайн-система Ledger, палитра `⌘K`.
3. Слой приватности и суточный бюджет, на которые ссылается §3.10, в коде
   отсутствуют. Они проектируются здесь как общие модули
   (`llm_privacy`, `llm_spend`, `llm_gateway`) для ассистента и куратора RFC 28.
4. Ход получает собственную сущность `assist_turn`: без неё нечем обеспечить
   «один ход на сессию», отмену и восстановление после рестарта узла.
5. Автор применённой правки меняется: ревизия пишется от имени применившего,
   `agent:assist` остаётся автором предложения и событий `assist.*`.

Неизменным остаётся ядро RFC 37: сессия на предмете, детерминированная
карточка пробелов, чтение read-тулами в процессе, запись только через
approval и `CURATOR_OPS`, V1 без потокового вывода.

Происхождение текста: §9–§21 спроектированы моделью Fable 5.2 по брифу,
собранному из RFC 37, раздела 08 макета `design/cod-doc.pen`, фактов кода на
`main` @ 796aa672 и RFC 39; доступа к репозиторию у модели не было. Допущения
модели помечены `ASSUMPTION:`, результат их сверки с кодом — *Проверено:*;
места, где проект противоречил коду и исправлен при ревью, — *Поправка
ревью*.

## 10. Решения по расхождениям RFC ↔ макет

| Тема | RFC 37 | Макет 08 | Решение | Причина |
|---|---|---|---|---|
| Режимы | один цикл, поведение задаёт линза | три режима: обсудить / сгенерировать / проверить, выбор до отправки | Режим — атрибут **хода** (`assist_turn.mode`). Цикл один, режим ограничивает набор действий: `discuss` — чтение + `ask` + `answer`; `check` — то же + `remarks[]`, первым шагом детерминированные проверки; `generate` — + `propose`. | Макет новее и задаёт права («read-only» / «draft») через режим. Отдельные циклы на режим утроили бы код протокола; ограничение набора действий даёт ту же гарантию и проверяется одним тестом. |
| Вызов | панель на девяти страницах §3.3 | `⌘J` в любом месте, включая очередь куратора и дифф | `⌘J` глобально. Линза выводится из «текущего объекта» страницы (§16.3). Добавлены линзы `curator_item`, `revision`; `project` становится глобальной линзой любого экрана. | Макет новее; прецедент глобальной клавиши есть (`⌘K`, WUI-006). |
| Где живёт тред | отдельные `assist_session` / `assist_message`, класс `local` | «треды сохраняются в самом вопросе — их читают люди и другие агенты» | Таблицы отдельные (RFC), адресация по предмету (макет): у предмета не больше одной открытой сессии, общей для участников; вкладка «Тред» на странице предмета показывает сообщения всех его сессий; другим агентам тред доступен через `assist_get`/`assist_list` на профиле `agent`. | Поля вопроса — `authored`-данные с ревизиями; транскрипт в них раздул бы журнал синхронизации (§5 RFC 37). Требование макета — читаемость людьми и агентами — выполняется адресацией и поверхностями, а не местом хранения. |
| Права | ход — writer+, reader читает | у ассистента роль: read по умолчанию, draft выдаёт владелец проекта, событие в журнал | Два независимых условия: (а) уровень ассистента в проекте `assist_policy.access_level ∈ off/read/draft`, по умолчанию `read`, меняет admin проекта; (б) право человека на ход по роли (§15.1). `generate` требует `draft` и права человека применить хотя бы одну операцию линзы. | Источники говорят о разных субъектах: RFC — о человеке, макет — об ассистенте-акторе. Оба ограничения нужны: первое защищает корпус, второе — бюджет узла. |
| Строка автора | `agent:assist` | `assistant:hermes` | `agent:assist`. Имя узла — в payload события (`node: "hermes"`). В UI подпись «ассистент». | `actor_kind_for_author` относит неизвестный префикс к `human` — это тот же дефект, что у `ai:expand`. Канон автора — `<kind>:<id>` с известным `kind` (Appendix E). |
| Автор применённой правки | ревизия с `author="agent:assist"`, `resolved_by=human` | «ревизия всегда от их имени» (человека или агента с правом на объект) | Макет. `CuratorOp.apply` получает `author = resolved_by`; происхождение — в payload ревизии/события: `proposed_by: "agent:assist"`, `approval_id`, `session_id`. | Под токеном `check_write` требует собственного автора; человек может править дифф перед применением; ответственность за ревизию несёт применивший. |
| Чипы контекста / блок «Прочитано» | блок `evidence` после ответа | чипы прочитанного над тредом, любой снимается, приложить можно доступное роли | Обе сущности, с разным смыслом. **Чипы** — входной набор хода: предмет, пакет линзы, приложенное человеком; снятый чип исключается из пакета. **Evidence** — то, что прочитано в ходе, с ревизией на момент чтения; рендерится цитатами под ответом. | Чип управляет входом, цитата доказывает выход. Объединение лишило бы человека возможности убрать источник до хода. |
| Утверждение без источника | ссылка на непрочитанное вырезается и помечается | помечается «не подтверждено» и не попадает в ADR | Макет. Ответ — список блоков `{text, cites[]}`; блок без валидной цитаты рендерится с меткой «не подтверждено». В операциях `STRICT_CITE_OPS` (`adr_create`, `adr_update`, `question_answer`) неподтверждённые блоки исключаются из тела и перечисляются в карточке предложения. | Вырезание скрывает от человека, что модель это утверждала. Метка сохраняет текст и снимает с него статус факта. |
| Уточнения | до трёх вопросов за ход | «два варианта и один вопрос» | Один вопрос за ход, 2–4 варианта быстрого ответа (`assist.max_clarify = 1`). | Макет новее; один вопрос укладывается в панель 420 px без прокрутки. |
| Отключение | `assist.llm: off` оставляет карточку пробелов | исчезает целиком: ни кнопки, ни подсказки, ни фоновых вызовов | `access_level = off` — макет: панель, `⌘J`, карточка пробелов, блок «Сессии» не рендерятся, `assist_*` на CLI/MCP отвечают `AssistDisabledError`, фоновых вызовов нет. Случай RFC сохранён для другого состояния: LLM не настроен или бюджет исчерпан — панель есть, композер выключен с причиной, карточка пробелов работает. | «Выключено владельцем» и «временно нечем считать» — разные состояния; макет описывает первое, RFC фактически второе. |
| Узкий экран (Q3) | нижний лист или отдельная страница | тот же вид снизу, 100 % | Нижний лист на ширине < 900 px; отдельная страница `/p/{slug}/assist/{sid}` остаётся как no-JS-фолбэк и постоянная ссылка. | Макет решает Q3; страница нужна по правилу прогрессивного улучшения. |
| Роль `responder` | не упоминается (появилась позже) | Q-15 «адресован роли responder», кнопка «Предложить ответ» | `responder` может вести ход на линзе `question` по любому вопросу; `reader` — по вопросу, где он `owner`. В `generate` им доступна одна операция — `question_answer`, применить её они могут сами. Проверка объектная, по образцу `check_question_answer`. | Продолжение единственного исключения из «reader = только чтение» (миграция 0057). Ассистент помогает ровно в том действии, которое роли уже разрешено. |
| Память ассистента | история — последние 6 реплик сессии | «тред на 6 сообщений» входит в основание черновика | Без изменений: история хода — последние `assist.history_turns` реплик плюс индекс evidence сессии. | Источники согласны. |

## 11. Компоненты и слои

### 11.1. Диаграмма

```mermaid
graph TD
  subgraph presentation
    WEB[api/web/pages/assist.py<br/>+ templates/web/assist/*]
    JOBS[api/jobs.py<br/>фоновые задачи хода]
    CLI[cli/ask.py]
    MCP[mcp/tools/assist_tools.py]
    JS[static/cod_doc_assist.js]
  end
  subgraph services
    AS[assist_service/<br/>sessions · turns · loop]
    PROTO[assist_service/protocol.py]
    LENS[assist_service/lenses.py<br/>lens_context.py · gaps.py]
    RT[assist_service/read_tools.py<br/>citations.py]
    PROP[assist_service/proposals.py]
    POL[assist_service/policy.py]
    PROMPT[assist_service/prompts.py]
    GW[llm_gateway.py]
    PRIV[llm_privacy.py]
    SPEND[llm_spend.py]
    OPS[curator_ops.py]
    APPR[approval_service.py]
    OWN[сервисы-владельцы<br/>doc · question · adr · task · story · relation]
    CTX[context_service · search_service]
    ACT[activity_service]
    RID[request_identity.py]
    BUS[event_bus.py]
  end
  subgraph lower
    DOM[domain/entities.py]
    INFRA[infra: модели, репозитории,<br/>миграции 0059/0060, sync_registry]
    ADP[agent/adapters<br/>LLMAdapter]
    SK[skills/assist/<br/>SKILL.md · modes/ · lenses/]
  end
  JS --> WEB
  WEB --> JOBS --> AS
  WEB --> AS
  CLI --> AS
  MCP --> AS
  AS --> PROTO & LENS & RT & PROP & POL & PROMPT
  AS --> GW --> PRIV
  GW --> SPEND
  GW --> ADP
  RT --> CTX
  RT --> PRIV
  LENS --> CTX
  PROP --> APPR --> OPS --> OWN
  PROP --> OPS
  AS --> ACT
  AS --> BUS
  POL --> RID
  PROMPT --> SK
  AS --> DOM
  AS --> INFRA
```

Импортов вверх нет; ни один существующий сервис не импортирует
`assist_service`, поэтому компонента циклов (`MAX_SCC_SIZE`) не растёт.

### 11.2. Модули

| Путь | Ответственность | Зависит от |
|---|---|---|
| `cod_doc/services/llm_privacy.py` | `llm-ignore`, маскировка секретов (§15.4). Лист: только stdlib. | — |
| `cod_doc/services/llm_spend.py` | Суточный журнал расхода по корзинам `assist`/`curator`, проверка лимитов | `infra` |
| `cod_doc/services/llm_gateway.py` | Единственная точка вызова LLM для новых модулей: маскировка сообщений, фолбэк «Reasoning is mandatory» (перенос логики из `ai_text.call_lite`), таймаут, запись расхода, отказ при исчерпании | `llm_privacy`, `llm_spend`, `agent/adapters` |
| `cod_doc/services/assist_service/__init__.py` | Публичный API (§13.3) | подмодули |
| `…/assist_service/sessions.py` | `open`, `close`, `get`, `list`, `sweep`, итог сессии, FTS | `infra`, `activity_service`, `llm_gateway` |
| `…/assist_service/turns.py` | `turn_start`, `turn_run`, `turn`, `cancel`, `recover_interrupted`; транзакционные границы хода | `loop`, `policy`, `llm_spend`, `event_bus` |
| `…/assist_service/loop.py` | Цикл действий: два яруса моделей, счётчик шагов, остановки | `protocol`, `read_tools`, `proposals`, `llm_gateway` |
| `…/assist_service/protocol.py` | Схема действия, транспорт `tools` и `json`, разбор, валидация, одна попытка починки | stdlib, `jsonschema` |
| `…/assist_service/lenses.py` | Реестр `LENSES`, `resolve_target` | `lens_context`, `gaps`, `curator_ops` (только имена операций) |
| `…/assist_service/lens_context.py` | Сборка пакета контекста на линзу | `context_service`, `search_service`, сервисы чтения |
| `…/assist_service/gaps.py` | Правила карточки пробелов | сервисы чтения |
| `…/assist_service/read_tools.py` | Реестр read-тулов: имя → вызов сервиса; усечение и маскировка результата | сервисы чтения, `llm_privacy` |
| `…/assist_service/citations.py` | Реестр evidence сессии (`E<n>` + ревизия), проверка цитат, `STRICT_CITE_OPS` | — |
| `…/assist_service/proposals.py` | `propose` → `approval_service.request_doc_patch`; `apply_edited` | `approval_service`, `curator_ops` |
| `…/assist_service/policy.py` | `assist_policy`, матрица прав, `policy_get`/`policy_set` | `request_identity`, `activity_service` |
| `…/assist_service/prompts.py` | Загрузка `skills/assist/**`, сборка системного промпта | файловая система пакета |
| `…/assist_service/target_handlers.py` | Подписчики `DocumentRenamed`, `SectionAnchorChanged`, `EntityDeleted`: перенос и удаление сессий. Регистрируются в `event_wiring.install()` | `doc_events` |
| `cod_doc/services/curator_ops.py` | Новые операции (§14.3) | сервисы-владельцы |
| `cod_doc/services/context_service.py` | Цели `question`, `adr`, `story` в `context_get` | — |
| `cod_doc/services/request_identity.py` | `check_assist_turn`; третье документированное место `suspended()` (§15.5) | — |
| `cod_doc/domain/entities.py` | `AssistSession`, `AssistTurn`, `AssistMessage`, `AssistPolicy`, StrEnum-ы | — |
| `cod_doc/infra/…` | ORM-модели, репозитории, `0059_llm_spend`, `0060_assist`, записи `sync_registry` | — |
| `cod_doc/skills/assist/` | Тексты промптов (§11.3) | — |
| `cod_doc/cli/ask.py` | Группа `cod-doc ask`; импорты сервисов в телах команд (ADO-179) | `assist_service` |
| `cod_doc/mcp/tools/assist_tools.py` | Семья `assist_*`, `register(mcp)` | `assist_service`, `_db.session_factory` |
| `cod_doc/api/web/pages/assist.py` | Маршруты §16.1 | `assist_service`, `api/jobs.py` |
| `cod_doc/api/jobs.py` | Реестр фоновых `asyncio.Task` хода: хранит ссылки, отменяет при остановке сервера | — |
| `cod_doc/static/cod_doc_assist.js` | `⌘J`, определение текущего объекта, выделение, мост WS → HTMX | — |

`ASSUMPTION:` `services/` вправе импортировать `cod_doc.agent.adapters`
(AST-гейт запрещает только `mcp/api/cli/tui`). *Проверено:*
`BANNED_PREFIXES` в `test_services_layering.py` — ровно эти четыре,
прецедент — `services/trace_service.py`. Если гейт возразит,
`LLMAdapter`-протокол переезжает в `services/llm_port.py`, реализации
остаются в `agent/adapters`.

`ASSUMPTION:` веб-процесс один (шина событий в памяти это уже предполагает),
поэтому фоновый ход — `asyncio.Task` в процессе веб-сервера, без внешней
очереди.

### 11.3. Линзы: код или SKILL.md (Q4 RFC 37)

Решение — разделение по природе содержимого.

| Часть линзы | Где | Почему |
|---|---|---|
| `target_kind`, сборка контекста, правила пробелов, операции по режимам, read-тулы | код, `assist_service/lenses.py` | Это контракт, который стерегут гейты (операция есть в `CURATOR_OPS`, тул есть в `READER_TOOLS`). Данные из markdown такие гейты не пройдут. |
| Инструкции модели: что разворачивать, формат ответа, тон | `cod_doc/skills/assist/lenses/<lens>.md` | Правило репозитория «новое поведение агента → скилл»; правка текста без изменения кода. |
| Общий протокол и правила доверия §04 макета | `cod_doc/skills/assist/SKILL.md` | Один раз на все линзы. |
| Инструкции режима | `cod_doc/skills/assist/modes/{discuss,generate,check}.md` | Режим ортогонален линзе. |

Один каталог `skills/assist/` — одна запись каталога скиллов вместо
четырнадцати. Во frontmatter `SKILL.md` — `internal: true`: `skill_matcher`
и `agent_capabilities` его не отдают.
`ASSUMPTION:` флага `internal` во frontmatter сейчас нет; его добавляет
ASI-015…ASI-017 вместе с фильтром в `skill_matcher`. *Проверено:* во frontmatter
скиллов только `name` и `description`. Флаг нужен и по объёму: ответ
`agent_capabilities` упирается в 4 КБ, а каталог скиллов растёт линейно.

Системный промпт хода = `SKILL.md` + `modes/<mode>.md` + `lenses/<lens>.md`.
Режим на линзу отображается через `Lens.ops[mode]` (§14.1): для `discuss` и
`check` кортеж всегда пуст — это проверяет гейт реестра.

## 12. Модель данных

### 12.1. Что меняется относительно §3.2 RFC 37

| Изменение | Причина |
|---|---|
| Миграции `0059_llm_spend` и `0060_assist` вместо `0054_assist_session` | `0054`–`0058` заняты |
| Новая таблица `assist_turn` | Блокировка «один ход на сессию», режим, отмена, heartbeat для восстановления после рестарта |
| Новая таблица `assist_policy` | Хранение уровня `off/read/draft` и лимитов проекта |
| Новая таблица `llm_spend` | Суточного учёта в коде нет; `agent_run` — телеметрия (`run_id` не контракт), лимит на нём строить нельзя |
| `assist_session.context_json`, `target_uid`, `closed_at` | Чипы контекста; устойчивость к удалению предмета; ретеншн |
| `assist_message.turn_id`, `author`; новые `kind`: `remark`, `reply`, `summary` | Сессия общая — у реплики должен быть автор; режим `check`; ответ на уточнение |
| Частичный уникальный индекс «одна открытая сессия на предмет» | Тред принадлежит предмету (§10) |
| Расход хода считается в `assist_turn` и `llm_spend`; `run_scope(kind="assist")` остаётся только телеметрией для страницы расходов | ADR-012 |

### 12.2. DDL

```sql
-- 0059_llm_spend
CREATE TABLE llm_spend (
  project_id  INTEGER NOT NULL REFERENCES project(row_id) ON DELETE CASCADE,
  bucket      TEXT    NOT NULL,            -- assist | curator
  day         TEXT    NOT NULL,            -- дата UTC, YYYY-MM-DD
  actor       TEXT    NOT NULL,            -- кто инициировал: human:dakh | agent:curator
  calls       INTEGER NOT NULL DEFAULT 0,
  tokens_in   INTEGER NOT NULL DEFAULT 0,
  tokens_out  INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (project_id, bucket, day, actor)
);

-- 0060_assist
CREATE TABLE assist_policy (
  project_id            INTEGER PRIMARY KEY REFERENCES project(row_id) ON DELETE CASCADE,
  access_level          TEXT    NOT NULL DEFAULT 'read',   -- off | read | draft
  tokens_per_turn       INTEGER,                           -- NULL = значение узла
  tokens_per_day        INTEGER,
  tokens_per_member_day INTEGER,
  changed_by            TEXT    NOT NULL,
  changed_at            TEXT    NOT NULL
);

CREATE TABLE assist_session (
  row_id        INTEGER PRIMARY KEY,
  project_id    INTEGER NOT NULL REFERENCES project(row_id) ON DELETE CASCADE,
  session_id    TEXT    NOT NULL,            -- AS-NNN, max+1 в проекте
  target_kind   TEXT    NOT NULL,            -- question|adr|document|section|task|plan|story|finding|
                                             -- curator_item|revision|project
  target_ref    TEXT    NOT NULL,            -- Q-021, doc_key, doc_key#anchor, ADO-070, <rev>|<a>..<b>, ''
  target_uid    TEXT,                        -- uid сущности; NULL у project/curator_item/revision
  lens          TEXT    NOT NULL,
  status        TEXT    NOT NULL,            -- open | closed | abandoned
  author        TEXT    NOT NULL,            -- кто открыл
  title         TEXT    NOT NULL,            -- первая реплика, до 120 символов
  summary       TEXT,
  context_json  TEXT    NOT NULL DEFAULT '[]',
                -- [{ref:"adr:ADR-021", source:"target|lens|attached", by:"human:dakh", excluded:false}]
  tokens_in     INTEGER NOT NULL DEFAULT 0,
  tokens_out    INTEGER NOT NULL DEFAULT 0,
  created_at    TEXT    NOT NULL,
  updated_at    TEXT    NOT NULL,
  closed_at     TEXT,
  UNIQUE (project_id, session_id)
);
CREATE UNIQUE INDEX ux_assist_session_open_target
  ON assist_session (project_id, target_kind, target_ref)
  WHERE status = 'open' AND target_kind <> 'project';
CREATE INDEX ix_assist_session_target
  ON assist_session (project_id, target_kind, target_ref, updated_at);
CREATE INDEX ix_assist_session_status ON assist_session (status, updated_at);

CREATE TABLE assist_turn (
  row_id           INTEGER PRIMARY KEY,
  session_id       INTEGER NOT NULL REFERENCES assist_session(row_id) ON DELETE CASCADE,
  turn_no          INTEGER NOT NULL,          -- append-счётчик в сессии
  mode             TEXT    NOT NULL,          -- discuss | generate | check
  status           TEXT    NOT NULL,          -- queued | running | done
  stopped          TEXT,                      -- NULL до done; значения §13.2
  requested_by     TEXT    NOT NULL,          -- human:dakh | agent:claude-opus-5
  requester_role   TEXT    NOT NULL,          -- роль на момент запроса (аудит)
  protocol         TEXT    NOT NULL,          -- tools | json
  model            TEXT,
  lite_model       TEXT,
  steps            INTEGER NOT NULL DEFAULT 0,
  llm_calls        INTEGER NOT NULL DEFAULT 0,
  tokens_in        INTEGER NOT NULL DEFAULT 0,
  tokens_out       INTEGER NOT NULL DEFAULT 0,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  error_code       TEXT,
  error_detail     TEXT,
  run_id           TEXT,                      -- телеметрия, nullable
  created_at       TEXT    NOT NULL,
  started_at       TEXT,
  heartbeat_at     TEXT,
  finished_at      TEXT,
  UNIQUE (session_id, turn_no)
);
CREATE UNIQUE INDEX ux_assist_turn_active
  ON assist_turn (session_id) WHERE status IN ('queued', 'running');
CREATE INDEX ix_assist_turn_heartbeat ON assist_turn (status, heartbeat_at);

CREATE TABLE assist_message (
  row_id        INTEGER PRIMARY KEY,
  session_id    INTEGER NOT NULL REFERENCES assist_session(row_id) ON DELETE CASCADE,
  turn_id       INTEGER REFERENCES assist_turn(row_id) ON DELETE CASCADE,  -- NULL у summary
  seq           INTEGER NOT NULL,             -- append-счётчик, адрес реплики
  role          TEXT    NOT NULL,             -- user | agent | tool
  kind          TEXT    NOT NULL,             -- text|reply|clarify|evidence|proposal|remark|step|error|summary
  author        TEXT    NOT NULL,             -- human:dakh у user; agent:assist у agent/tool
  body          TEXT    NOT NULL,
  payload_json  TEXT,
  created_at    TEXT    NOT NULL,
  UNIQUE (session_id, seq)
);
CREATE INDEX ix_assist_message_kind ON assist_message (session_id, kind, seq);
```

Формы `payload_json`:

| `kind` | payload |
|---|---|
| `text` (user) | `{mode, selection?: {text, anchor}, context: [ref…]}` — снимок чипов хода |
| `text` (agent) | `{blocks: [{text, cites: ["E3"], confirmed: bool}], assumptions: [str]}`; `body` — те же блоки, склеенные в markdown |
| `clarify` | `{ask, why, options: [str]}` |
| `reply` | `{reply_to: <seq>, option: int \| null}` |
| `evidence` | `[{id: "E7", kind, ref, revision, tokens}]` |
| `proposal` | `{approval_id, op, basis: ["E3"], dropped_blocks: [str]}` |
| `remark` | `{severity: "info\|warn\|error", ref, cites: [...], rule?: str}` — `rule` заполнен у детерминированных замечаний |
| `step` | `{tool, args, result_tokens, refused?: "llm-ignore"}` |
| `error` | `{code, retryable: bool}` |

`seq` и `turn_no` — простые append-счётчики (правило из Appendix D:
адресные счётчики остаются счётчиками; `rank` не нужен, реплики не
переставляют).

### 12.3. `sync_registry`

| Таблица | Класс | Обоснование |
|---|---|---|
| `llm_spend` | `local` | Расход — факт узла, оплачивает владелец узла |
| `assist_policy` | `local` | Уровень доступа ассистента — решение для узла, где работает LLM; на реплике без LLM он не имеет смысла. Сам факт изменения уходит в журнал событием |
| `assist_session` | `local` | §5 RFC 37: журнал синхронизации не везёт транскрипты |
| `assist_turn` | `local` | Служебное состояние исполнения |
| `assist_message` | `local` | То же, что сессия |

Таблицы целиком `local`, поэтому `local_columns` не объявляются. Неочевидные
колонки: `assist_session.target_uid` — логическая ссылка на `authored`-сущность
из `local`-строки (направление допустимо: локальное ссылается на
реплицируемое, обратного нет); `assist_turn.run_id` — телеметрия.
Реплицируются только последствия: события `assist.*` (`journal`) и правки
через сервисы-владельцы.

### 12.4. Связь треда с предметом: колонки, не `relation`

Сообщения привязаны к предмету через `assist_session.target_kind/target_ref`
(+ `target_uid`), приложенный контекст — через `context_json`.

| Вариант | Оценка |
|---|---|
| Ребро `relation(assist_session → target)` | Отклонён. `relation` — `authored`; ребро уехало бы на реплику, где строки сессии (`local`) нет, и `relation_verify` пометил бы его битым. Потребовался бы новый `from_kind` для несодержательной сущности. |
| Таблица `assist_context_item` | Отклонён. Это таблица связей — её запрещает §3.8 RFC 39 (`test_no_new_link_tables`). |
| Колонки + JSON | Принят. Привязка сессии — состояние сборки промпта, а не знание о проекте. |

Знание о проекте, возникающее при применении предложения, идёт в граф:
`question_create` и `adr_create` из сессии после записи вызывают
`relation_service.relate` (например `adr:ADR-025 —resolves→ question:Q-12`),
тип ребра задаёт операция (§14.3).

### 12.5. FTS и ретеншн (Q1 RFC 37)

- FTS: вид `assist`, индексируется `summary` закрытых сессий; заголовок —
  `title`, ссылка ведёт на страницу сессии. Сырые реплики не индексируются.
- Ретеншн — решение по Q1:

| Что | Срок | Причина |
|---|---|---|
| Реплики `text`, `reply`, `clarify`, `proposal`, `remark`, `summary` | бессрочно, пока существует предмет | Макет: тред читают люди и агенты |
| Реплики `step` и `evidence.payload` (кроме `id/ref/revision`) | 30 дней после закрытия сессии (`assist.retention.steps_days`) | Нужны для разбора хода, после — только объём |
| Сессии `abandoned` (нет ни одного завершённого хода) | 7 дней | Пустые открытия |
| Сессии линзы `project` | 90 дней после закрытия, `summary` остаётся в FTS до удаления строки | Нет предмета, на странице которого тред был бы виден |
| Сессии удалённого предмета | сразу, подписчик `EntityDeleted` | Тред без предмета недостижим |

Исполняет `assist_service.sweep`, вызываемый ежедневной рутиной
`assist_sweep`. Она же закрывает сессии без реплик 24 ч (§3.7 RFC 37).

## 13. Цикл хода

### 13.1. Последовательность (веб)

```mermaid
sequenceDiagram
  autonumber
  participant B as Браузер (HTMX)
  participant W as pages/assist.py
  participant S as assist_service
  participant J as api/jobs (asyncio.Task)
  participant G as llm_gateway
  participant L as LLM
  participant DB as БД
  participant WS as event_bus → /ws

  B->>W: POST /p/{slug}/assist/turn (kind, ref, sid?, mode, text)
  W->>S: turn_start(...)
  S->>DB: права, policy, бюджет; get-or-create session; INSERT turn(queued), message(user)
  S-->>W: TurnTicket
  W->>J: schedule(turn_run(turn_id))
  W-->>B: 200 фрагмент «ход идёт» (#assist-live с опросом)
  J->>S: turn_run
  S->>DB: turn → running; пакет линзы, пробелы (детерминированно)
  loop ярус lite, не больше max_steps
    S->>G: chat(lite_model, действия read|ask|ready)
    G->>L: маскированные сообщения
    L-->>G: действие
    G->>DB: llm_spend += usage
    S->>DB: read-тулы → message(step), evidence E<n>; heartbeat
    S->>WS: assist.step
    WS-->>B: assist:refresh → GET …/messages?after=seq
  end
  S->>G: chat(model, действия ask|propose|answer)
  G->>L: пакет + evidence
  L-->>G: действие
  alt propose (только generate)
    S->>DB: approval_service.request_doc_patch → message(proposal)
  else ask
    S->>DB: message(clarify)
  else answer
    S->>DB: message(text, blocks, cites) [+ remark…]
  end
  S->>DB: turn → done(stopped); событие assist.turn
  S->>WS: assist.turn_done
  WS-->>B: assist:refresh
  B->>W: GET /p/{slug}/assist/{sid}/messages?after=seq
  W-->>B: новые реплики, опрос снят
```

Транзакции: каждый шаг цикла — отдельная короткая транзакция через
`session_factory`. Во время сетевого вызова LLM транзакция не открыта
(SQLite держит один писатель). Отмена проверяется перед каждым вызовом LLM
по `assist_turn.cancel_requested`.

### 13.2. Конечные автоматы

Сессия:

```mermaid
stateDiagram-v2
  [*] --> open: первый turn_start (или open)
  open --> closed: close() / 24 ч без реплик при ≥1 завершённом ходе
  open --> abandoned: 24 ч без реплик, завершённых ходов нет
  closed --> [*]: ретеншн / предмет удалён
  abandoned --> [*]: 7 дней
```

Повторного открытия нет: новая реплика по предмету с закрытой сессией создаёт
следующую сессию; вкладка «Тред» показывает их подряд.

Ход:

```mermaid
stateDiagram-v2
  [*] --> queued: turn_start
  queued --> running: turn_run
  running --> done: stopped задан
  queued --> done: stopped=interrupted | cancelled
```

| `stopped` | Условие | Что в ленте |
|---|---|---|
| `answered` | действие `answer` | ответ, цитаты, предложения |
| `clarify` | действие `ask` | вопрос с вариантами; следующий ход несёт `reply_to` |
| `max_steps` | исчерпан `assist.max_steps`; основная модель вызвана один раз с набором `{answer}` | ответ с пометкой «прочитано не всё» |
| `budget` | лимит хода, участника или проекта | причина и остаток; уже созданные предложения сохраняются |
| `error` | LLM/протокол после повторов | `error` с `retryable` |
| `cancelled` | `cancel_requested` | «ход отменён» |
| `interrupted` | рестарт узла, heartbeat старше 120 с | «ход прерван», кнопка «Повторить» |

### 13.3. API сервиса

```python
# cod_doc/services/assist_service/__init__.py
Mode = Literal["discuss", "generate", "check"]
Stopped = Literal["answered", "clarify", "max_steps", "budget",
                  "error", "cancelled", "interrupted"]

@dataclass(frozen=True, slots=True)
class TargetRef:
    kind: str                 # значение assist_session.target_kind
    ref: str                  # '' для project
    screen: str | None = None # имя экрана для линзы project
    selection: str | None = None   # выделенный текст, ≤ 2000 символов
    anchor: str | None = None

@dataclass(frozen=True, slots=True)
class ContextItem:
    ref: str                  # грамматика RFC 39: 'adr:ADR-021', 'doc:KEY#anchor'
    source: Literal["target", "lens", "attached"]
    by: str
    excluded: bool = False
    revision: str | None = None
    tokens: int = 0

@dataclass(frozen=True, slots=True)
class Gap:
    rule: str                 # 'question.no_owner'
    text: str
    ref: str | None = None
    severity: Literal["info", "warn"] = "warn"

@dataclass(frozen=True, slots=True)
class GapCard:
    target: TargetRef
    lens: str
    gaps: tuple[Gap, ...]

@dataclass(frozen=True, slots=True)
class TurnTicket:
    session_id: str           # AS-NNN
    turn_id: int
    turn_no: int
    user_seq: int
    created_session: bool

@dataclass(frozen=True, slots=True)
class TurnResult:
    session_id: str
    turn_no: int
    mode: Mode
    stopped: Stopped
    messages: tuple[AssistMessage, ...]
    proposals: tuple[str, ...]        # approval_id
    tokens_in: int
    tokens_out: int
    budget_left: BudgetLeft

@dataclass(frozen=True, slots=True)
class SessionView:
    session: AssistSession
    messages: tuple[AssistMessage, ...]
    context: tuple[ContextItem, ...]
    active_turn: AssistTurn | None
    pending_proposals: tuple[str, ...]

def open(session: Session, project_id: int, *, target: TargetRef, author: str,
         now: datetime | None = None) -> AssistSession
    # get-or-create открытой сессии предмета; эмитит assist.opened при создании

def turn_start(session: Session, project_id: int, *, text: str, mode: Mode, author: str,
               session_id: str | None = None, target: TargetRef | None = None,
               reply_to: int | None = None, cfg: AssistConfig,
               now: datetime | None = None) -> TurnTicket
    # ровно один из session_id / target; все проверки доступа и бюджета — здесь, синхронно

async def turn_run(session_factory: Callable[[], Session], project_id: int, turn_id: int, *,
                   adapter: LLMAdapter, cfg: AssistConfig) -> TurnResult

async def turn(session_factory: Callable[[], Session], project_id: int, *, text: str,
               mode: Mode, author: str, session_id: str | None = None,
               target: TargetRef | None = None, reply_to: int | None = None,
               adapter: LLMAdapter, cfg: AssistConfig) -> TurnResult
    # turn_start + turn_run; для CLI и MCP

def cancel(session: Session, project_id: int, session_id: str, turn_no: int, *, author: str) -> bool
def close(session: Session, project_id: int, session_id: str, *, author: str,
          summarize: bool = True, cfg: AssistConfig | None = None) -> AssistSession
def get(session: Session, project_id: int, session_id: str, *, after_seq: int = 0,
        include_steps: bool = False) -> SessionView
def list(session: Session, project_id: int, *, target: TargetRef | None = None,
         status: str | None = None, author: str | None = None, limit: int = 20
         ) -> list[AssistSession]
def gaps(session: Session, project_id: int, target: TargetRef) -> GapCard
def context_set(session: Session, project_id: int, session_id: str, *, author: str,
                add: Sequence[str] = (), remove: Sequence[str] = ()) -> tuple[ContextItem, ...]
def apply_edited(session: Session, project_id: int, approval_id: str, *,
                 args: dict[str, Any], author: str) -> dict[str, Any]
def policy_get(session: Session, project_id: int) -> AssistPolicy
def policy_set(session: Session, project_id: int, *, author: str,
               access_level: Literal["off", "read", "draft"] | None = None,
               tokens_per_turn: int | None = None, tokens_per_day: int | None = None,
               tokens_per_member_day: int | None = None) -> AssistPolicy
def recover_interrupted(session: Session, *, now: datetime | None = None) -> int
def sweep(session: Session, project_id: int, *, now: datetime | None = None) -> SweepResult
```

`close` при `summarize=True` зовёт `llm_gateway.lite`; при отказе шлюза
(бюджет, приватность, ошибка) `summary` собирается детерминированно: первая
реплика, число ходов, список применённых и отклонённых предложений.

Ошибки (`assist_service/errors.py`, лист):

```python
class AssistError(Exception): ...
class AssistDisabledError(AssistError): ...        # access_level = off
class AssistAccessError(AssistError): ...          # роль/уровень не позволяют действие; .required
class AssistBusyError(AssistError): ...            # в сессии уже идёт ход; .turn_no, .requested_by
class AssistBudgetError(AssistError): ...          # .scope: turn|member|project; .resets_at
class AssistTargetError(AssistError): ...          # предмет не найден или линзы нет
class AssistPrivacyError(AssistError): ...         # предмет закрыт llm-ignore
class AssistSessionClosedError(AssistError): ...
class AssistProtocolError(AssistError): ...        # внутренняя; наружу — stopped="error"
class AssistLLMUnavailableError(AssistError): ...  # LLM не настроен
```

### 13.4. Протокол действий

Каждый ответ модели — одно действие одной схемы. Транспортов два:

| Транспорт | Когда | Как |
|---|---|---|
| `tools` | `model_catalog` отмечает надёжный вызов тулов (*поправка ревью:* у `ModelInfo` такого поля нет — ASI-005…ASI-021 добавляет `tool_calls: bool = False`; модель вне каталога идёт по `json`) | `LLMAdapter.chat(messages, tools)`; каждый read-тул и каждое служебное действие (`ask_user`, `propose`, `answer`, `ready`) — функция. Текст без вызова функции трактуется как `answer` с одним блоком без цитат; маркеры `[E3]` в тексте распознаются как цитаты. |
| `json` | модель без надёжных тулов; либо две подряд невалидные функции в сессии — тогда `assist_turn.protocol = "json"` до конца сессии | `tools=[]`, в системном промпте схема ниже, ответ — один JSON-объект. Валидация и одна попытка починки с текстом ошибки валидатора, по образцу `curator_proposers._choose`. |

Два яруса моделей: шаги чтения ведёт `lite_model` с набором
`{read, ask, ready}`; после `ready` или на потолке шагов один вызов `model`
с набором `{ask, propose, answer}` (в `discuss`/`check` — без `propose`).
`lite_model` не задан — оба яруса на `model`.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "AssistAction",
  "type": "object",
  "required": ["action"],
  "oneOf": [
    {
      "properties": {
        "action": {"const": "read"},
        "calls": {
          "type": "array", "minItems": 1, "maxItems": 4,
          "items": {
            "type": "object", "required": ["tool", "args"], "additionalProperties": false,
            "properties": {
              "tool": {"enum": ["context_get", "ctx_search", "doc_get", "doc_section_get",
                                "question_get", "adr_get", "task_get", "story_get",
                                "finding_get", "relations", "revision_get", "revision_list",
                                "activity_list", "structure_context", "code_excerpt"]},
              "args": {"type": "object"}
            }
          }
        }
      },
      "required": ["action", "calls"], "additionalProperties": false
    },
    {
      "properties": {"action": {"const": "ready"}},
      "additionalProperties": false
    },
    {
      "properties": {
        "action": {"const": "ask"},
        "ask": {"type": "string", "maxLength": 300},
        "why": {"type": "string", "maxLength": 300},
        "options": {"type": "array", "minItems": 2, "maxItems": 4,
                    "items": {"type": "string", "maxLength": 120}}
      },
      "required": ["action", "ask", "why", "options"], "additionalProperties": false
    },
    {
      "properties": {
        "action": {"const": "propose"},
        "proposals": {
          "type": "array", "minItems": 1, "maxItems": 5,
          "items": {
            "type": "object", "required": ["op", "args", "rationale", "basis"],
            "additionalProperties": false,
            "properties": {
              "op": {"type": "string"},
              "args": {"type": "object"},
              "rationale": {"type": "string", "maxLength": 600},
              "basis": {"type": "array", "minItems": 1,
                        "items": {"type": "string", "pattern": "^E[0-9]+$"}},
              "body_blocks": {"$ref": "#/$defs/blocks"}
            }
          }
        },
        "answer": {"$ref": "#/$defs/blocks"}
      },
      "required": ["action", "proposals", "answer"], "additionalProperties": false
    },
    {
      "properties": {
        "action": {"const": "answer"},
        "blocks": {"$ref": "#/$defs/blocks"},
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "remarks": {
          "type": "array",
          "items": {
            "type": "object", "required": ["severity", "text", "cites"],
            "additionalProperties": false,
            "properties": {
              "severity": {"enum": ["info", "warn", "error"]},
              "text": {"type": "string"},
              "ref": {"type": "string"},
              "cites": {"type": "array", "items": {"type": "string", "pattern": "^E[0-9]+$"}}
            }
          }
        }
      },
      "required": ["action", "blocks"], "additionalProperties": false
    }
  ],
  "$defs": {
    "blocks": {
      "type": "array", "minItems": 1,
      "items": {
        "type": "object", "required": ["text", "cites"], "additionalProperties": false,
        "properties": {
          "text": {"type": "string"},
          "cites": {"type": "array", "items": {"type": "string", "pattern": "^E[0-9]+$"}}
        }
      }
    }
  }
}
```

Проверки сверх схемы (`protocol.py` + `citations.py`):

- `op` входит в `Lens.ops[mode]`, пересечённый с операциями, которые
  вызывающий вправе применить (§15.1); иначе действие отклоняется и модель
  получает одну попытку починки.
- `cites`/`basis` ссылаются на evidence этой сессии; неизвестный
  идентификатор удаляется, блок без оставшихся цитат получает
  `confirmed=false`.
- Для `STRICT_CITE_OPS` тело операции собирается из `body_blocks`; блоки с
  `confirmed=false` в тело не входят и пишутся в `proposal.payload.dropped_blocks`.
- `remarks` принимаются только в режиме `check`.
- Evidence регистрируется при чтении: `E<n>` → `{kind, ref, revision}`, где
  `revision` — головная ревизия источника на момент чтения. Пакет линзы
  регистрируется как evidence до первого вызова модели.

Сборка промпта (порядок фиксирован, стабильная часть впереди): системный
промпт §11.3 → пакет линзы с учётом чипов → карточка пробелов → индекс
evidence сессии (`id, ref, revision, размер`) → последние
`assist.history_turns` реплик → реплика пользователя с выделением.
Результаты read-тулов усечены до `assist.read_tokens` (по умолчанию 4000) и
проходят `llm_privacy.mask`.

## 14. Линзы и операции

### 14.1. Структура реестра

```python
# cod_doc/services/assist_service/lenses.py
@dataclass(frozen=True, slots=True)
class TargetInfo:
    kind: str
    ref: str
    uid: str | None
    title: str
    head_revision: str | None
    graph_ref: str | None          # ref в грамматике RFC 39, None у project/curator_item

@dataclass(frozen=True, slots=True)
class QuickAction:
    name: str                      # 'propose_answer'
    label: str                     # «Предложить ответ»
    mode: Mode
    text: str                      # реплика по умолчанию

@dataclass(frozen=True, slots=True)
class Lens:
    name: str
    target_kind: str
    resolve: Callable[[Session, int, TargetRef], TargetInfo]
    context: Callable[[Session, int, TargetInfo, int], list[ContextItem]]   # последний арг. — бюджет токенов
    gaps: Callable[[Session, int, TargetInfo], list[Gap]]
    checks: Callable[[Session, int, TargetInfo], list[Remark]]              # детерминированная часть режима check
    ops: Mapping[Mode, tuple[str, ...]]
    read_tools: tuple[str, ...]
    turn_access: Literal["writer", "question"]   # "question": + responder и адресованный reader
    actions: tuple[QuickAction, ...]
    prompt: str                                   # 'lenses/question.md'

LENSES: dict[str, Lens]
def lens_for(target: TargetRef) -> Lens          # AssistTargetError, если линзы нет
```

Инварианты (гейт `test_assist_lens_registry.py`): `ops["discuss"] == ()` и
`ops["check"] == ()` у всех линз; каждая операция есть в `CURATOR_OPS`;
каждый read-тул есть в реестре `read_tools.py`; файл `prompt` существует;
значения `target_kind` реестра совпадают с перечислением в домене.

### 14.2. Линзы

Пакеты контекста и пробелы линз `question`, `document`, `section`, `task`,
`plan`, `adr`, `story`, `finding` — по §3.3 и §3.4 RFC 37; ниже только
отличия и новые линзы. `question_create` доступна в `generate` на всех
линзах и в столбце не повторяется.

| Линза | Экран | Пакет контекста (отличия от RFC) | Пробелы / проверки `check` | Операции `generate` | Быстрые действия |
|---|---|---|---|---|---|
| `question` | страница вопроса, строка списка вопросов | + `relations(question, both)` вместо отдельных выборок ссылок; + блокируемые задачи; + реплики треда | §3.4 RFC; `check`: битые ссылки (`relation_verify`), вариант без `body`, принятый ADR вне связей | `question_update`, `question_option_add`, `question_option_update`, `question_answer`, `adr_create`, `relate` | «Предложить ответ», «ADR-черновик» |
| `adr` | страница ADR | по RFC | альтернатив меньше двух; нет последствий; нет критерия пересмотра; `check`: противоречие с ADR на расстоянии 1 в `adr_graph` | `adr_update` (только `proposed`), `relate` | «Альтернативы», «Последствия» |
| `document` | страница документа, peek-лист | + дрейф документа; + выделение, если есть | §3.4 RFC; `check`: готовность к принятию, стиль, обязательные разделы типа, числа без ссылки (замена ADO-114) | `section_patch`, `section_add` | «Недостающие разделы», «Проверить готовность» |
| `section` | заголовок секции, выделенный абзац | по RFC + выделение | секция короче порога; нет исходящих ссылок; `check`: расхождение с предыдущей ревизией секции | `section_patch` | «Объяснить», «Сократить», «Сверить с ревизией» |
| `task` | страница и peek-лист задачи | по RFC + журнал прогресса | §3.4 RFC | `task_update`, `task_add_dependency` | «Критерии приёмки», «Разложить блокер» |
| `plan` | страница плана | по RFC | секция без задач; задача без acceptance; задача вне критического пути без зависимостей | `task_create`, `task_add_dependency` | «Дыры в декомпозиции» |
| `story` | страница истории | по RFC | нет критериев; критерий без сценария; `story_coverage` < 1 | `story_add_criterion`, `scenario_create`, `task_create` (замена ADO-147) | «Критерии», «Задачи по истории» |
| `finding` | карточка находки | по RFC | — | `task_create`, `finding_dismiss` | «Причина и починка» |
| `curator_item` | строка очереди куратора (`/p/{slug}/proposals`, `ctx next`) | пункт очереди (вид проверки, предмет, готовая команда), предмет пункта, дифф двух последних ревизий предмета, связанная задача | — ; `check`: воспроизводится ли проблема сейчас | `link_retarget`, `doc_set_node`, `question_link_retarget`, `section_patch`, `finding_dismiss`, `task_create` | «Почему в приоритете», «Черновик закрытия» |
| `revision` | страница ревизии и диффа | дифф (`revision_get`), события `activity_list` по предмету за интервал, авторы, задетые якоря, входящие ссылки на задетые секции | — ; `check`: якоря, на которые ссылаются извне и которые дифф изменил или удалил | `revision_annotate` | «Объяснить изменения», «Вопросы автору» |
| `project` | любой экран без объекта: поиск, обзор, списки, настройки | MASTER L0, `curator_next` (top 5), FTS по реплике, имя экрана и его фильтры | — | только `question_create` | — |

`target_ref` новых линз: `curator_item` — `<check>:<ref предмета>`;
`revision` — `<revision_id>` или `<a>..<b>`.
`ASSUMPTION:` у пункта очереди куратора нет собственного идентификатора;
ключ составляется из вида проверки и ссылки на предмет, которые
`curator_service.next` уже отдаёт. *Проверено:* пункты несут `kind`
(`drift`, `link`, `master`, `question_link`, `question_answered`, …) и
ссылку на предмет, отдельного id нет.

### 14.3. Новые записи `CURATOR_OPS`

Каждая запись — `CuratorOp(head, apply)` поверх существующей сервисной
функции. `ASSUMPTION:` точные имена функций сервисов в приложениях не даны;
столбец «apply» называет сервис через одноимённый MCP-тул.

| Операция | `head` (база устаревания) | `apply` | Примечание |
|---|---|---|---|
| `section_patch` | головная ревизия секции | сервис тула `doc_patch_section` | совпадает с планом RFC 28 §3.6 |
| `section_add` | головная ревизия документа | `doc_add_section` | |
| `question_create` | `None` (дедупликация отпечатком) | `question_create`, затем `relate(question → предмет сессии, about)` | ребро вместо `question_link` |
| `question_update` | головная ревизия вопроса | `question_update`; поля `context`, `question`, `owner` | |
| `question_option_add` | головная ревизия вопроса | `question_option_add` | |
| `question_option_update` | головная ревизия вопроса | `question_option_update` | |
| `question_answer` | головная ревизия вопроса | `question_resolve` (выбранный вариант, обоснование) | проверка `check_question_answer`; `STRICT_CITE_OPS` |
| `adr_create` | `None` | `adr_create(status="proposed")`, затем `relate(adr → question, resolves)`, если сессия на вопросе | `STRICT_CITE_OPS`; статус не параметр |
| `adr_update` | головная ревизия ADR | `adr_update`; отказ, если статус не `proposed` | `STRICT_CITE_OPS` |
| `task_create` | `None` | `task_create` (статус `todo`) | не `task_checkout` |
| `task_update` | головная ревизия задачи | `task_update`; allowlist полей: `description`, `acceptance` | статус и исполнитель исключены |
| `task_add_dependency` | головная ревизия задачи | `task_add_dependency` | |
| `story_add_criterion` | головная ревизия истории | `story_add_criterion` | |
| `scenario_create` | `None` | `scenario_create` | |
| `relate` | `None` (uid ребра детерминирован) | `relation_service.relate(from_ref, type, to_ref, author, note)` | заменяет `question_link`, `adr_relate`, `story_link` из §3.6 RFC 37 |
| `finding_dismiss` | статус находки (`open`) | `finding_dismiss` с причиной | решение принимает человек при применении |
| `revision_annotate` | `None` (ревизия неизменяема) | `activity_service.emit_for_write(kind="revision.annotated", payload={revision_id, summary, questions})` | поток C макета |

`ASSUMPTION:` зависимости задач не перенесены в `relation` (у них проверка
ацикличности и влияние на очередь ready), поэтому `task_add_dependency`
остаётся отдельной операцией. *Проверено:* RFC 39 объявляет тип
`blocked_by` с `backend="dependency"`, но запись через `relate` пока
отклоняется `check_backend` с подсказкой «используйте task_add_dependency»
до REL-017. После REL-017 операция сворачивается в `relate`.
`ASSUMPTION:` у ревизии нет поля для пояснения; носителем служит событие
`revision.annotated`. *Проверено:* у `revision` есть колонка `reason`, но
это причина правки, которую пишет автор в момент записи; ревизия
неизменяема, поэтому пояснение задним числом остаётся событием.

`unrelate` и любые удаления в реестр не входят: ассистент не предлагает
разрушающих операций.

Изменения в `approval_service`:

```python
def request_doc_patch(..., requested_by: str = "agent:curator",
                      extra: Mapping[str, Any] | None = None, ...) -> DocPatchRequest
#   extra для ассистента: {session_id, turn_no, basis, dropped_blocks, apply_as: "resolver"}
#   extra не участвует в отпечатке
```

`resolve` при `payload.apply_as == "resolver"` передаёт в `CuratorOp.apply`
`author=resolved_by`. Для предложений куратора поведение не меняется.

`apply_edited` (кнопка «Править»): `resolve(decision="deny",
comment="superseded: edited")` и `curator_ops.require(op).apply(session,
project_id, edited_args, author)` в одной транзакции, с той же проверкой
`head` против `base_revision_id`. Отклонение с этим комментарием не
включает 30-дневное подавление отпечатка.

Потолок `assist.max_pending = 10` на сессию — по §3.6 RFC 37.

## 15. Доступ, бюджет, приватность, аудит

### 15.1. Матрица ролей

Действие разрешено, если выполнены оба условия: ячейка матрицы и уровень
ассистента в проекте (последний столбец).

| Действие | reader | responder | writer | admin проекта | platform admin | Требуемый `access_level` |
|---|---|---|---|---|---|---|
| Видеть сессии, реплики, предложения | да | да | да | да | да | `read` |
| Карточка пробелов | да | да | да | да | да | `read` |
| Ход `discuss` | только вопрос, где он `owner` | линза `question` | да | да | да | `read` |
| Ход `check` | нет | линза `question` | да | да | да | `read` |
| Ход `generate` | только `question_answer` на своём вопросе | только `question_answer`, линза `question` | да | да | да | `draft` |
| Менять чипы контекста | в своём ходе | в своём ходе | да | да | да | `read` |
| Отменить ход | свой | свой | свой | любой | любой | — |
| Применить / отклонить предложение | только `question_answer` на своём вопросе | только `question_answer` | да | да | да | — (решает `check_write` / `check_question_answer`) |
| Закрыть сессию | нет | свою | да | да | да | `read` |
| Сменить `access_level`, лимиты проекта | нет | нет | нет | да | да | — |
| Потолок уровня и лимиты узла (`config.yaml`) | нет | нет | нет | нет | да | — |

Правило отбора операций для модели: в `generate` модели передаются только те
операции линзы, которые вызывающий сам вправе применить. Отсюда строки
`reader`/`responder`: их набор — одна `question_answer`.

Решение Q2 RFC 37: ход для reader запрещён, кроме вопроса, адресованного
ему, в пределах суточной квоты участника.

Гарантия «ассистент не пишет сам» не зависит от роли: в `assist_service`
нет вызовов сервисов-владельцев, кроме чтения (гейт §19.1), а
`access_level = draft` разрешает только создание approval.

### 15.2. Хранение и проверка «draft по приглашению»

- Хранение: строка `assist_policy` на проект; отсутствие строки = `read`
  при настроенном LLM. Потолок узла — `assist.max_access_level` в
  `~/.cod-doc/config.yaml` (по умолчанию `draft`); действующий уровень —
  минимум из двух.
- Изменение: `policy_set` требует роль admin проекта, пишет событие
  `assist.policy_changed` с `author=human:<кто>` и payload `{from, to}`.
- Проверка: `policy.authorize(session, project_id, *, author, role, lens,
  mode, target) -> Allowed(ops)` вызывается из `turn_start`, `open`,
  `context_set`, `close`; под токеном роль берётся из `request_identity`,
  в вебе — из `SessionGate`.
- Объектная проверка для `reader`/`responder`:

```python
# cod_doc/services/request_identity.py
def check_assist_turn(*, lens: str, mode: str, question_owner: str | None) -> None
    # writer+ — пропуск; responder — только lens == "question";
    # reader — только lens == "question" и question_owner == владелец токена
```

### 15.3. Бюджет

Учёт ведёт `llm_gateway`: после каждого вызова — upsert в `llm_spend`
(`bucket="assist"`, `actor` = инициатор хода) и инкремент счётчиков
`assist_turn`. Куратор RFC 28 пишет в `bucket="curator"`; корзины не
пересекаются.

| Лимит | Ключ | По умолчанию | Считается по |
|---|---|---|---|
| На ход | `assist.budget.tokens_per_turn` | 100 000 | `assist_turn.tokens_in + tokens_out` |
| На проект в сутки | `assist.budget.tokens_per_day` | 2 000 000 | `SUM(llm_spend)` по `(project, 'assist', day)` |
| На участника в сутки | `assist.budget.tokens_per_member_day` | 1 000 000 writer+, 300 000 reader/responder | `llm_spend` по `(project, 'assist', day, actor)` |

`ASSUMPTION:` значения квоты участника и граница суток (UTC) — стартовые,
уточняются замером §19.3.
Значения откалиброваны замером: `docs/system/audit/2026-11-30-assist-bench.md`.

Проверка — в `turn_start` (отказ `AssistBudgetError` до создания хода) и
перед каждым вызовом LLM (остаток меньше `assist.budget.reserve = 4000` →
ход завершается `stopped="budget"`). При исчерпании: композер выключен, под
ним причина и время сброса; карточка пробелов, чтение тредов и применение
уже созданных предложений работают. Итог сессии при закрытии собирается
детерминированно.

### 15.4. Слой приватности — общий модуль

```python
# cod_doc/services/llm_privacy.py — лист, только stdlib
@dataclass(frozen=True, slots=True)
class PrivacyPolicy:
    ignore: tuple[str, ...]            # шаблоны в синтаксисе gitignore
    mask: tuple[re.Pattern[str], ...]

@dataclass(frozen=True, slots=True)
class MaskResult:
    text: str
    hits: int

def load_policy(project_root: Path | None, extra_mask: Sequence[str] = ()) -> PrivacyPolicy
def is_ignored(policy: PrivacyPolicy, ref: str) -> bool
def mask(policy: PrivacyPolicy, text: str) -> MaskResult
def guard_messages(policy: PrivacyPolicy, messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]
```

| Правило | Поведение |
|---|---|
| Источник шаблонов | `<project_root>/.cod-doc/llm-ignore`; строки сопоставляются с путями кода (`src/secrets/**`) и с ключами документов в форме `doc:<key>`. Файла нет — список пуст |
| Когда закрыт документ | Любого условия достаточно: метка вне `public`/`internal`/`confidential`; правило `doc:<key>`; правило на путь файла документа или на конец символьной ссылки; файл ведёт за корень проекта; другой закрытый документ на том же файле. Документ без файла правилами путей не закрывается. Одна проверка для чата, куратора, веб-генераторов и эмбеддера — `doc_privacy.doc_gate` / `refusal`; файл с диска проверяет `doc_privacy.file_gate` |
| Встроенные маски (всегда включены) | блоки `-----BEGIN … PRIVATE KEY-----`; `Bearer <токен>`; `sk-…`, `ghp_…`, `AKIA…`; присваивания `*(PASSWORD\|SECRET\|TOKEN\|API_KEY)*=<значение>`; строки подключения с паролем. Замена на `[masked:<вид>]`. Из файла маска применяется до вырезания строк: диапазон внутри блока ключа закрыт, номера строк не сдвигаются |
| Дополнительные маски | `privacy.mask` в `config.yaml` узла |
| Первая линия | `read_tools.py`: `is_ignored(ref)` → тул возвращает `{"refused": "llm-ignore"}`, содержимое не читается; `lens_context.py` исключает такие элементы из пакета |
| Вторая линия | `llm_gateway` прогоняет `guard_messages` по всем сообщениям перед отправкой. Обойти шлюз нельзя: гейт §19.1 |
| Предмет сессии под `llm-ignore` | `open`/`turn_start` → `AssistPrivacyError`; панель показывает причину, сессия не создаётся |
| Учёт | число масок и отказов — в payload события `assist.turn` (`masked`, `refused`) |

Потребители: `assist_service` и `curator_sweep`/`curator_proposers` RFC 28.
Существующие одношаговые вызовы (`ai_text`, `ai_generate`, `comment_service`)
переводятся на `llm_gateway` по ratchet-списку.

`ASSUMPTION:` у проекта на узле есть корневой каталог (он нужен
`code_excerpt`); у проекта без каталога действуют только встроенные маски.
*Проверено:* `project.root_path` — `NOT NULL`, но на узле Гермес рабочей
копии `docs/` может не быть; `load_policy` обязан молча работать на
отсутствующем каталоге.

### 15.5. Аудит

| Событие (`activity_event`) | Автор | Когда | Payload |
|---|---|---|---|
| `assist.opened` | `agent:assist` | создана сессия | `{session_id, lens, target, invoked_by, role}` |
| `assist.turn` | `agent:assist` | ход завершён (одно событие на ход, не на шаг) | `{session_id, turn_no, mode, invoked_by, role, target, read: [{ref, revision}], returned: {stopped, proposals: [...], remarks: n, unconfirmed: n}, tokens_in, tokens_out, masked, refused, node}` |
| `assist.closed` | `agent:assist` | сессия закрыта | `{session_id, closed_by, applied: n, denied: n}` |
| `assist.policy_changed` | `human:<admin>` | смена уровня или лимитов | `{from, to}` |
| события approval | как сейчас (`requested_by="agent:assist"`, `resolved_by=human:<кто>`) | запрос и решение | + `session_id` |
| ревизия и событие сервиса-владельца | применивший (`human:<кто>` или агент с правом) | применение | + `proposed_by: "agent:assist"`, `approval_id` |
| `revision.annotated` | применивший | операция `revision_annotate` | `{revision_id, summary, questions}` |

Это покрывает правило 01 макета: актор, роль, объект, прочитанное,
возвращённое.

Классификация: `agent:assist` → `agent`, `human:*` → `human` средствами
`actor_kind_for_author` без изменений функции. Новых префиксов нет.

Событие с автором `agent:assist` под токеном.

*Поправка ревью (сверено с кодом).* Исходная версия предлагала новый
`request_identity.delegate_scope` в предположении, что у `emit` есть
объектное исключение для `responder`. В коде иначе: `emit(...,
preauthorized=True)` снимает только требование к роли, а сверка `author` с
владельцем токена (`check_author` → `author_allowed`) проходит всегда — это
закреплено коммитом 65d859c6 («preauthorized не снимает сверку author»).
`agent:assist` не принадлежит ни одному токену, поэтому под привязкой запись
упадёт `AccessDeniedError`, а ослаблять `check_author` нельзя.

Механизм для «запись делает сервер, а не владелец токена» уже есть —
`request_identity.suspended()` (сейчас два места: служебный журнал
`access_service` и пересчёт `link` от `author="system"`). Ассистент
становится третьим:

```python
# cod_doc/services/assist_service/turns.py
policy.authorize(...)                     # под привязкой: роль, уровень, объект
with request_identity.suspended():        # дальше пишет сервер
    _write_assist_rows(...)               # local-таблицы assist_*
    approval_service.request_doc_patch(..., requested_by="agent:assist")
    activity_service.emit_for_write(session, pid, "assist.turn", "agent:assist", ...)
```

- Внутри блока — только записи ассистента: свои `local`-таблицы, запрос
  approval и события `assist.*`. Сервисы-владельцы под `suspended()` не
  вызываются: применение предложения идёт в запросе применившего, под его
  привязкой и с его `author` (§10, «автор применённой правки»).
- Фоновая задача хода (`api/jobs.py`) наследует contextvars запроса; блок
  `suspended()` открывается явно, а проверка прав делается в `turn_start`
  синхронно, до постановки хода.
- Докстринг `suspended()` дополняется третьим местом; гейт
  `tests/services/test_suspended_call_sites.py` (AST) держит список
  вызывающих закрытым: `access_service`, `link_service.resolver`,
  `assist_service.turns`/`sessions`.

## 16. Веб

### 16.1. Маршруты

| Метод | Путь | Возвращает |
|---|---|---|
| GET | `/p/{slug}/assist/panel?kind=&ref=&screen=` | фрагмент панели: заголовок, чипы, открытая сессия предмета (если есть), карточка пробелов, композер. Сессию не создаёт |
| GET | `/p/{slug}/assist/gaps?kind=&ref=` | фрагмент счётчика пробелов для кнопки вызова (`hx-trigger="load"`) |
| POST | `/p/{slug}/assist/turn` | поля `kind, ref, sid?, mode, text, reply_to?, selection?, anchor?`; создаёт сессию при необходимости, ставит ход; фрагмент `#assist-live` «ход идёт». Без HTMX — 303 на страницу сессии |
| GET | `/p/{slug}/assist/{sid}/messages?after=<seq>` | новые реплики + OOB-обновление заголовка, чипов, счётчика предложений; пока ход активен — с атрибутом опроса |
| POST | `/p/{slug}/assist/{sid}/turns/{turn_no}/cancel` | обновлённый `#assist-live` |
| POST | `/p/{slug}/assist/{sid}/context` | `add=<ref>` / `remove=<ref>`; фрагмент чипов |
| GET | `/p/{slug}/assist/attach?q=` | результаты поиска для «приложить» (тот же источник, что у палитры `⌘K`) |
| POST | `/p/{slug}/assist/{sid}/proposals/{approval_id}/apply` | карточка предложения в новом состоянии + OOB-обновление затронутого блока страницы |
| POST | `/p/{slug}/assist/{sid}/proposals/{approval_id}/deny` | карточка в состоянии «отклонено» |
| GET / POST | `/p/{slug}/assist/{sid}/proposals/{approval_id}/edit` | форма правки аргументов / результат `apply_edited` |
| POST | `/p/{slug}/assist/{sid}/close` | панель в исходном состоянии |
| GET | `/p/{slug}/assist/{sid}` | полная страница сессии: no-JS, постоянная ссылка, цель результата поиска |
| GET | `/p/{slug}/assist` | список сессий проекта с фильтром по предмету и статусу |
| GET | `/p/{slug}/assist/new?kind=&ref=` | страница с формой первой реплики (no-JS-вход) |
| POST | `/p/{slug}/settings/assist` | форма уровня доступа и лимитов (admin проекта) |

При `access_level = off` все маршруты, кроме `settings/assist`, отвечают 404,
а базовый шаблон не подключает скрипт и не рендерит кнопку.

### 16.2. Анатомия панели и компоненты Ledger

Новые макросы в `templates/web/_ui/ledger.html`, каждый с примером на
`/ui/kit`:

| Часть панели (§03 макета) | Макрос | Содержимое |
|---|---|---|
| Контейнер | `side_panel(id, title, width=420)` — код для `R/Pattern/Side Panel` | `<aside role="complementary">`, фиксирован справа, перекрывает инспектор, документ не сдвигает |
| Заголовок и режим | `segmented(name, options, value)` + `badge` | «Ассистент», режим, права (`read-only` / `draft`); переключатель заблокирован, пока ход активен |
| Контекст | `chip(label, href, removable, tone)` | предмет (не снимается), пакет линзы, приложенное; «приложить» открывает поиск `attach` |
| Карточка пробелов | `callout` | список пробелов и кнопка «Разобрать» — быстрый ход `generate` (или `discuss` при уровне `read`) |
| Тред | `thread_message(author, time, blocks)` | блоки ответа; блок без цитаты — с меткой «не подтверждено» |
| Цитаты | `cite_chip(ref, revision, href)` | под ответом; ссылка на объект с ревизией |
| Уточнение | `choice_group` | варианты кнопками + поле «свой ответ» |
| Предложение | `diff_card(title, diff, state, actions)` | дифф, основание, исключённые блоки, «Применить» / «Отклонить» / «Править»; подпись «ревизия будет от human:<кто>» |
| Замечание (`check`) | `callout(tone=severity)` | текст, ссылка, кнопка «Сгенерировать правку» (быстрый ход `generate`) |
| Действия | `button_row` | `QuickAction` линзы для выбранного режима |
| Композер | `composer(placeholder, modes, shortcut="⌘↵")` | поле, переключатель режима, отправка; `Esc` закрывает панель |

*Поправка ревью (сверено с `templates/web/_ui/ledger.html`).* Макросов
`badge`, `callout`, `button_row` в ките нет. Есть `tag`, `status`, `id_chip`,
`filter_chip`, `banner`, `button`, `kbd`, `row`, `group`, `empty`,
`skeleton`, `page_header`. В таблице выше читать: `badge` → `tag`/`status`,
`callout` → `banner(tone)`, `button_row` → ряд `button`; чип контекста
строится на `id_chip` с кнопкой снятия. Новые макросы ASI-044…ASI-045: `side_panel`,
`chip` (снимаемый), `segmented`, `composer`, `cite_chip`, `diff_card`,
`thread_message`, `choice_group`.

Раскладка: ≥ 900 px — правый док 420 px; < 900 px — нижний лист шириной
100 % и высотой 85 vh с тем же содержимым (CSS-медиа-запрос, разметка одна).
Состояние «открыта/закрыта» хранится в `sessionStorage`, по умолчанию панель
закрыта.

### 16.3. `⌘J` и текущий объект

- `static/cod_doc_assist.js` по образцу `cod_doc_palette.js`: обработчик
  `keydown` на `document` для `Meta+J` / `Ctrl+J` с `preventDefault`;
  в полях ввода срабатывает так же. `⌘↵` отправляет, `Esc` закрывает.
- Текущий объект определяется по разметке, от частного к общему:

| Приоритет | Источник | Пример |
|---|---|---|
| 1 | непустое выделение внутри элемента с `data-anchor` | выделен абзац секции → `section`, `selection`, `anchor` |
| 2 | строка списка в фокусе или с `aria-selected="true"` и `data-assist-kind/ref` | строка очереди куратора → `curator_item` |
| 3 | открытый peek-лист с `data-assist-kind/ref` | задача в листе → `task` |
| 4 | `<main data-assist-kind data-assist-ref>` страницы | `/p/{slug}/questions/Q-12` → `question:Q-12` |
| 5 | `<body data-assist-screen>` | поиск, обзор → `project` |

- Атрибуты ставит сервер: каждый маршрут страницы передаёт в базовый шаблон
  переменную `assist_target`; гейт §19.1 требует её у каждой страницы или
  явной записи в allowlist. Сервер повторно разрешает объект через
  `lens_for` и не доверяет клиенту в правах.
- Скрипт делает `htmx.ajax("GET", "/p/{slug}/assist/panel?…", "#assist-dock")`.
  Контейнер `#assist-dock` есть в базовом шаблоне проекта.
- Риск: в части браузеров `Ctrl+J` открывает загрузки. Дублирующий вход —
  кнопка «Ассистент» в шапке и команда в палитре `⌘K`.

### 16.4. События и обновление

| Событие шины (`/ws/projects/{slug}`) | Payload | Реакция клиента |
|---|---|---|
| `assist.turn_started` | `{session_id, turn_no, mode, requested_by}` | другим участникам, открывшим тот же предмет: «идёт ход участника X» |
| `assist.step` | `{session_id, turn_no, seq, tool, summary}` | `assist:refresh` |
| `assist.turn_done` | `{session_id, turn_no, seq, stopped}` | `assist:refresh` |
| `assist.context_changed` | `{session_id}` | перезагрузка чипов |

Содержимого реплик в событиях нет; источник истины — БД через
`GET …/messages?after=`.

```html
<div id="assist-live"
     hx-get="/p/{{ slug }}/assist/{{ sid }}/messages?after={{ last_seq }}"
     hx-trigger="assist:refresh from:body, every 2s [!window.codDocWs || !window.codDocWs.connected]"
     hx-swap="outerHTML"></div>
```

Атрибут `hx-trigger` с опросом присутствует только при активном ходе; ответ
завершённого хода возвращает `#assist-live` без него. Мост WS → HTMX —
существующий `cod_doc/static/cod_doc_ws.js`: он уже подключается к
`/ws/projects/{slug}` и переводит сообщения в HTMX-события
(`htmx.trigger(row, 'cod_doc:reload-row', …)`). ASI-052…ASI-054 добавляет в него
ветку `assist.*` → `htmx.trigger(document.body, "assist:refresh")` и
выставляет состояние соединения (`window.codDocWs.connected`), которое
читает условие опроса выше. Его же дорабатывает WUI-004.

*Поправка ревью.* Шина событий — в памяти процесса. Ход, запущенный через
MCP (`assist_turn` на демоне `:8801`) или CLI, публикует события в своём
процессе, и веб их не получит. Для таких ходов панель обновляется только
опросом; это штатно, источник истины — БД.

### 16.5. Без JS

- В шапке — ссылка «Ассистент» на `/p/{slug}/assist/new?kind=&ref=`
  (значения из `assist_target`).
- Форма реплики — обычный POST с 303 на `/p/{slug}/assist/{sid}`; пока ход
  активен, страница содержит `<meta http-equiv="refresh" content="3">`.
- Применение и отклонение — обычные формы с 303 на ту же страницу.

### 16.6. Размещение на страницах

- Страница вопроса: вкладка «Тред · N» — реплики `text`/`reply`/`clarify`/
  `proposal` всех сессий вопроса; черновик ADR из предложения рендерится в
  основной колонке карточкой «Черновик ассистента» (кадр 3 макета) с теми же
  кнопками, что `diff_card`.
- Прочие страницы предметов: блок «Сессии» (последние 5 с `summary`).
- Страница «Предложения»: фильтр по источнику `agent:assist`.
- Кнопки «Развернуть документ» и «Применить комментарии» становятся
  быстрыми ходами `generate` линзы `document`; прямая запись удаляется.

## 17. Поверхности

| Действие | CLI | MCP-тул | `agent` | `minimal` | `standard`/`full` | В `READER_TOOLS` |
|---|---|---|---|---|---|---|
| Карточка пробелов | `cod-doc ask gaps <kind>:<ref>` | `assist_gaps` | да | нет | да | да |
| Показать сессию | `cod-doc ask show AS-012 [--steps]` | `assist_get` | да | нет | да | да |
| Список сессий | `cod-doc ask list [--target <kind>:<ref>]` | `assist_list` | да | нет | да | да |
| Уровень и лимиты | `cod-doc ask policy show` | `assist_policy_get` | да | нет | да | да |
| Открыть | `cod-doc ask open <kind>:<ref>` | `assist_open` | нет | нет | да | нет, `ASSIST_TURN_TOOLS` |
| Ход | `cod-doc ask <kind>:<ref> "…" [--mode discuss\|generate\|check]`; `cod-doc ask --session AS-012 "…"`; без реплики — REPL | `assist_turn(project, text, mode, session_id \| target_kind+target_ref, reply_to, wait=True)` | нет | нет | да | нет, `ASSIST_TURN_TOOLS` |
| Отменить ход | `cod-doc ask cancel AS-012` | `assist_turn_cancel` | нет | нет | да | нет, `ASSIST_TURN_TOOLS` |
| Чипы контекста | `cod-doc ask context AS-012 --add <ref> --remove <ref>` | `assist_context_set` | нет | нет | да | нет, `ASSIST_TURN_TOOLS` |
| Закрыть | `cod-doc ask close AS-012` | `assist_close` | нет | нет | да | нет |
| Править и применить | `cod-doc ask apply-edited <approval_id> --args-file …` | `assist_apply_edited` | нет | нет | да | нет |
| Сменить уровень | `cod-doc ask policy set --level draft` | `assist_policy_set` | нет | нет | да | нет |
| Применить / отклонить | `cod-doc approval approve\|deny <id>` (есть) | `approval_resolve` (есть) | — | — | — | — |

- Профиль `agent` получает только чтение без LLM-расхода: `assist_gaps`,
  `assist_get`, `assist_list`, `assist_policy_get`. Этим выполняется «треды
  читают другие агенты» и запрет LLM-расходующих тулов на `agent`.
- `ASSIST_TURN_TOOLS` в `mcp/access_policy.py` — второе объектное
  исключение рядом с `QUESTION_ANSWER_TOOLS`: тул виден `reader`/`responder`,
  а допуск решает `check_assist_turn` в сервисе.
- `assist_turn(wait=False)` возвращает `TurnTicket`; результат читается
  `assist_get`. Внешний агент отвечает на уточнение следующим `assist_turn`
  с `reply_to`.
- `--json` у всех команд — через `click.echo`. `cod-doc ask` в REPL
  показывает уточнение как выбор варианта.
- Паритет: `tests/services/test_assist_mutation_surface_parity.py` над
  `assist_service` (`open`, `turn_start`/`turn`, `cancel`, `close`,
  `context_set`, `apply_edited`, `policy_set`). В allowlist с обоснованием:
  `turn_run`, `recover_interrupted`, `sweep` — внутренние, вызываются
  фоновой задачей и рутиной.
- После добавления тулов: строка семейства `assist` в
  `docs/mcp-integration.md`, `scripts/regen.sh` (счётчики и `_cod-doc`).
- Точки входа, применяющие предложения (веб, MCP, CLI), уже зовут
  `event_wiring.install()`; фоновая задача хода документов не пишет.

## 18. Отказы и деградация

| Отказ | Поведение |
|---|---|
| LLM 400 «Reasoning is mandatory» | `llm_gateway` повторяет с `effort: minimal` (логика `call_lite`), модель помечается в кэше процесса |
| LLM 4xx иное / 5xx | один повтор через 2 с; затем `stopped="error"`, реплика `error` с `retryable=true`, расход уже сделанных вызовов учтён |
| Таймаут вызова (90 с) | один повтор; затем как выше. Общий дедлайн хода — 5 мин, по нему `stopped="error"`, `code="deadline"` |
| Невалидное действие (мусор вместо вызова тула / JSON не по схеме) | одна попытка починки с текстом ошибки; вторая неудача в ярусе `lite` — переход сразу к основной модели; в основном ярусе — `stopped="error"`, `code="protocol"`. Две неудачи транспорта `tools` за сессию переключают её на `json` |
| Текст без действия | трактуется как `answer` с блоками без цитат → весь ответ «не подтверждено» |
| Бюджет исчерпан до хода | `AssistBudgetError` → 200 с фрагментом причины и времени сброса; ход не создаётся |
| Бюджет исчерпан в ходе | `stopped="budget"`; созданные предложения и прочитанное сохраняются |
| База предложения устарела | при применении `expired(stale_base)` (механика approval); карточка: «устарело» и кнопка «Перегенерировать» — быстрый ход `generate` со ссылкой на прежнее предложение |
| Потолок `max_pending` | `propose` отклоняется, модель отвечает текстом; в ленте строка «лимит предложений, примените или отклоните имеющиеся» |
| WS потерян | опрос `every 2s`, пока диспетчер не переподключится; пропущенные события не важны — читается БД |
| Чтение под `llm-ignore` | тул возвращает отказ, модель видит `refused`; шаг записан с `refused`, в ответе источник не цитируется |
| Предмет под `llm-ignore` | `AssistPrivacyError`; панель без композера с причиной |
| Маскировка сработала на втором рубеже | вызов продолжается с замаскированным текстом; `masked` в событии хода |
| Второй ход в той же сессии | частичный уникальный индекс → `AssistBusyError` → 409 и фрагмент «идёт ход участника X · отменить» (отмена доступна автору хода и admin) |
| Гонка двух открытий по одному предмету | уникальный индекс открытой сессии; проигравший повторяет чтение и получает существующую сессию |
| Рестарт узла во время хода | при старте `recover_interrupted`: ходы `queued`/`running` с `heartbeat_at` старше 120 с → `done`, `stopped="interrupted"`, реплика `error` с кнопкой «Повторить» (новый ход с той же репликой). Расход записан пошагово, бюджет точен |
| Предмет удалён во время сессии | подписчик `EntityDeleted`: активный ход получает `cancel_requested`, сессия удаляется |
| Документ переименован / якорь сменён | подписчик переносит `target_ref` в той же транзакции |
| LLM не настроен на узле | `AssistLLMUnavailableError`; панель: карточка пробелов и треды, композер выключен |
| `access_level` сменён на `off` при активном ходе | ход получает `cancel_requested`; панель исчезает при следующей загрузке |

## 19. Тестовая стратегия

### 19.1. Гейты и мета-тесты

| Тест | Что стережёт |
|---|---|
| `tests/services/test_assist_mutation_surface_parity.py` | мутации `assist_service` выставлены в MCP и CLI |
| `tests/services/test_assist_lens_registry.py` | инварианты §14.1; у каждой операции линзы есть запись `CURATOR_OPS`; у каждой линзы есть файл промпта |
| `tests/services/test_assist_read_tools_subset.py` | каждый read-тул сессии входит в `READER_TOOLS` |
| `tests/services/test_assist_no_direct_writes.py` | AST: `assist_service/**` импортирует из пишущих сервисов только `approval_service`, `activity_service`, `curator_ops`; вызовов `session.add` вне собственных репозиториев нет |
| `tests/services/test_llm_single_gateway.py` | AST: `adapter.chat(` и `openai.OpenAI(` в `services/` — только в `llm_gateway.py`; существующие вызовы в ratchet-списке, который может только уменьшаться |
| `tests/services/test_curator_ops_contract.py` | для каждой операции: `head` меняется после записи, `apply` оставляет activity event с переданным автором, устаревшая база даёт `expired(stale_base)` |
| `tests/services/test_assist_protocol_schema.py` | схема §13.4 = схеме в `skills/assist/SKILL.md` и набору функций транспорта `tools` |
| `tests/mcp/test_server_profiles.py` (расширение) | на `agent` из семьи `assist` только четыре тула чтения; ни одного из `ASSIST_TURN_TOOLS` |
| `tests/test_author_prefix_known.py` | AST: строковые литералы `author=`/`requested_by=` в `cod_doc/` имеют префикс из множества, которое знает `actor_kind_for_author`; ловит `ai:` и `assistant:` |
| `tests/api/test_assist_target_on_pages.py` | каждая страница проекта передаёт `assist_target` или записана в allowlist |
| `tests/infra/test_migration_0060_assist.py` | upgrade/downgrade; частичные индексы работают на SQLite и Postgres |
| существующие | `test_sync_registry_complete`, `test_no_new_link_tables`, `test_services_layering`, `test_services_import_cycles`, `test_activity_write_path`, `test_presentation_no_orm_writes`, `test_cli_startup_is_light`, `test_zsh_completion_drift`, `test_profile_counts_prose` |

Поведенческие тесты обязаны включать случаи, которые падают без
соответствующего кода: применение предложения пишет ревизию с автором
применившего; reader получает `AssistAccessError` на чужом вопросе; блок без
цитаты не попадает в тело `adr_create`; секрет из фикстуры отсутствует в
сообщениях, которые получил адаптер; второй `turn_start` в сессии даёт
`AssistBusyError`.

### 19.2. Фейковый адаптер

`tests/_scripted_adapter.py::ScriptedAdapter(LLMAdapter)` — очередь ответов
и журнал полученных запросов. Обязательные элементы сценария:

| Элемент | Назначение |
|---|---|
| вызов функции с валидными аргументами | основной путь `tools` |
| вызов несуществующей функции / аргументы не по схеме | починка и переключение на `json` |
| JSON-действие валидное / невалидное / обёрнутое в текст | транспорт `json` |
| обычный текст без действия | фолбэк «весь ответ не подтверждён» |
| исключение с кодом 400 и текстом «Reasoning is mandatory» | фолбэк шлюза |
| таймаут, 500 | повторы и `stopped="error"` |
| заданный `usage` | бюджет и `stopped="budget"` |
| задержка (`asyncio.Event`) | отмена, конкурентный ход, `interrupted` |
| объявленные `capabilities` и имя модели | выбор транспорта и яруса |
| журнал `messages`/`tools` каждого вызова | проверка маскировки, порядка сборки промпта, набора операций по роли |

### 19.3. Замер на живом корпусе до фазы веба

Скрипт `scripts/assist_bench.py` (вне пакета), запуск на узле с моделями
Гермеса через `cod-doc ask --json`. Набор: 20 открытых вопросов, 10
документов, 5 задач проекта `cod-doc`; на каждый предмет ходы `discuss` и
`generate`, для документов ещё `check`.

| Метрика | Порог входа в фазу веба |
|---|---|
| доля ходов с валидным действием с первой попытки | ≥ 80 % |
| доля ходов с валидным действием после починки | ≥ 95 % |
| доля ходов `stopped ∈ {answered, clarify}` | ≥ 90 % |
| p50 / p95 длительности хода | ≤ 30 с / ≤ 90 с |
| медиана токенов на ход | ≤ 30 000 |
| доля блоков ответа с валидной цитатой | ≥ 70 % |
| доля предложений, чей дифф применяется без `stale_base` и без ошибки операции | ≥ 90 % |
| срабатывания второго рубежа маскировки | 0 на корпусе без секретов |

`ASSUMPTION:` пороги стартовые; владелец утверждает их при приёмке ASI-042…ASI-043.
Заодно калибруются пороги правил пробелов (как у `doc_node_health`) и квоты
§15.3. Отчёт — `docs/system/audit/assist-bench-<дата>.md`. Невыполнение
порогов по транспорту `tools` означает транспорт `json` по умолчанию для
этих моделей в `model_catalog`, а не отмену фазы.

## 20. Пересмотренные фазы и задачи

План `assist-2026-11`, префикс `ASI`, секция на фазу. Заменяет §4 и §8
RFC 37. Ревизия 2026-11-28: задачи §20 первой редакции (34 штуки)
уточнены по коду и раздроблены до 1–4 ч на исполнителя; у каждой задачи
в БД — чек-лист приёмки с тестом, падающим до правки, `affects_files` и
документ проектирования (`task_doc` с ключом `design`). Поправки
проектирования, найденные при постановке, — §22.

### 20.1. Фазы

| Фаза | Задачи | Задач | Часов |
|---|---|---|---|
| A. Общий фундамент LLM | ASI-001…ASI-010 | 10 | 26.5 |
| B. Ядро | ASI-011…ASI-031 | 21 | 72 |
| C. Предложения | ASI-032…ASI-041 | 10 | 33 |
| D. Замер | ASI-042…ASI-043 | 2 | 8 |
| E. Веб | ASI-044…ASI-064 | 21 | 64 |
| F. Остальные линзы и режим `check` | ASI-065…ASI-080 | 16 | 53 |
| G. Поток (V2) | ASI-081…ASI-083 | 3 | 12 |
| Итого | | 83 | 268.5 |

Задача ScriptedAdapter перенесена из ядра в секцию A: на нём тестируется шлюз.
Предпосылка вне плана — STO-022 (`begin_nested()` на SQLite не откатывается):
откат транзакции хода на неё опирается.

### 20.2. Задачи

**Секция A — Общий фундамент LLM**

| ID | Задача | Тип | Приоритет | Ч | Зависит от |
|---|---|---|---|---|---|
| ASI-001 | Implement: llm_privacy — llm-ignore и маскировка секретов перед LLM | feature | medium | 3 | — |
| ASI-002 | Migration: 0059_llm_spend — суточный журнал расхода LLM | migration | medium | 2 | — |
| ASI-003 | Implement: llm_spend — запись расхода и проверка суточных лимитов | feature | medium | 3 | ASI-002 |
| ASI-004 | Refactor: LLMAdapter.chat — параметр reasoning и вызов без тулов | refactor | medium | 2 | — |
| ASI-005 | Test: ScriptedAdapter — сценарный LLM-адаптер для тестов шлюза и хода | test | medium | 2 | ASI-004 |
| ASI-006 | Implement: llm_gateway — единая точка вызова LLM с маской и учётом | feature | high | 4 | ASI-001, ASI-003, ASI-004, ASI-005 |
| ASI-007 | Test: гейт test_llm_single_gateway с ratchet-списком прямых вызовов | test | medium | 1.5 | ASI-006 |
| ASI-008 | Refactor: ai_text.call_lite и предлагатели куратора — через llm_gateway | refactor | medium | 3 | ASI-006, ASI-007 |
| ASI-009 | Implement: context_get для целей question, adr и story | feature | medium | 4 | — |
| ASI-010 | Docs: зарегистрировать решения Q1–Q4 RFC 37, ADR о применении и OQ-1…6 | docs | low | 2 | — |

**Секция B — Ядро**

| ID | Задача | Тип | Приоритет | Ч | Зависит от |
|---|---|---|---|---|---|
| ASI-011 | Migration: 0060_assist — политика, сессии, ходы и реплики ассистента | migration | high | 4 | ASI-002 |
| ASI-012 | Implement: домен ассистента, ошибки, настройки и хранилище строк | feature | medium | 3 | ASI-011 |
| ASI-013 | Implement: assist policy — уровень доступа, матрица ролей, check_assist_turn | feature | high | 4 | ASI-012 |
| ASI-014 | Implement: запись событий assist.* от agent:assist под suspended() и гейт | feature | medium | 2 | ASI-012 |
| ASI-015 | Implement: флаг internal в каталоге скиллов и тексты skills/assist | feature | medium | 3 | — |
| ASI-016 | Implement: реестр линз, разрешение предмета и карточка пробелов | feature | medium | 4 | ASI-012, ASI-015 |
| ASI-017 | Implement: lens_context — пакет контекста линз question и document | feature | medium | 3 | ASI-001, ASI-009, ASI-016 |
| ASI-018 | Implement: read_tools — реестр тулов чтения хода с отказом по llm-ignore | feature | medium | 4 | ASI-001, ASI-009, ASI-016 |
| ASI-019 | Implement: citations — реестр evidence сессии и проверка цитат | feature | medium | 2.5 | ASI-012 |
| ASI-020 | Implement: protocol — схема действия ассистента, разбор и починка (json) | feature | high | 4 | ASI-012, ASI-015 |
| ASI-021 | Implement: транспорт tools, выбор транспорта и ModelInfo.tool_calls | feature | medium | 3 | ASI-018, ASI-020 |
| ASI-022 | Implement: turn_start — проверки, сессия предмета и постановка хода | feature | high | 4 | ASI-003, ASI-012, ASI-013, ASI-014, ASI-016, ASI-021 |
| ASI-023 | Implement: loop и turn_run — два яруса моделей, остановки, событие assist.turn | feature | high | 4 | ASI-006, ASI-017, ASI-018, ASI-019, ASI-021, ASI-022 |
| ASI-024 | Implement: бюджет хода, отмена, heartbeat, recover_interrupted, фоновый запуск | feature | medium | 4 | ASI-023 |
| ASI-025 | Implement: sessions — open, get, list, context_set, close и итог сессии | feature | medium | 4 | ASI-006, ASI-013, ASI-014, ASI-017 |
| ASI-026 | Implement: поиск по итогам сессий, sweep и рутина assist_sweep | feature | medium | 3.5 | ASI-024, ASI-025 |
| ASI-027 | Implement: target_handlers — перенос и удаление сессий по событиям предмета | feature | medium | 2 | ASI-026 |
| ASI-028 | Implement: CLI cod-doc ask — ход, gaps, show, list, policy show | feature | medium | 4 | ASI-024, ASI-025 |
| ASI-029 | Implement: CLI ask — open, cancel, close, context, policy set и REPL | feature | medium | 3 | ASI-028 |
| ASI-030 | Implement: MCP assist_* — тулы чтения, профиль agent и READER_TOOLS | feature | medium | 3 | ASI-025 |
| ASI-031 | Implement: MCP assist_turn и управление, ASSIST_TURN_TOOLS, гейт паритета | feature | medium | 4 | ASI-029, ASI-030 |

**Секция C — Предложения**

| ID | Задача | Тип | Приоритет | Ч | Зависит от |
|---|---|---|---|---|---|
| ASI-032 | Refactor: контракт CuratorOp — preview, ApplyContext, пакет curator_ops | refactor | high | 3 | — |
| ASI-033 | Implement: CURATOR_OPS section_patch и section_add | feature | medium | 3 | ASI-032 |
| ASI-034 | Implement: CURATOR_OPS для вопросов — create, update, option_*, answer | feature | medium | 4 | ASI-032 |
| ASI-035 | Implement: CURATOR_OPS adr_create, adr_update и relate | feature | medium | 3 | ASI-032 |
| ASI-036 | Implement: CURATOR_OPS task_create, task_update, task_add_dependency | feature | medium | 3 | ASI-032 |
| ASI-037 | Implement: CURATOR_OPS для story, scenario, finding и revision_annotate | feature | medium | 3 | ASI-032 |
| ASI-038 | Implement: approval_service — extra, edited_args, допуск слабых ролей | feature | medium | 4 | ASI-032, ASI-033, ASI-034 |
| ASI-039 | Implement: правка и применение предложения на MCP и CLI, автор веб-решения | feature | medium | 3 | ASI-038 |
| ASI-040 | Implement: assist_service.proposals — действие propose создаёт approval | feature | high | 4 | ASI-024, ASI-033, ASI-038 |
| ASI-041 | Implement: строгие цитаты — STRICT_CITE_OPS, dropped_blocks, метка в ответе | feature | medium | 3 | ASI-040, ASI-035, ASI-034 |

**Секция D — Замер**

| ID | Задача | Тип | Приоритет | Ч | Зависит от |
|---|---|---|---|---|---|
| ASI-042 | Implement: scripts/assist_bench.py — прогон набора ходов и отчёт метрик | feature | medium | 4 | ASI-028, ASI-041, ASI-039 |
| ASI-043 | Chore: замер ассистента на моделях узла, отчёт и калибровка порогов | chore | medium | 4 | ASI-042 |

**Секция E — Веб**

| ID | Задача | Тип | Приоритет | Ч | Зависит от |
|---|---|---|---|---|---|
| ASI-044 | Implement: макросы Ledger side_panel, segmented, chip, composer | feature | medium | 3 | — |
| ASI-045 | Implement: макросы Ledger thread_message, cite_chip, choice_group, diff_card | feature | medium | 3 | ASI-044 |
| ASI-046 | Implement: личность веб-сессии для ассистента и допуск assist-POST | feature | medium | 3 | — |
| ASI-047 | Implement: api/jobs.py — фоновые задачи хода и восстановление прерванных | feature | high | 3 | ASI-024 |
| ASI-048 | Implement: стенд браузерных проверок ассистента со ScriptedAdapter | chore | medium | 3 | ASI-020, ASI-024 |
| ASI-049 | Implement: pages/assist.py — панель, пробелы, ход, лента, отмена | feature | high | 4 | ASI-024, ASI-025, ASI-043, ASI-044, ASI-045, ASI-046, ASI-047, ASI-048 |
| ASI-050 | Implement: страницы сессии ассистента и вход без JS | feature | medium | 3 | ASI-049 |
| ASI-051 | Implement: чипы контекста, поиск «приложить» и закрытие сессии в вебе | feature | medium | 3 | ASI-049 |
| ASI-052 | Implement: assist_target, док панели и вход «Ассистент» в base.html | feature | medium | 3 | ASI-049, ASI-050 |
| ASI-053 | Implement: cod_doc_assist.js — ⌘J, текущий объект, выделение, композер | feature | high | 4 | ASI-052, ASI-051 |
| ASI-054 | Implement: события assist.* в cod_doc_ws.js и опрос при потере WS | feature | medium | 2 | ASI-053 |
| ASI-055 | Implement: карточки предложений в ленте — применить, отклонить, править | feature | high | 4 | ASI-040, ASI-041, ASI-053 |
| ASI-056 | Implement: быстрые действия линзы и кнопка «Разобрать» в панели | feature | medium | 2 | ASI-055 |
| ASI-057 | Implement: «Тред» и «Черновик ассистента» на вопросе, блок «Сессии» | feature | medium | 3 | ASI-055 |
| ASI-058 | Implement: фильтр по источнику на странице «Предложения» | feature | low | 3 | ASI-055 |
| ASI-059 | Implement: страница настроек ассистента проекта — уровень и лимиты | feature | medium | 3 | ASI-013, ASI-046, ASI-052 |
| ASI-060 | Implement: состояние off и деградация панели без LLM и бюджета | feature | medium | 3 | ASI-059, ASI-057 |
| ASI-061 | Implement: корзины llm_spend на странице расходов проекта | feature | low | 2 | ASI-003, ASI-013 |
| ASI-062 | Refactor: «Развернуть документ» → быстрый ход generate, без прямой записи | refactor | medium | 3 | ASI-056 |
| ASI-063 | Refactor: «Применить комментарии» → быстрый ход generate через approval | refactor | medium | 4 | ASI-062, ASI-033 |
| ASI-064 | Test: сквозная браузерная проверка секции E агентом ui-verify | test | medium | 3 | ASI-056, ASI-057, ASI-054, ASI-060, ASI-063 |

**Секция F — Остальные линзы и режим `check`**

| ID | Задача | Тип | Приоритет | Ч | Зависит от |
|---|---|---|---|---|---|
| ASI-065 | Implement: линза section — пакет контекста, пробелы, быстрые действия | feature | medium | 3 | ASI-016, ASI-018, ASI-024 |
| ASI-066 | Implement: линза task — пакет контекста, пробелы, быстрые действия | feature | medium | 3 | ASI-016, ASI-018, ASI-024, ASI-035, ASI-036, ASI-037 |
| ASI-067 | Implement: ассистент в шторке peek и вход по выделению и заголовку секции | feature | medium | 4 | ASI-065, ASI-066, ASI-056, ASI-057 |
| ASI-068 | Implement: линза plan — декомпозиция, критический путь, пробелы | feature | medium | 3 | ASI-016, ASI-018, ASI-024, ASI-035, ASI-036, ASI-037 |
| ASI-069 | Implement: линза story — критерии, покрытие, задачи по истории | feature | medium | 3 | ASI-009, ASI-016, ASI-018, ASI-024, ASI-035, ASI-036, ASI-037 |
| ASI-070 | Implement: линза adr — альтернативы, последствия, соседние решения | feature | medium | 3 | ASI-009, ASI-016, ASI-018, ASI-024, ASI-035, ASI-036, ASI-037, ASI-041 |
| ASI-071 | Implement: ассистент на страницах плана, истории, ADR; замена формы задач | feature | medium | 3 | ASI-068, ASI-069, ASI-070, ASI-067 |
| ASI-072 | Implement: линзы finding и curator_item — предмет, контекст, операции | feature | medium | 4 | ASI-016, ASI-018, ASI-024, ASI-035, ASI-036, ASI-037 |
| ASI-073 | Implement: очередь куратора на странице «Предложения» с входом в ассистента | feature | medium | 4 | ASI-072, ASI-067, ASI-058 |
| ASI-074 | Implement: линза revision — дифф, события интервала, задетые якоря | feature | medium | 3 | ASI-016, ASI-018, ASI-024, ASI-035, ASI-036, ASI-037 |
| ASI-075 | Implement: страница ревизии с диффом, пояснениями и входом в ассистента | feature | medium | 3 | ASI-074, ASI-067 |
| ASI-076 | Implement: линза project — глобальный вход с любого экрана | feature | medium | 3 | ASI-016, ASI-018, ASI-024, ASI-025, ASI-072 |
| ASI-077 | Implement: assist_target на всех страницах проекта и гейт страниц | feature | medium | 4 | ASI-076, ASI-071, ASI-073, ASI-075 |
| ASI-078 | Implement: режим check — детерминированные замечания document и question | feature | high | 4 | ASI-024, ASI-016, ASI-028 |
| ASI-079 | Implement: детерминированные проверки check для plan, revision, adr, section | feature | medium | 3 | ASI-078, ASI-068, ASI-070, ASI-074, ASI-065 |
| ASI-080 | Implement: замечания check в ленте и кнопка «Сгенерировать правку» | feature | medium | 3 | ASI-078, ASI-056, ASI-067 |

**Секция G — Поток (V2)**

| ID | Задача | Тип | Приоритет | Ч | Зависит от |
|---|---|---|---|---|---|
| ASI-081 | Implement: stream_chat в OpenAICompatAdapter с фрагментами аргументов и usage | feature | low | 4 | ASI-043 |
| ASI-082 | Implement: поток финального ответа в шлюзе и цикле хода, концентратор чанков | feature | low | 4 | ASI-081, ASI-024, ASI-041 |
| ASI-083 | Implement: SSE-маршрут хода и потоковый показ блоков ответа в панели | feature | low | 4 | ASI-082, ASI-055, ASI-054 |

### 20.3. Связанные открытые задачи

| Задача | Решение | Куда |
|---|---|---|
| ADO-114 (сайдбар документа: оценка, стиль, готовность) | поглощена | ASI-078…ASI-080, режим `check` линзы `document` |
| ADO-147 (история: генерация задач как помощник) | поглощена | ASI-068…ASI-071, линза `story` |
| WUI-005 (peek-лист: правка документов, комментарии, AI expand) | остаётся; часть «AI expand» поглощена | лист объявляет `data-assist-*` (ASI-065…ASI-067), отдельной AI-кнопки в листе нет |
| ADO-117 (генерация документа: выбор контекстных документов) | остаётся; использует общий компонент | поиск «приложить» из ASI-052…ASI-054 переиспользуется формой генерации |
| ADO-118 (шаблон намерения на `DocumentType`) | остаётся | линза `document` читает шаблоны, когда они появятся |
| WUI-004 (живое обновление по WS) | остаётся; зависит от ASI-052…ASI-054 | общая ветка в `cod_doc_ws.js` |
| ADO-108 (Mermaid: починка диаграммы через LLM) | остаётся | вызов обязан идти через `llm_gateway` (ratchet ASI-004…ASI-008) |
| ACU-014 (включение `curator_sweep`, `curator_auto`) | остаётся; добавить зависимость | `curator_auto` включается после ASI-004…ASI-008: до него фоновые вызовы идут без приватности и суточного лимита |
| ACU-015 (документация RFC 28, аудит закрытия) | остаётся; расширить | описать `llm_privacy`, `llm_spend`, корзину `curator`; операции RFC 28 §3.6 — ссылкой на ASI-032…ASI-034 |
| DEBT-017 (номер 37 в плане `web-accounts-2026-10`) | остаётся | не связана с ассистентом |

### 20.4. Задача вне плана: авторы `ai:`

Отдельная задача (префикс `DEBT`, номер при создании), не ждёт RFC:

| Что | Где |
|---|---|
| `author="ai:expand"` → `agent:expand` | `cod_doc/api/web/pages/docs.py:1462` |
| `author="ai:apply-comments"` → `agent:apply-comments` | `cod_doc/api/web/pages/comments.py:271` |
| Гейт `tests/test_author_prefix_known.py` | падает до правки на обоих местах, проходит после |
| Регрессионный тест | запись через каждый из двух маршрутов даёт `actor_kind == "agent"` |
| Бэкфилл | *Проверено:* `activity_event.actor_kind` — хранимая колонка (`infra/models/activity.py:47`). Миграция данных переписывает `actor_id` и `actor_kind` у событий с префиксом `ai:` и `author` у их ревизий |

После ASI-062…ASI-063 оба маршрута перестают писать напрямую, гейт остаётся.

Задачи вне плана (план `tech-debt`, секция E):

| Задача | Тип | Ч | Зависит от |
|---|---|---|---|
| Bug: авторы ai:expand и ai:apply-comments классифицируются как human | bug | 2 | — |
| Migration: бэкфилл авторов ai:* в revision и activity_event | migration | 2 | <DEBT-AI-a> |

## 21. Открытые вопросы за владельцем

| # | Вопрос | Варианты | Рекомендация |
|---|---|---|---|
| OQ-1 | Реплики людей в треде без вызова модели. Вкладка «Тред · 6» макета читается и как диалог с ассистентом, и как обсуждение между людьми | (а) тред = только диалог с ассистентом; (б) реплика `note` без LLM в том же треде; (в) отдельная сущность обсуждения, расширение `comment_service` на вопросы | (а) в V1. Вариант (б) превращает `local`-таблицу в носитель решений людей, которые должны реплицироваться; обсуждение между людьми — отдельный RFC по варианту (в) |
| OQ-2 | Репликация тредов на ноутбуки-реплики | (а) всё `local`, тред читается с узла через MCP/веб; (б) `summary` закрытых сессий — `authored`; (в) сессии и реплики — `journal` | (а). Пересмотреть, если появится второй узел с LLM или работа офлайн с тредами |
| OQ-3 | Оплата ходов `reader`/`responder` | (а) квота 30 000 токенов в сутки на участника из бюджета проекта (заложено); (б) ходы только writer+; (в) отдельный бюджет проекта на не-writer | (а), значение утвердить по ASI-042…ASI-043 |
| OQ-4 | Строгость `actor_kind_for_author` к неизвестному префиксу | (а) оставить `human`, полагаться на гейт литералов; (б) возвращать отдельный вид `unknown`; (в) падать с ошибкой | (а) сейчас, (в) отдельной задачей после чистки `ai:` — гейт литералов не видит авторов, пришедших извне через токен |
| OQ-5 | Видимость сессий линзы `project` (без предмета) | (а) всем участникам, как остальные (заложено); (б) только автору и admin | (а): транскрипт — рабочий материал проекта (§3.10 RFC 37); (б) потребует фильтра по автору во всех выборках и в FTS |
| OQ-6 | Пороги §19.3 как условие входа в фазу веба | (а) жёсткий блок фазы E; (б) пороги определяют только транспорт по умолчанию, фаза E идёт в любом случае | (а) для «валидное действие после починки» и p95; остальные — (б) |

## 22. Уточнения проектирования при постановке задач (2026-11-28)

Найдено при сверке §9–§21 с кодом `main` @ 796aa672 во время постановки
задач плана `assist-2026-11`. Каждая строка — расхождение проекта с кодом и
принятое решение; решение заложено в задачи §20. Где строка противоречит
§9–§21, действует строка.

### 22.1. Секции A–B

| Где | Проблема | Решение | Основание |
|---|---|---|---|
| RFC 37 §15.4 (источник шаблонов llm-ignore) | Файл `<project_root>/.cod-doc/llm-ignore` на узел с LLM не попадает: каталог `.cod-doc/` целиком в `.gitignore`, а на Гермесе каталог проекта — снапшот, а не клон. Первая линия приватности на основном узле была бы пустой, и это не было бы заметно. | `llm_privacy.load_policy(project_root, *, extra_ignore, extra_mask)` принимает шаблоны из двух источников; добавлен `Config.privacy.ignore: {слаг: [шаблоны]}` в конфиге узла (ASI-001). Корень проекта сервисы берут из `ProjectModel.root_path` (как `question_service/verify.py:205`). Окончательный носитель шаблонов — вопрос владельцу. | .gitignore:13; cod_doc/config.py:140-145 (комментарий у repo_url: «на узле (Гермес) каталог проекта — снапшот, а не клон») |
| RFC 37 §15.4 (маски) и §11.2 («llm_privacy — только stdlib») | Выражения для AWS/GitHub/Slack/PEM/JWT уже есть в `sensitivity_scanner`; RFC заводит второй набор тех же регулярных выражений. Метка документа `sensitivity=restricted` в слое приватности не учтена вовсе: restricted-документ не реплицируется, но ушёл бы в облачную модель. | ASI-001 импортирует выражения из `sensitivity_scanner` (публичный кортеж `SECRET_PATTERNS`); `read_tools`, `lens_context` и `turn_start` отказывают по `sensitivity == 'restricted'` с причиной `restricted` (ASI-017, ASI-018, ASI-022). Допустимость `confidential` — вопрос владельцу. | cod_doc/services/sensitivity_scanner.py:47-51; cod_doc/infra/sync_registry.py (решение 12: restricted — local) |
| RFC 37 §11.2, §15.3 (llm_gateway пишет llm_spend после каждого вызова) | Шлюз не может сам открывать транзакцию учёта: ход ассистента обязан писать расход отдельной короткой транзакцией, а прогон куратора идёт внутри пишущей транзакции рутины — вторая сессия на том же файле SQLite даёт `database is locked`. Сигнатуры шлюза в RFC нет. | Шлюз не принимает сессию: учёт — через `GatewayContext.spend: Callable[[Usage], None]`; `llm_spend.recorder(factory, …)` — своя транзакция (ассистент), `llm_spend.record(session, …)` — транзакция вызывающего (куратор). ASI-003, ASI-006, ASI-008. | cod_doc/services/routine_service.py:556-557 (OWN_TRANSACTION_CHECKS); cod_doc/services/curator_sweep_service.py:225-247 |
| RFC 37 §11.2, §18 (фолбэк «Reasoning is mandatory» в шлюзе поверх LLMAdapter) | `LLMAdapter.chat` не принимает параметров рассуждений (`extra_body`), поэтому перенос логики `call_lite` в шлюз поверх адаптера невозможен без изменения протокола. `OpenAICompatAdapter.chat` всегда шлёт `tools` и `tool_choice='auto'`, включая пустой список — транспорт `json` и итог сессии (`tools=[]`) упали бы на провайдере. | ASI-004: параметры `reasoning: Literal['off','minimal'] \| None` и `response_format` в протоколе и трёх адаптерах; пустой `tools` не отправляется. | cod_doc/agent/adapters/base.py:131-141; cod_doc/agent/adapters/openai_compat.py:68-74; cod_doc/services/ai_text.py:387-413 |
| RFC 37 §18 («LLM 4xx/5xx — один повтор через 2 с») | Адаптер уже повторяет 429/5xx/сетевые ошибки до 4 раз с задержками 2/4/8 с и превращает 400 в `LLMError(retryable=False, status_code=400)`. Повтор в шлюзе удвоил бы число попыток (до 8 вызовов на один шаг). | Шлюз добавляет только таймаут вызова с одним повтором и фолбэк рассуждений; повторы по статусу остаются в адаптере (ASI-006). | cod_doc/agent/retry.py:107-140; cod_doc/agent/adapters/openai_compat.py:78 |
| RFC 37 §11.2 (вызовы LLM синхронные/асинхронные) | Существующие вызовы LLM синхронные (`openai.OpenAI`), адаптер — асинхронный. RFC не говорит, как синхронные потребители (куратор, `doc_node_intent`, sync-тулы MCP в потоке цикла событий) зовут шлюз. | `llm_gateway.chat` (async) и `chat_sync` (запуск в рабочем потоке с переносом contextvars, свежий адаптер на вызов). ASI-006; перевод `call_lite` — ASI-008. | cod_doc/services/ai_text.py:89,171,301,383; cod_doc/services/curator_sweep_service.py:430-440; cod_doc/agent/adapters/openai_compat.py:48 |
| RFC 37 §13.3 (`close(summarize=True)` зовёт `llm_gateway.lite`) | Синхронная функция с вызовом LLM внутри транзакции нарушает правило §13.1 («во время сетевого вызова LLM транзакция не открыта») и блокирует поток цикла общего демона MCP на время вызова. | Разделено: `async summarize(...) -> str \| None` без открытой транзакции и детерминированный `close(..., summary=...)` (ASI-025). | RFC 37 §13.1 (абзац «Транзакции»); cod_doc/mcp/tools/_db.py (общий демон для всех харнессов) |
| RFC 37 §13.2, §18 (heartbeat и `recover_interrupted`) | Heartbeat обновляется на шаге цикла, а между шагами — вызов LLM до 90 с + повтор + задержки `with_retry`: живой ход превышает порог 120 с и был бы признан прерванным. Кроме того, `recover_interrupted` вызывается только при старте веб-сервера: на узле, где ход запущен из CLI/MCP и процесс убит, сессия остаётся заблокированной частичным индексом навсегда. Исполнение, проигравшее гонку с восстановлением, продолжило бы писать в завершённый ход. | ASI-024: отдельная задача-тикер heartbeat раз в 30 с; ASI-022: `turn_start` восстанавливает зависший ход своей сессии на входе; ASI-023: claim хода условным `UPDATE … WHERE status='queued'` и проверка `status='running'` перед каждым пишущим блоком. | RFC 37 §13.1, §18; cod_doc/agent/retry.py:107 (до 14 с задержек); DDL ux_assist_turn_active |
| RFC 37 §11.2, §13.1 (`cod_doc/api/jobs.py` — реестр фоновых задач хода) | Фоновый запуск нужен и MCP-демону (`assist_turn(wait=False)`, §17), а `mcp/` не может импортировать `api/`. Размещение реестра в `api/` оставило бы `wait=False` без исполнителя до фазы веба. | Реестр — `cod_doc/services/assist_service/background.py` (stdlib, по образцу `event_bus._BACKGROUND_TASKS`), ASI-024; `api/jobs.py` не создаётся, ASI-046…ASI-051 подключает `background.shutdown` и `recover_interrupted` к lifespan. | RFC 37 §17 (строка «Ход»); слои CLAUDE.md (presentation → services) |
| RFC 37 §12.3 («события assist.* реплицируются как journal») | Событие уезжает только с `scope_kind` из известных реестру множеств; собственная область (`assist_session`) сделала бы все события ассистента локальными. Область события в RFC не задана. | Область события — область предмета сессии (`question`, `doc`, `section`, `task`, …), для `project`/`curator_item`/`revision` — `project`; `assist.policy_changed` — `project`. Событие видно в ленте предмета и проходит гейт `restricted` документа (ASI-014). | cod_doc/infra/sync_registry.py:488-495 (_local_event), :299-327 (_DOC_EVENT_SCOPES, _PLAIN_EVENT_SCOPES) |
| RFC 37 §12.2 (DDL) и §19.1 (гейты миграции) | (1) DDL записан типами SQLite (`TEXT`-время, `INTEGER`-флаг, JSON в `TEXT`) — в репозитории `DateTime(timezone=True)`, `Boolean`, `JSON`. (2) `assist_session` с парой `target_kind` + `target_uid` роняет гейт REL-008 `test_no_new_link_tables` (детектор `<x>_kind` + `<x>_uid`). (3) Каждая миграция обязана иметь запись в `sync_epochs.MIGRATIONS` — RFC её не упоминает. (4) «Частичные индексы работают на SQLite и Postgres»: Postgres в CI не поднимается, исполняемой проверки нет. | ASI-002/006a: типы по конвенции моделей; запись `assist_session` в `ALLOWLIST` с обоснованием (прецедент `sync_op`); записи `0059_llm_spend: False`, `0060_assist: False`; для Postgres — проверка компиляции DDL под диалект и именованные ограничения для `is_unique_violation`. | cod_doc/infra/models/approvals.py:50-57; tests/infra/test_no_new_link_tables.py:61-68; cod_doc/infra/sync_epochs.py (MIGRATIONS); .github/workflows/ci.yml (нет сервиса postgres) |
| RFC 37 §11.3 и строка ASI-008 («флаг internal в skill_matcher») | Каталог скиллов читают пять потребителей через `core/skills.iter_skill_records`; `agent_capabilities` матчер не зовёт. Фильтр в `skill_matcher` не скрыл бы `assist` из меню и сломал бы потолок 4 КБ (запас ~4 байта). | Фильтр в источнике: `iter_skill_records(include_internal=False)`, `get_skill_record(..., include_internal=False)`, та же проверка в `skill_service.get_skill_body` (ASI-015). | cod_doc/core/skills.py:65; cod_doc/mcp/tools/agent_tools.py:109-115; cod_doc/services/skill_service.py:56,117; tests/test_agent_profile.py:186-190 |
| RFC 37 §11.2 (`protocol.py` зависит от `jsonschema`), §13.4 («починка по образцу curator_proposers._choose») | `jsonschema` нет в зависимостях проекта. `_choose` попытки починки не делает — он возвращает отказ; а его извлечение JSON (`re.search(r'\{.*\}')`) ломается на двух объектах в ответе. | Схема действий — pydantic v2 (уже зависимость): валидация, JSON-схема для промпта и для функций транспорта `tools` из одних моделей; свой сканер JSON-объектов; починка реализуется в цикле хода (ASI-020, ASI-023). | pyproject.toml (dependencies — пакета нет); cod_doc/services/curator_proposers.py:94-116 |
| RFC 37 §13.4 / §19.1 (`test_assist_read_tools_subset`: каждый read-тул входит в READER_TOOLS) | `code_excerpt` — не MCP-тул, в `READER_TOOLS` его нет; гейт в формулировке RFC невыполним. Кроме того, тела MCP-тулов чтения сериализуют ответ в слое `mcp/`, который `services/` импортировать не вправе. | `INTERNAL_READ_TOOLS = {'code_excerpt'}` с обоснованием в гейте; read-тулы зовут сервисные функции и сериализуют результат сами, текстом для промпта (ASI-018). | cod_doc/mcp/access_policy.py:30-108; cod_doc/services/question_service/verify.py:195; tests/services/test_services_layering.py |
| RFC 37 §14.1 (гейт: каждая операция линзы есть в CURATOR_OPS) при фазировке §20 | Линзы `question` и `document` объявляются в фазе B, а записи `CURATOR_OPS` для их операций появляются в фазе C (ASI-032…ASI-034/016). Гейт реестра в формулировке RFC красный всю фазу B. | Храповик `PENDING_OPS: {операция: задача}` в гейте реестра, обязан стать пустым после ASI-035…ASI-037 (ASI-016). Действие `propose` в фазе B не входит в набор разрешённых: `LoopDeps.propose = None` (ASI-023). | RFC 37 §20.2 (ASI-008 в секции B, ASI-015/016 в секции C); cod_doc/services/curator_ops.py (текущие операции) |
| RFC 37 §15.2 (`check_assist_turn`, «роль берётся из request_identity»), §15.1 (столбец «platform admin») | Роль привязки снаружи не читается (`_Binding.role` приватна). `turn_start` пишет `requested_by=author` без `emit`, поэтому сверка автора с токеном (`check_author`) не выполнилась бы — reader мог бы назвать чужого автора. Роли «platform admin» в коде нет. | ASI-013: `request_identity.current_role()`, `owns()`, `check_assist_turn`; `policy.caller_from_request(author)` зовёт `check_author`; «platform admin» = локальный вызов без привязки (`role=None`) и правка конфига узла. | cod_doc/services/request_identity.py:98-106,164-180,204-216; cod_doc/services/access_service.py (ролей платформы нет) |
| RFC 37 §15.5 (блок suspended() вокруг `_write_assist_rows`, список вызывающих turns/sessions) | `check_write` срабатывает только внутри `activity_service.emit`; запись `local`-таблиц под `suspended()` не нужна, а широкий блок исполняет лишний код без привязки. Список вызывающих из двух модулей растёт с каждым новым модулем ассистента (`proposals`). | Один модуль `assist_service/audit.py`: `emit()` (только `assist.*`) и `as_assistant()` для запроса approval; гейт `test_suspended_call_sites` держит три файла (ASI-014). | cod_doc/services/activity_service.py:130-135; cod_doc/services/request_identity.py:122-139 |
| RFC 37 §17 (CLI `cod-doc ask <kind>:<ref> "…"`, гейт паритета по `turn_start`, `cancel`, `context_set`), §13.3 (`list`, `AssistConfig`, `policy_set(... = None)`) | (1) Позиционный предмет на уровне click-группы с подкомандами конфликтует с разбором подкоманд. (2) Сканер паритета находит мутации по вызову `activity_service.emit*` в том же файле; `turn_start`, `cancel`, `context_set` событий не пишут, а эмит ассистента идёт через другой модуль — детектор их не видит. (3) Имя `list` затеняет встроенный тип; `AssistConfig` не определён; `None` в `policy_set` не различает «не менять» и «сбросить». | Каноническая команда `ask turn` + сокращение через `Group.resolve_command` (ASI-028); явный список мутаций и распознавание `audit.emit` в спеке гейта (ASI-031); `list_sessions`, `Config.assist: AssistSettings`, сентинел `UNSET` (ASI-012, ASI-013, ASI-025). | tests/services/_surface_parity.py:52-62 (AUDIT_WRITE_CALLS), :94-99; cod_doc/config.py:170 (плоский Config) |
| RFC 37 §12.5 (FTS-вид `assist`), §3.4 (правила пробелов документа) | (1) `search_service.reindex_all` стирает индекс проекта и пересобирает его из шести видов — строки нового вида пропали бы при первом `cod-doc reindex`; список scope продублирован в CLI. (2) Правило «раздел, обязательный для типа, отсутствует» опирается на `doc_type_guides`, где есть только текст-подсказка `guide_for`, машинного перечня разделов нет. | ASI-026: вид `assist` в `_VALID_SCOPES`, в `reindex_all` и в `click.Choice`; ASI-016: правило обязательных разделов отложено до ADO-118, «число без ссылки» и «принятый ADR вне связей» перенесены в режим `check` (ASI-078…ASI-080). | cod_doc/services/search_service.py:81,159,477-497; cod_doc/cli/cmd_search.py:27; cod_doc/services/doc_type_guides.py:318 |
| RFC 37 §19.1 (пути тестов), §17 (assist_close для слабых ролей), §13.4 (переключение на json) | (1) `tests/mcp/test_server_profiles.py` не существует — файл `tests/test_server_profiles.py`; состав `AGENT_TOOLS` дополнительно закреплён в `tests/test_agent_profile.py` (ровно 8 имён). (2) §15.1 разрешает `responder` закрыть свою сессию, §17 не включает `assist_close` ни в `READER_TOOLS`, ни в `ASSIST_TURN_TOOLS`. (3) §13.4 говорит «две подряд невалидные функции», §18 — «две неудачи за сессию». | Пути исправлены в задачах ASI-030/b; для слабых ролей закрытие через MCP недоступно (решение в пользу §17, ASI-031); счётчик неудач транспорта — за сессию, без сброса (ASI-021). | tests/test_server_profiles.py; tests/test_agent_profile.py:40-58; RFC 37 §15.1/§17/§13.4/§18 |

### 22.2. Секции C–D

| Где | Проблема | Решение | Основание |
|---|---|---|---|
| RFC 37 §10 «Автор применённой правки», §14.3 (`apply_as: "resolver"`), ASI-017 | RFC вводит флаг `payload.apply_as == "resolver"`, при котором `resolve` передаёт в `CuratorOp.apply` `author=resolved_by`, и утверждает, что для куратора поведение не меняется. В коде `resolve` передаёт `resolved_by` всегда, для любого `doc_patch`; тест это закрепляет. Флаг ничего не переключает, а приёмка ASI-038…ASI-040 «ревизия с автором применившего» не падает до правки. | Флаг `apply_as` не вводить. Падающий-до-правки тест ASI-038…ASI-040 — на происхождение (`proposed_by`/`session_id` в `approval.resolved`, `reason` ревизии) и на `extra`, а не на автора. | cod_doc/services/approval_service.py:470; tests/services/test_curator_ops_applier.py:142 |
| RFC 37 §15.1 (responder/reader применяют `question_answer` сами), §17 | `approval_service.resolve` эмитит `approval.resolved` без `preauthorized` — под токеном роли ниже writer `check_write` отклонит решение ещё до операции. MCP-тул `approval_resolve` не входит ни в `READER_TOOLS`, ни в `QUESTION_ANSWER_TOOLS` и дополнительно эмитит второе событие `approval.resolved` без `preauthorized`. В вебе путь `/proposals/{id}/approve` не входит в `_ANSWER_WRITE`, а объектной проверки под веб-сессией нет (веб не делает `request_identity.bind`). | ASI-038: `resolve` вычисляет `preauthorized` через `check_question_answer` для операций `question_answer`/`question_option_add`. ASI-039: `approval_resolve` в `QUESTION_ANSWER_TOOLS`, удалить дублирующий `emit` в туле. Для веба (секция E, ASI-055…ASI-058): маршрут применения в панели обязан сам проверять операцию и владельца вопроса до вызова `resolve` и быть добавлен в `web_access` отдельным правилом; без этого responder в вебе применить ответ не сможет. | cod_doc/services/approval_service.py:450-459; cod_doc/mcp/tools/approval_tools.py:199-209; cod_doc/mcp/access_policy.py:113; cod_doc/api/web_access.py:53; cod_doc/api/auth.py:324 |
| RFC 37 §14.3 `apply_edited`, §13.3 (`assist_service.apply_edited`), §17 (`assist_apply_edited`, `cod-doc ask apply-edited`), §19.1 (паритет) | `apply_edited` описан как `deny("superseded: edited")` + прямой вызов `CuratorOp.apply` из `assist_service` с оговоркой «такой отказ не включает 30-дневное подавление». Подавление не читает комментарий (цикл по статусам `pending`/`denied`), то есть потребовался бы спецслучай в `request_doc_patch`; правленая запись прошла бы мимо approval (нет записи о применённых аргументах); `assist_service` вызывал бы запись сервиса-владельца, что противоречит собственному гейту §19.1 «ассистент не пишет сам». | `approval_service.resolve(..., edited_args=…)`: один approval, статус `approved`, `payload.applied_args`/`applied_diff`, та же проверка устаревания, предмет менять нельзя (`CuratorOp.subject_keys`). Поверхности — существующие `approval_resolve(edited_args=…)` и `cod-doc approval approve --args-file`. Из §13.3, §17 и списка паритета `apply_edited`/`assist_apply_edited`/`ask apply-edited` убрать (минус один тул в каталоге, ASI-028…ASI-029/014). | cod_doc/services/approval_service.py:318-331; RFC 37 §19.1 `test_assist_no_direct_writes` |
| RFC 37 §14.3, строка `section_add` (head = головная ревизия документа) | `doc_service.add_section` пишет ревизию `SECTION` новой секции; ревизий `DOCUMENT` при изменении состава секций не пишется (меняется только `document.last_updated`). Голова документа после добавления секции прежняя: устаревание по ней не сработает, контрактная проверка «head меняется после записи» (§19.1) упадёт. | `head` у `section_add` — токен оглавления `toc:<sha256 упорядоченного списка якорей>`; в `CuratorOp` вводится `head_kind ∈ revision\|token\|none`, контрактный тест параметризуется по нему (ASI-032/b). | cod_doc/services/doc_service.py:468-479 |
| RFC 37 §14.3, строки `finding_dismiss` и `revision_annotate`; §19.1 `test_curator_ops_contract` | У находок ревизий нет вовсе — «head = статус находки» не `revision_id`; у `revision_annotate` и всех создающих операций головы нет. Формулировка гейта «для каждой операции: head меняется после записи» невыполнима для 6 из 20 операций. Событие `revision.annotated` с областью `revision` было бы `local` для sync и не попало бы в ленту сущности. | `head_kind`: `token` для `finding_dismiss` (`finding:<status>`), `none` для создающих и `revision_annotate`; гейт проверяет смену головы только при `head_kind != none`. `revision.annotated` пишется в области сущности ревизии (`scope_kind`/`scope_id` владельца), `revision_id` — в payload. | cod_doc/services/finding_service/queries.py:277-286; cod_doc/infra/sync_registry.py:299-312, 489-496 |
| RFC 37 §14.3 (`question_create` → `relate(question → предмет, about)`), §12.4 | До фазы C RFC 39 рёбра вопроса живут в двух хранилищах. `relate` пишет в `relation`; `question_service.linked_questions`, блок «вопросы» на странице документа и карточке задачи, `open_questions_for_context` и проверка `question_link` куратора читают только `open_question_link`. Вопрос, созданный ассистентом и привязанный через `relate`, на странице предмета не появится. | `question_create` привязывает предмет через `question_service.link(relation=ABOUT)` (как MCP `question_create(links=…)`); `relation_service.relations` это ребро читает. Переключение на `relate` — после фазы C RFC 39. `adr_create → resolves → question` остаётся через `relate` (страница вопроса читает граф). | cod_doc/services/question_service/links.py:193-230; cod_doc/api/web/pages/docs.py:1365; cod_doc/api/web/task_detail.py:180; cod_doc/services/relation_service/read.py:7-8; cod_doc/mcp/tools/question_tools.py:77-78 |
| RFC 37 §10/§15.5 («ревизия и событие сервиса-владельца + proposed_by, approval_id в payload») | У `revision` нет payload (есть `reason`), payload событий сервисов-владельцев задан их кодом и параметра для дополнительных полей нет; `adr_service.create` и `relation_service.relate` не принимают даже `reason`. Дописать `proposed_by` в событие владельца нельзя без правки всех 12 сервисных функций. | Происхождение несут: `revision.reason` (`doc_patch <id8>: <op> (предложил agent:assist)` через `ApplyContext.reason`, где сервис принимает `reason`) и payload `approval.resolved` (`op`, `proposed_by`, `session_id`, `edited`); `resolve()` возвращает `revision_id`. Строку §15.5 исправить. | cod_doc/services/doc_service.py:569-588; cod_doc/services/adr_service.py:156-169, 205-213; cod_doc/services/relation_service/edges.py:304-313 |
| RFC 37 §13.4 (схема `propose.proposals[].body_blocks`), §10 «Утверждение без источника» | `body_blocks` — один список блоков на предложение, а у `adr_create`/`adr_update` четыре текстовых поля (`context`, `decision`, `alternatives`, `consequences`). Правило «тело собирается из `body_blocks`» не определяет, в какое поле идёт блок; не определено и поведение, когда отброшены все блоки обязательного поля. | `body_blocks` — объект «имя поля → блоки»; `STRICT_CITE_OPS` — отображение операции в `StrictSpec(fields, required)`; строгое поле прямо в `args` отклоняется; пустое обязательное поле (`adr_create.decision`) отклоняет предложение (ASI-041). Схему в `protocol.py` и `skills/assist/SKILL.md` править в ASI-005…ASI-021 либо в ASI-041. | cod_doc/services/adr_service.py:156-169 |
| RFC 37 §14.3 (сигнатура `CuratorOp`), §3.6 | `request_doc_patch` отвергает пустой `diff`, но RFC не определяет, кто строит diff и проверяет аргументы для 17 новых операций до создания approval. Текущий `apply` трёх операций пишет `reason="curator doc_patch: …"` — для предложений ассистента это ложная атрибуция. Один файл `curator_ops.py` с 20 операциями вырос бы до ~1000 строк. | Контракт `CuratorOp(head, apply, preview, head_kind, subject_keys)`, `ApplyContext`, пакет `curator_ops/` — отдельная задача ASI-032 до добавления операций. | cod_doc/services/approval_service.py:308-311; cod_doc/services/curator_ops.py:103, 135, 163 |
| RFC 37 §14.3, строки `task_update`, `task_create`, `adr_update` | Сервисной `task_update` нет (есть `update_description`/`update_acceptance`, каждая пишет свою ревизию). `task_service.create` принимает `plan_id`/`section_id`, а не scope и букву. `adr_service.update` на `accepted` ADR при неизменных полях молча возвращает строку — «отказ, если статус не proposed» сервис сам не гарантирует. | Учтено в ASI-035/b: операция проверяет статус ADR сама; `task_update` зовёт две сервисные функции под одной проверкой устаревания; резолв плана и секции — `plan_service.require_plan_in_project` и `get_section_by_letter`. | cod_doc/services/task_service.py:482-490, 849, 878; cod_doc/services/adr_service.py:310-311 |
| RFC 37 §3.6/§14.3 (срок жизни предложения), §12.5 (ретеншн реплик `proposal` — бессрочно) | Любой approval получает `expires_at = now + 48 ч`, рутина `approval_stale` переводит просроченные в `expired`. RFC об этом молчит: карточка предложения в бессрочном треде через двое суток станет «истекло», кнопки «Применить» не будет. | `request_doc_patch(expires_in_hours=…)`, ключ `assist.proposal_ttl_hours` (по умолчанию 48, как у куратора). Карточка в вебе (ASI-055…ASI-058) обязана показывать состояние `expired` и предлагать «Перегенерировать» так же, как для `stale_base`. | cod_doc/services/approval_service.py:56, 199-203; cod_doc/services/routine_service.py:135 |
| RFC 37 §19.3 (замер), §13.3 `TurnResult`, §12.2 `assist_turn`, §17 (`cod-doc ask`) | Метрики «валидное действие с первой попытки / после починки» требуют счётчиков невалидных действий и починок на ход — их нет ни в `assist_turn`, ни в `TurnResult`, ни в payload `assist.turn`; длительность хода и транспорт в `TurnResult` тоже не входят. Форсировать транспорт (`tools`/`json`) для сравнения нечем: у `cod-doc ask` нет флага, в конфиге нет ключа. Набор 80 ходов (~2,4 млн токенов) превышает суточные лимиты по умолчанию (400 000 / 100 000). Ходы `generate` и метрика применимости пишут в корпус — замер на живой БД недопустим. Имя отчёта `assist-bench-<дата>.md` не соответствует схеме каталога `docs/system/audit/<дата>-<тема>.md`. | ASI-011…ASI-012: колонки `assist_turn.invalid_actions`, `repairs` (INTEGER DEFAULT 0). ASI-022…ASI-024/013: в `TurnResult` и `--json` поля `protocol`, `llm_calls`, `steps`, `invalid_actions`, `repairs`, `masked`, `refused`, `duration_ms`; ключ `assist.protocol: auto\|tools\|json` (по умолчанию `auto`); `cod-doc ask close --no-summarize`. ASI-042: работа только на копии БД с поднятыми лимитами в копии; имя отчёта `<дата>-assist-bench.md`. | RFC 37 §12.2, §13.3, §15.3; docs/system/audit/ (имена файлов `2026-11-03-oidc-web-login.md` и т.п.) |
| RFC 37 §20.4 (гейт `test_author_prefix_known`, бэкфилл), §12.1 (номера миграций) | (1) «Множества префиксов, которое знает `actor_kind_for_author`» в коде нет — функция состоит из сравнений. (2) Гейт в формулировке RFC упал бы не на двух, а на пяти местах: ещё `f"approval:{…}"` и `"cli:update"` (дважды). (3) Задача «не ждёт RFC», её миграция данных займёт `0059`, который §12.1 отдаёт `llm_spend`. (4) На локальной копии БД cod-doc строк с `ai:` нет — объём бэкфилла не измерен. | Гейт формулируется через функцию: литерал с `:` и результатом `HUMAN`, не начинающийся с `human:`; allowlist с обоснованиями для `approval:` и `cli:update`. В §12.1 и задачах ASI-002…ASI-003/ASI-011…ASI-012 писать «следующий свободный номер» (`0060`/`0061`, если DEBT сольётся первым). Задача разделена: <DEBT-AI-a> (литералы и гейт) и <DEBT-AI-b> (миграция, после измерения объёма на узле). | cod_doc/domain/entities.py:453-465; cod_doc/services/approval_service.py:254; cod_doc/services/update_service.py:196; cod_doc/services/repair_service.py:655; cod_doc/infra/migrations/versions/20261105_0058_relation_graph.py |
| RFC 37 §10 («ревизия всегда от имени применившего») — веб | Страница «Предложения» подписывает решение константой `human:web` независимо от владельца OIDC-сессии; хелпер автора по сессии существует только в `questions.py`. Применение из веба даст ревизию от `human:web`, а не от человека. | ASI-039: общий `api/web/_author.py::web_author(request)`, `proposals.py` передаёт его в `resolve`. Маршруты панели (ASI-046…ASI-051/023) обязаны использовать тот же хелпер. | cod_doc/api/web/pages/proposals.py:31, 118; cod_doc/api/web/pages/questions.py:73-80 |

### 22.3. Секции E–G

| Где | Проблема | Решение | Основание |
|---|---|---|---|
| RFC 37 §15.2 («в вебе роль берётся из SessionGate»), §15.1 | SessionGate передаёт маршрутам только хендл: в scope['state'] кладутся web_handle и web_projects, ролей нет; request_identity в вебе не привязывается, поэтому check_write и check_question_answer пропускают всё, и объектной проверки (reader — только свой вопрос) в вебе нет. | ASI-046: гейт кладёт state['web_identity']; маршруты ассистента исполняются внутри identity_scope(request, slug) = request_identity.bind + enter_project. Сервисные проверки работают как под Bearer-токеном; автор — human:<handle>. | cod_doc/api/web_session.py:147-152; cod_doc/services/request_identity.py:190-204,242-260 |
| RFC 37 §15.1 (ход discuss/generate для responder и адресованного reader) | web_access отклоняет любой POST проекта от роли ниже writer; исключение одно — ответ на вопрос для responder (_ANSWER_WRITE). POST /p/{slug}/assist/turn от responder/reader получит 403 до маршрута. | ASI-046: исключение _ASSIST_WRITE (turn, cancel, proposals/apply\|deny) для reader и responder; допуск по объекту решает сервис под привязкой. context, close, proposals/edit, settings — writer+. | cod_doc/api/web_access.py:53,142-159 |
| RFC 37 §10, §14.3 («ревизия от имени применившего», apply_as=resolver) | Страница «Предложения» применяет approval с resolved_by='human:web' независимо от OIDC-сессии. После ASI-038…ASI-040 это значение станет автором ревизии правки. | ASI-055: общий помощник web_author(request) (перенос _author из pages/questions.py:73-80) и его использование в proposals.py и маршрутах ассистента. | cod_doc/api/web/pages/proposals.py:31,114-121 |
| RFC 37 §14.2 (линза curator_item: «строка очереди куратора (/p/{slug}/proposals)»), ASI-029 | Очереди куратора в вебе нет: страница «Предложения» показывает ожидающие doc_patch и вопросы куратора; curator_service.next в cod_doc/api не вызывается. У находки нет своей страницы. | ASI-073: лениво подгружаемый блок очереди на /proposals (GET /p/{slug}/proposals/queue), строки с data-assist-*; находка открывается линзой finding со строки очереди. | cod_doc/api/web/pages/proposals.py:66-98; cod_doc/api/web/navigation.py:95-103 |
| RFC 37 §14.2 (target_ref curator_item = <check>:<ref предмета>) | ref пункта очереди не везде пригоден как ключ: question_link — строка с пробелами и стрелкой ('Q-1 → document:guide'), unplaced — '<N> docs' (меняется при каждой раскладке), proposals и sync_conflict — агрегаты без предмета. Кроме того, next() по умолчанию обходит все секции корпуса. | ASI-072: curator_item_key() нормализует ключ; линза поддерживает drift, link, master, question_link, question_answered, question; finding → своя линза; агрегаты → линза project. next() зовётся с skip_links=True везде, кроме вида link. | cod_doc/services/curator_service.py:311-316,455-466,493-540,578-600 |
| RFC 37 §14.2 (линза revision: «страница ревизии и диффа», target_ref <a>..<b>) | Страницы одной ревизии нет — только журнал /p/{slug}/revisions с первой строкой диффа. Сервиса диффа между двумя ревизиями нет: ревизия хранит собственный дифф. | ASI-075 добавляет GET /p/{slug}/revisions/{revision_id}; ASI-074 ограничивает линзу одиночной ревизией, диапазон — вне V1. | cod_doc/api/web/pages/revisions.py:82-153; cod_doc/services/revision_service.py:204-260 |
| RFC 37 §16.1 (POST /p/{slug}/settings/assist) | Страницы настроек проекта нет. /settings — конфиг узла, доступен только оператору, POST — только с loopback. Форме уровня доступа негде жить. | ASI-059: новая страница GET/POST /p/{slug}/settings/assist; маршрут вне префикса /assist и доступен при access_level=off. | cod_doc/api/web/pages/settings.py:20; cod_doc/api/web_access.py:126-139 |
| RFC 37 §16.6 («вкладка „Тред · N“» на странице вопроса) | У страницы вопроса нет вкладок: это стопка карточек section.task-card в колонке main.task-content. | ASI-057: тред и черновик ассистента — карточки в основной колонке; вкладочный механизм не вводится. | cod_doc/templates/web/project/question_show.html:57-262 |
| RFC 37 §16.3 (приоритет 3: открытый peek-лист; панель «перекрывает инспектор») | Шторка peek открывается dialog.showModal(): всё вне <dialog> инертно, включая #assist-dock в <body>. Клавиши палитры при открытой шторке намеренно отключены. | ASI-067: второй контейнер #peek-assist-dock внутри <dialog id="peek">; скрипт выбирает док по состоянию шторки; Esc в панели не закрывает шторку. | cod_doc/static/cod_doc_peek.js:207; cod_doc/static/cod_doc_palette.js:22-23,217 |
| RFC 37 §16.3 («базовый шаблон проекта», <main data-assist-kind>) | Базового шаблона проекта нет — один base.html, слаг он вычисляет сам. Селектор main неоднозначен: страницы вопроса и задачи содержат вложенный <main class="task-content">. | ASI-052: атрибуты на внешнем <main class="content">, док и кнопка в base.html под условием _slug; клиент ищет main.content. | cod_doc/templates/web/base.html:143-144,196; cod_doc/templates/web/project/question_show.html:57 |
| RFC 37 §16.3 (приоритет 2: строка «в фокусе или с aria-selected="true"») | В шаблонах списков нет aria-selected и фокусируемых строк: строка кита — <article class="l-row">, фокус получает вложенная ссылка a.l-row-link. | ASI-053: источник — document.activeElement.closest('[data-assist-kind]'); для мыши — кнопка на строке (ASI-067, ASI-073). | cod_doc/templates/web/_ui/ledger.html:135-141 |
| RFC 37 §16.1, §10 (при off «базовый шаблон не подключает скрипт и не рендерит кнопку») | base.html не знает уровня доступа ассистента: обработчики страниц его не передают, а читать assist_policy на каждом рендере — запрос к БД на страницу. | ASI-052: Jinja-глобал assist_ui(slug) с кэшем на слаг (TTL 5 с) и явным сбросом после policy_set; ASI-060 закрепляет состояние off тестом-перебором маршрутов. | cod_doc/templates/web/base.html:138-144; cod_doc/api/web/templates_env.py:158-159 |
| RFC 37 §18 («Второй ход… → 409 и фрагмент»), §16.1 | htmx 2.0.4 не вставляет ответы 4xx/5xx; исключение в приложении сделано только для HX-Reswap: none. Фрагмент с кодом 409 не появится в панели. | ASI-049: ожидаемые состояния (busy, budget, llm, privacy, closed) отдаются HTMX-запросу кодом 200 с заголовком X-Assist-State; 409 — только запросу без HX-Request. | cod_doc/static/cod_doc_app.js:88-94 |
| RFC 37 §11.1 (templates/web/assist/*) | package-data перечисляет каталоги шаблонов поимённо; новый каталог не попадёт в колесо, и установленный рантайм сервисов останется без шаблонов. | Шаблоны ассистента кладутся в существующие _frag/ и project/ (ASI-049, ASI-050). | pyproject.toml:113-125; tests/test_package_data_covers_assets.py |
| RFC 37 §16.3, §19.1 (гейт test_assist_target_on_pages) | Механизм гейта не определён: контекст шаблона — обычный словарь в каждом обработчике, часть страниц собирает его вспомогательной функцией, имя шаблона бывает условным выражением. | ASI-077: AST-гейт — обработчик с шаблоном-страницей (расширяет base.html, не _frag/) обязан содержать константу 'assist_target'; allowlist — только страницы узла. | cod_doc/api/web/pages/docs.py:149,1359 |
| RFC 37 §11.2 (ход — asyncio.Task в процессе веб-сервера), §13.1 | turn_run — корутина с синхронной Session: запросы к SQLite и read-тулы исполнялись бы в потоке цикла событий и останавливали WebSocket и async-обработчики на время каждого шага. Существующие LLM-маршруты блокируют только рабочий поток threadpool. | ASI-047: транзакции шага — через anyio.to_thread.run_sync; публикация в event_bus — из корутины в цикле сервера (очереди подписчиков не потокобезопасны, publish_sync без цикла молча ничего не делает — cod_doc/services/event_bus.py:89-103). Тест test_turn_does_not_block_event_loop. | cod_doc/api/deps.py:79; cod_doc/api/web/pages/docs.py:1414-1433 |
| RFC 37 §18 («Рестарт узла… при старте recover_interrupted: heartbeat старше 120 с») | Быстрый рестарт оставит ход running со свежим heartbeat: при старте он не будет помечен, а частичный уникальный индекс активного хода заблокирует сессию навсегда. Убрать порог нельзя — ход может исполнять другой процесс (MCP-демон, CLI). | ASI-047: recover_interrupted при старте и далее каждые 60 с фоновой задачей веб-процесса, по всем БД проектов реестра. | proposals/37-page-assistant.md:1623 |
| RFC 37 §16.4 (события assist.* шины) | Шина маршрутизируется по слагу проекта, сервисы знают project_id; queue_emit из рабочего потока не публикует (нет цикла событий). Кто и как публикует события хода, в RFC не сказано. | ASI-054: turn_run получает слаг один раз и публикует await event_bus.publish(slug, …) из корутины после возврата из потока; тест через /ws. | cod_doc/services/event_bus.py:89-124; cod_doc/services/task_service.py:169,649-659 |
| RFC 37 §16.6 («Применить комментарии» → быстрый ход generate; прямая запись удаляется) | Прежний маршрут делает две вещи: правит секции и переводит учтённые комментарии в applied. section_patch о комментариях не знает — после конверсии комментарии остались бы открытыми. | ASI-063: необязательный args.comment_ids у section_patch; пометка applied — в apply операции (одинаково для веба, CLI и MCP); comment_ids вне отпечатка предложения. | cod_doc/api/web/pages/comments.py:264-299 |
| RFC 37 §16.6, §20.3 (ADO-147: «Задачи по истории» вместо формы генерации) | Не сказано, что делать с существующими маршрутами генерации и сохранения задач по истории и с функциями ai_text.expand_doc_sections, comment_service.apply_open_with_ai, ai_generate.generate_tasks_for_story: после конверсии у первых двух вызывающих в пакете не остаётся. | ASI-062/025b/028d удаляют маршруты, шаблоны черновиков и осиротевшие функции вместе с записями ratchet-списка test_llm_single_gateway. | cod_doc/api/web/pages/stories.py:932-1096; cod_doc/api/web/pages/docs.py:1424-1433; cod_doc/api/web/pages/comments.py:194 |
| RFC 37 §3.4, §14.2 («обязательные разделы типа (doc_type_guides)») | doc_type_guides хранит только прозу для промпта (dict[str, str], guide_for → str); машинного перечня обязательных разделов нет, а заголовки допускают перевод («may be renamed in source language»). | ASI-078: section_outline(doc_type) разбирает нумерованный перечень гайда; детерминированное правило сравнивает только количество секций, содержательное сопоставление остаётся модели. | cod_doc/services/doc_type_guides.py:15-30,318-320 |
| RFC 37 §14.2 (check линзы question: «битые ссылки (relation_verify)») | relation_service.verify изменяет данные: дописывает to_uid найденным целям. Линза обязана только читать (гейт test_assist_no_direct_writes). | ASI-078: проверка строится на чтении relation_service.relations; verify из линзы не вызывается. | cod_doc/services/relation_service/verify.py:43-93 |
| RFC 37 §3.3 («adr_graph на глубину 1»), §14.2 | adr_service.graph отдаёт граф supersede всего проекта без параметра глубины. Lens.ops — статическое отображение, а «adr_update только для proposed» зависит от состояния предмета. | ASI-070: соседи — adr_service.relations + backlinks; необязательное поле Lens.ops_filter и TargetInfo.state для сужения операций по состоянию предмета. | cod_doc/services/adr_service.py:974,1015-1022,1075 |
| RFC 37 §3.3 (линза section: link_suggest_for_section в пакете контекста) | link_service.semantic.suggest_for_section пишет строки предложений ссылок (_upsert_suggestion), то есть не является чтением. | ASI-065: функция из линзы не вызывается; в пакет идут только уже сохранённые предложения. | cod_doc/services/link_service/semantic.py:80,146,273 |
| RFC 37 §3.3 (линза plan: страница /p/{slug}/plans/{id}) | Маршрут адресует план по row_id — локальному ключу узла. Как target_ref он не совпадает на реплике и расходится с context_get(plan, <scope>). | ASI-068/028d: target_ref = plan.scope; страница передаёт scope в assist_target. | cod_doc/api/web/pages/plans.py:116-117 |
| RFC 37 §12.2, §13.3 (линза project: индекс открытой сессии исключает project; TargetRef.screen) | Не определено, сколько открытых сессий project допустимо и как get-or-create выбирает сессию; у TargetRef нет поля для фильтров экрана; пакет «FTS по реплике» требует текст реплики, которого нет в сигнатуре Lens.context. | ASI-076: одна открытая сессия project на автора; TargetRef.filters; необязательный аргумент utterance у Lens.context; curator_next с skip_links=True и limit=5. | proposals/37-page-assistant.md:654-656,875-880,1154 |
| RFC 37 §20.2 ASI-033/034 («потоковый вывод блоков ответа») | ChatChunk.tool_call_delta — вызов тула целиком (так его отдаёт MockAdapter); фрагментов аргументов и usage в чанке нет. На транспорте tools ответ — аргументы функции answer, приходящие строковыми фрагментами; бюджет считается по usage, которого в потоке без stream_options нет. stream_chat в пакете никто не вызывает, SSE в приложении нет. | ASI-081: ChatChunk получает tool_call_index, usage, usage_estimated; tool_call_delta — фрагмент. ASI-082: BlockStreamParser + концентратор чанков хода в памяти (не event_bus: §16.4 запрещает содержимое реплик в /ws). ASI-083: первый SSE-маршрут, нативный EventSource. | cod_doc/agent/adapters/base.py:91-96; cod_doc/agent/adapters/mock.py:79-111; cod_doc/agent/adapters/openai_compat.py:38-44,58-79 |
| RFC 37 §11.2 (protocol.py зависит от jsonschema) | jsonschema не объявлен в зависимостях проекта — в uv.lock он присутствует только транзитивно. | Вне секций E–G (ASI-005…ASI-021): объявить зависимость явно и обновить uv.lock, иначе uv sync --frozen в CI зависит от чужого дерева зависимостей. | pyproject.toml:22-40; uv.lock:507,1303 |
| RFC 37 §19 (браузерные проверки ASI-020…034) | Нет способа подставить сценарий LLM в работающий сервер: ScriptedAdapter создаётся только из кода теста. Сервер, запущенный из каталога репозитория, подхватывает настоящую БД cod-doc через discovery рабочей области. | ASI-048: стенд scripts/assist_stand.py — временный COD_DOC_HOME, адаптер-плагин через adapters.json (ScriptedAdapter.from_config + COD_DOC_ASSIST_SCRIPT), cwd вне репозитория, agent_enabled=false. | cod_doc/agent/adapters/registry.py:61-104; cod_doc/config.py:548-590 |

### 22.4. Вопросы владельцу, возникшие при постановке

| # | Вопрос | Варианты | Рекомендация |
|---|---|---|---|
| PQ-1 | Где живут шаблоны llm-ignore на узле с LLM (Гермес)? Файл `.cod-doc/llm-ignore` туда не приезжает: каталог `.cod-doc/` в `.gitignore`, каталог проекта на узле — снапшот. | (а) конфиг узла `privacy.ignore: {слаг: [шаблоны]}` в `~/.cod-doc/config.yaml` — правит оператор узла; (б) версионируемый файл в корне репозитория (например `.llm-ignore`) + доставка снапшота на узел; (в) колонка в БД (`assist_policy` или настройки проекта), правка через `cod-doc ask policy set --ignore …` и веб-настройки | (а) сейчас — реализуется в ASI-001 без новых таблиц и работает для куратора и ассистента; файл в корне проекта читается дополнительно, если он есть. (в) — отдельной задачей, когда шаблоны понадобится править admin'у проекта без доступа к узлу. |
| PQ-2 | Какие метки `sensitivity` документа закрывают его от облачной модели? В RFC 37 метка не упомянута. | (а) только `restricted` (как граница репликации); (б) `restricted` и `confidential`; (в) метка не влияет, только llm-ignore | (а): `restricted` уже означает «не покидает узел» в `sync_registry`; `confidential` реплицируется и закрывается точечно через llm-ignore. Заложено в ASI-017/009a/011a. |
| PQ-3 | Расширение замороженного набора профиля `agent` (RFC 25: 6 имён, RFC 39 добавил 2) четырьмя тулами чтения ассистента — подтверждается? | (а) да: `assist_gaps`, `assist_get`, `assist_list`, `assist_policy_get` на `agent` (RFC 37 §17); (б) только `assist_get` и `assist_list` (чтение тредов), остальное — standard/full; (в) нет: треды читаются куратором через `ctx_search` по итогам сессий | (б): требование макета — «треды читают другие агенты»; карточка пробелов и политика куратору не нужны, а каждый тул в дефолтном профиле — постоянный расход контекста клиента. Задача ASI-030 написана под (а) по тексту RFC; при выборе (б) из неё убираются два имени. |
| PQ-4 | Лимит хода считает все токены всех вызовов хода (контекст отправляется заново на каждом шаге). При пакете ~12 000 токенов и лимите 60 000 ход упирается в бюджет на 4–5 шаге чтения, раньше потолка шагов. Оставить так до замера? | (а) оставить, калибровать по ASI-019; (б) считать лимит хода только по выходным токенам и результатам тулов; (в) поднять `tokens_per_turn` по умолчанию до 120 000 | (а): расход денег определяется именно суммой входных токенов; замер ASI-042…ASI-043 покажет медиану и число шагов, после чего меняется значение по умолчанию, а не формула. |
| PQ-5 | Значение `actor` в `llm_spend` и `requested_by` хода для вызовов через MCP без явного автора — `"mcp"` (дефолт существующих тулов). Суточная квота участника тогда общая на всех агентов, не назвавших себя. Допустимо? | (а) да, дефолт `mcp` как у остальных тулов; (б) `assist_turn` требует `author` явно (без значения по умолчанию) | (б) для `assist_turn` и `assist_open`: тул расходует деньги узла, и квота «на участника» без автора теряет смысл; под Bearer-токеном автор и так сверяется с владельцем. В ASI-031 заложен (а) ради единообразия каталога — сменить при подтверждении. |
| PQ-6 | Автор записи маршрута «Применить комментарии»: тело секции сгенерировано моделью, но человек просмотрел его в форме и нажал «принять». RFC §20.4 предписывает `agent:apply-comments`, а §10 того же RFC — «ревизия от имени применившего». | (а) `agent:apply-comments`, как в §20.4; (б) автор — владелец веб-сессии (`human:<handle>`), происхождение — в `reason` ревизии | (а): задача минимальна и не ждёт RFC; после ASI-062…ASI-063 маршрут перестаёт писать напрямую и вопрос снимается. |
| PQ-7 | Бэкфилл `ai:*` переписывает атрибуцию строк append-only журнала (`revision.author`, `activity_event.actor_id`). Прецедент 0037 историю не переписывал. | (а) переписать автора и вид актора (заложено в DEBT-AI-b); (б) переписать только `actor_kind`, оставив `actor_id = 'ai:…'`, и научить `actor_kind_for_author` легаси-префиксу `ai`; (в) не трогать данные, если на узлах строк нет | Сначала измерить объём на узле (запросы из приёмки <DEBT-AI-b>). При нуле строк — (в), задача закрывается без миграции; иначе (а): меняется атрибуция, а не содержимое записи. |
| PQ-8 | Срок жизни предложения ассистента. Сейчас любой approval истекает через 48 ч (рутина `approval_stale`), а тред с карточкой предложения хранится бессрочно. | (а) 48 ч, как у куратора (заложено, ключ `assist.proposal_ttl_hours`); (б) 7 дней для ассистента; (в) без срока, пока открыта сессия | (а) до замера; пересмотреть по данным ASI-043 и первой неделе работы панели. |
| PQ-9 | Замер ASI-043: где брать копию БД и сколько токенов разрешено потратить (оценка 4,8 млн на два транспорта). | (а) копия БД проекта `cod-doc` с узла Гермес, оба транспорта; (б) один транспорт (`tools`), второй — только если пороги 1–2 не выполнены; (в) сокращённый набор 10/5/3 | (б): вдвое дешевле, а второй прогон нужен только при провале `tools`. |
| PQ-10 | Где в вебе показывать очередь куратора, с которой работает линза curator_item? Сейчас её нет ни на одной странице. | (а) блок на странице «Предложения», подгружается после загрузки страницы; (б) отдельная страница /p/{slug}/curator и вкладка в разделе Decisions; (в) не показывать: линза curator_item только через CLI/MCP | (а): предложения куратора и очередь — один разбор; новая вкладка увеличила бы полосу, а вариант (в) оставляет поток макета без экрана. Заложено в ASI-073. |
| PQ-11 | Удалять ли маршруты прямой AI-записи вместе с формами: «Развернуть документ», «Применить комментарии», «Сгенерировать задачи по истории»? После замены быстрыми ходами массового сохранения нет: каждое предложение применяется отдельно. | (а) удалить все три маршрута и осиротевшие функции (заложено в ASI-062, ASI-063, ASI-071); (б) оставить старые маршруты на один релиз за флагом конфига; (в) удалить expand и apply-comments, форму задач по истории оставить | (а): два из трёх маршрутов пишут от неизвестного префикса автора ai:, параллельный путь записи обходит approval и гейт test_llm_single_gateway. |
| PQ-12 | Диапазон ревизий <a>..<b> в линзе revision: нужен ли в V1? Сервиса диффа между двумя ревизиями нет. | (а) только одиночная ревизия в V1 (заложено в ASI-074); (б) диапазон в пределах одной сущности: конкатенация диффов ревизий между a и b; (в) полноценный дифф состояний — отдельный RFC | (а) сейчас, (б) отдельной задачей после ASI-075, если поток C макета окажется востребован. |
| PQ-13 | Закрытие сессии в вебе ролью responder: матрица §15.1 даёт «свою», но сессия на предмет общая. | (а) в вебе закрывает только writer+; responder — через MCP assist_close (заложено в ASI-051); (б) responder закрывает сессию, которую сам открыл; (в) responder закрывает любую сессию по вопросу | (а): закрытие запускает итог сессии (расход бюджета) и прячет общий тред из панели; для ответчика достаточно хода и применения question_answer. |
| PQ-14 | Потоковый вывод (секция G): какая гранулярность нужна в панели? | (а) по блокам ответа; потоковые блоки помечены как предварительные, цитаты проверяются в конце (заложено в ASI-082/b); (б) по токенам внутри блока; (в) не делать поток, если замер ASI-019 покажет, что финальный вызов — меньше трети длительности хода | (в) как условие входа в секцию G, при входе — (а): поток по токенам на транспорте tools требует разбора незавершённых строк JSON и показывает текст до проверки цитат. |
| PQ-15 | Какие экраны узла (вне проекта) должны получать ассистента? Сейчас /, /settings, /standards, /ui/kit проекта не имеют, а политика и бюджет привязаны к проекту. | (а) никакие: ⌘J работает только на страницах проекта (заложено в ASI-052, ASI-077); (б) на / — выбор проекта, затем линза project | (а): у страниц узла нет проекта, а значит нет ни политики, ни бюджета, ни корпуса для ответа. |

