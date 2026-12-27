---
type: capability
scope: web-frontend
status: active
source_of_truth: true
owner: cod-doc core
created: 2026-04-28
last_updated: 2026-09-26
related_docs:
  - ../ARCHITECTURE.md
  - ../VISION.md
  - plan-management.md
  - doc-evolution.md
  - context-retrieval.md
  - ../audit/2026-05-02-section-web-frontend.md
related_code:
  - cod_doc/api/server.py
  - cod_doc/api/web/
  - cod_doc/services/
  - cod_doc/templates/web/
  - cod_doc/static/
---

# Capability — Web Frontend

> Чисто функциональный веб-интерфейс к COD-DOC: список проектов, документы, задачи, планы, ревизии, лог запусков агента. Без визуальной полировки и без отдельного фронтенд-стека: server-rendered Jinja + точечные HTMX-фрагменты, отдаваемые тем же FastAPI.

## 0. As implemented (2026-09-15)

Страницы в `cod_doc/api/web/pages/` + REST `/api/*`. HTML — не JSON API.
Ключи URL — slug / doc_key / task_id. Checkout `todo→in_progress` тот же
протокол, что MCP. Неизвестный slug — ошибка страницы, не 200 с пустым
проектом.

## 1. Цель и не-цели

### Цель

Дать человеку (автору документации, оператору агента) тот же набор операций, что доступен через CLI/MCP, в браузере, **без отдельного билд-пайплайна и без дублирования доменной модели на TS**. Поверхность — равная другим: всё, что доступно в сервисах, должно быть доступно в Web в течение одного PR-цикла после CLI/MCP (правило [ARCHITECTURE.md §1](../ARCHITECTURE.md)).

### Не-цели

- Не SPA. Никакого React/Vue/Svelte, никакого build-pipeline, никакого client-side router-а.
- Не визуальный продукт: нет отдельного дизайн-отдела и нет анимаций сверх `--motion-fast`/`--motion-mid`. Но **дизайн-токены и тёмная тема есть** и обязательны к использованию: `:root` в `css/_base.css:13-89` + переопределение под `[data-theme="dark"]`. Компонент, захардкодивший цвет мимо токена, — регресс.
- Не публичный. Аутентификация — отложена; интерфейс рассчитан на запуск локально либо за reverse-proxy с basic-auth.
- Не replacement для TUI. TUI остаётся для оффлайн-/быстрых сценариев. Web — для ситуаций «проще навести курсор».

## 2. Стек

| Слой | Решение | Почему |
|------|---------|--------|
| Сервер | FastAPI (тот же `cod_doc.api.server:app`) | Уже есть, общий lifespan и DI |
| Шаблоны | Jinja2 (`jinja2` уже в deps) | Server-rendered HTML; одна модель, никакой генерации схем |
| Интерактивность | HTMX (через `<script src="/static/htmx.min.js">`) | `hx-get`/`hx-post`/`hx-swap` для inline-редактирования и фрагментов; live-лента — WebSocket `/ws/projects/{slug}` (§6, ADO-115), не SSE |
| Стили | `static/app.css` — точка входа с тремя `@import`: `css/_base.css` (токены + каркас), `css/_components.css`, `css/_task_detail.css`; ~3500 строк суммарно, raw CSS | Без сборщика, без PostCSS, без Tailwind. Порядок импортов load-bearing: токены → компоненты → страничные переопределения |
| Граф зависимостей | Mermaid через `<script type="module">` (CDN или локально) | Уже используется в task-plan markdown — переиспользуем |

Никаких новых зависимостей в `pyproject.toml` сверх уже имеющихся (`fastapi`, `jinja2`).

## 3. Маршруты

Web-маршруты живут в `cod_doc.api.web.*` и подключаются вторым роутером в `server.py`. Префикса нет — корень отдан под Web; API остаётся на `/api/*`. Статика (`/static/*`) отдаётся отдельным `StaticFiles` mount'ом и не входит в таблицу ниже.

Колонка **Status** показывает реальное состояние реализации (см. также §11):

- ✅ shipped, тесты зелёные;
- 🔄 in-progress / частично реализовано;
- ❌ pending — endpoint описан как целевой, но в коде его ещё нет.

| Метод + путь | Назначение | Сервис | Status | Task |
|--------------|-----------|--------|:------:|------|
| **Глобальные страницы**  | | | |
| `GET /` | Список проектов + пагинация + stats | `Config.list_projects()` + `Project.batch_stats()` + `task_service.summarize_for_project` | ✅ | WEB-001 |
| `GET /settings` | Просмотр конфига (API-ключ маскирован) | `Config.load` | ✅ | WEB-060 |
| `POST /settings` | Сохранение конфига | `Config.save` | ✅ | WEB-060 |
| `POST /settings/models/refresh` | Список моделей провайдера в кэш узла, JSON | `model_catalog_live.refresh` | ✅ | — |
| `GET /standards` | Каталог встроенных skills/стандартов | `skill_service.list_skills` | ✅ | OBI-standards |
| `GET /standards/{name}` | Деталь skill'а / стандарта | `skill_service.get_skill` | ✅ | OBI-standards |
| `GET /ui/kit` | Каталог кита Ledger: макросы `_ui/ledger.html` на образцовых данных | — (без БД) | ✅ | WUI-007 |
| **Проект — overview и bootstrap**  | | | |
| `GET /p/{slug}` | Дашборд проекта: KPI, MASTER preview, ready tasks, планы, ревизии, drift-health | `Project.stats/read_master` + `plan_service` + `revision_service` + `project_health_service` | ✅ | WEB-002 |
| `POST /p/{slug}/init` | Bootstrap БД (alembic upgrade + ProjectModel) | `project_service.init_project` | ✅ | WEB-080 |
| `POST /p/{slug}/import_master/scan` | AI-скан репо: preview MASTER.md + coverage tasks | `ai_generate.generate_master_from_folder` | ✅ | COD-060 |
| `POST /p/{slug}/import_master/save` | Запись MASTER.md и создание coverage tasks | `ai_generate` + `task_service.create` | ✅ | COD-060 |
| **Документы — список и CRUD**  | | | |
| `GET /p/{slug}/docs` | Список документов: рельс разделов + таблица; `group=node\|path\|type\|status`, `node=<ключ>`, фильтр по type/status/q | `doc_service.list_for_project` + `doc_tree_service.node_stats` + `link_service.counts_for_project` | ✅ | ADO-116 |
| `GET /p/{slug}/docs/drift-marks` | HTMX: та же таблица с метками дрейфа; вынесено отдельным запросом — обход файлов стоит 185 мс из 190 | `projection_service.detect_project_drift` | ✅ | ADO-116 |
| `GET /p/{slug}/docs/new` | Форма создания пустого документа | `doc_service` (только форма) | ✅ | COD-078 |
| `POST /p/{slug}/docs/new` | Создание пустого документа | `doc_service.create` | ✅ | COD-078 |
| `POST /p/{slug}/docs/suggest` | AI-подбор title/doc_key/type/preamble по описанию | `ai_text.suggest_doc_meta` | ✅ | COD-078 |
| `POST /p/{slug}/docs-accept` | Продвижение документа в статус ACTIVE (или др.) | `doc_service.update_status` | ✅ | COD-052 |
| `GET /p/{slug}/docs/{doc_key:path}` | Просмотр документа: preamble + sections + links + comments + suggestions | `doc_service.get/render_body/get_sections` + `link_service` + `comment_service` | ✅ | WEB-003 |
| **Документы — импорт**  | | | |
| `GET /p/{slug}/docs/import` | Bulk import UI: форма + манифест | `import_service` (форма) | ✅ | PCA-401 |
| `POST /p/{slug}/docs/import` | Загрузка одного markdown-файла → Document + Sections | `import_service.import_markdown` | ✅ | WEB-081 |
| `GET /p/{slug}/docs/import/scan` | JSON-манифест файлов проекта vs БД | `import_service.scan_folder` | ✅ | PCA-400 |
| `POST /p/{slug}/docs/import/apply` | Применение выбранных файлов из bulk-манифеста | `import_service.import_or_update_markdown` | ✅ | PCA-401 |
| **Документы — AI-генерация из источников**  | | | |
| `GET /p/{slug}/docs/generate` | Форма выбора source-документов и intent | `doc_service.list_for_project` | ✅ | COD-078 |
| `POST /p/{slug}/docs/generate` | Preview сгенерированного документа | `ai_generate.generate_doc_from_sources` | ✅ | COD-078 |
| `POST /p/{slug}/docs/generate/save` | Сохранение сгенерированного документа + авто-ссылки | `doc_service.create/add_section` | ✅ | COD-078 |
| **Документы — семантические подсказки ссылок**  | | | |
| `POST /p/{slug}/suggestions/run` | Запуск генерации semantic link suggestions для документа | `link_service.semantic.suggest_for_section` | ✅ | PCA-422 |
| `POST /p/{slug}/suggestions/{row_id}/accept` | Принятие suggestion: добавление ссылки в See also | `doc_service.patch_section` + `link_service.semantic` | ✅ | PCA-422 |
| `POST /p/{slug}/suggestions/{row_id}/reject` | Отклонение suggestion | `link_service.semantic.update_suggestion_state` | ✅ | PCA-422 |
| **Документы — комментарии**  | | | |
| `POST /p/{slug}/docs/{doc_key:path}/comments` | Создание section-anchored или doc-level комментария | `comment_service.create` | ✅ | OBI-comments |
| `GET /p/{slug}/docs/{doc_key:path}/comments.json` | JSON-дамп комментариев (popover'ы) | `comment_service.list_for_document` | ✅ | OBI-comments |
| `POST /p/{slug}/docs/{doc_key:path}/comments/{comment_id}/resolve` | Пометить комментарий resolved | `comment_service.update_status` | ✅ | OBI-comments |
| `POST /p/{slug}/docs/{doc_key:path}/comments/{comment_id}/reopen` | Вернуть комментарий в open | `comment_service.update_status` | ✅ | OBI-comments |
| `POST /p/{slug}/docs/{doc_key:path}/comments/{comment_id}/delete` | Удалить комментарий | `comment_service.delete` | ✅ | OBI-comments |
| **Документы — навигатор и анализ**  | | | |
| `GET /p/{slug}/docs/navigator` | Наполненность разделов: пробелы из уже сохранённых находок. LLM на GET не зовётся | `doc_node_health.tree_is_seeded` + `doc_tree_service.node_stats` + `finding_service.list_findings` | ✅ | ADO-116 |
| `POST /p/{slug}/docs/navigator/analyze` | HTMX: пересчитать детерминированные пробелы и спросить модель о покрытии `intent`; ошибка модели показывается, а не глотается | `doc_node_health.sync` + `doc_node_intent.analyze` | ✅ | ADO-116 |
| **Секции — HTMX-фрагменты**  | | | |
| `GET /p/{slug}/docs/{doc_key:path}/sections/{anchor}/edit` | Edit form fragment | `doc_service.get_sections` + `revision_service.head_for_entity` | ✅ | WEB-012 |
| `GET /p/{slug}/docs/{doc_key:path}/sections/{anchor}/view` | View fragment (cancel) | `doc_service.get_sections` | ✅ | WEB-012 |
| `POST /p/{slug}/docs/{doc_key:path}/sections/{anchor}` | HTMX-патч секции (form-encoded body) | `doc_service.patch_section` | ✅ | WEB-012 |
| **Планы**  | | | |
| `GET /p/{slug}/plans` | Список планов проекта с прогрессом; завершённые и пустые — в свёрнутом «Архиве» (TSR-019) | `plan_service.list_for_project` + `recalc` | ✅ | WEB-004 |
| `GET /p/{slug}/plans/{plan_id}` | Plan view: Progress Overview + таймлайн секций (COR-055) + Next Batch + Mermaid | `plan_service.recalc/ready/export` + `timeline_service.build` | ✅ | WEB-004 |
| `POST /p/{slug}/plans/{plan_id}/freeze` | Snapshot текущего плана в EXECUTION_LOG документ | `plan_service.freeze_projection` | ✅ | COD-052 |
| `GET /p/{slug}/roadmap` | Дорожная карта: таймлайн планов (факт — время в работе по журналу, прогноз p50/p85 — не сроки; релизы — точками, COR-054; вехи — ромбами, COR-040; план из снимка прогноза — линией со сдвигом в днях, COR-056; масштаб, полный экран, закрытые планы — `static/cod_doc_timeline.js`), вехи по горизонтам, единая очередь работ (истории, RFC, поддержка) и порядок задач; тумблер `backlog` | `roadmap_service.build` + `timeline_service.build` | ✅ | ROAD-007 |
| `POST /p/{slug}/roadmap/plans/{scope}/move` | HTMX: план выше/ниже соседа на дорожной карте, ответ — перерисованное тело экрана. Страницы роут не зовут: кнопки — у очереди работ (COR-033) | `plan_service.move_plan` | ✅ | ROAD-008 |
| `POST /p/{slug}/queue/move` | Поставить место очереди работ на позицию; редирект на дорожную карту | `queue_service.move` | ✅ | COR-033 |
| **Задачи — список и detail**  | | | |
| `GET /p/{slug}/tasks` | Список задач (kanban board / chains, фильтр plan/status; закрытые задачи скрыты, `?closed=1` — показать (TSR-019; старый `?hide_closed=1` = умолчание); планы без открытой работы — в «Архиве» чипов) | `task_service.list_for_project` + `plan_service` | ✅ | WEB-010 |
| `GET /p/{slug}/tasks/rows` | htmx-догрузка строк группы доски (`group`, `offset`, `plan`, `?sort=`, `closed`): страница несёт 25 строк группы, «Показать ещё» тянет следующие 100 | `task_service.list_for_project` | ✅ | WUI-013 |
| `GET /p/{slug}/tasks/{task_id}` | Деталь задачи (header + chains + history + trace) | `task_service.get` + `plan_service.forward/reverse_chain` + `revision_service` + `trace_service` | ✅ | WEB-070 |
| `POST /p/{slug}/tasks/audit` | AI-аудит consistency всех задач проекта | `ai_text._call_lite_raw` + `task_service.list_for_project` | ✅ | OBI-tasks |
| `GET /p/{slug}/tasks/legacy` | Список legacy YAML-задач (paginated) | `Project.get_tasks` | ✅ | PCA-410 |
| `POST /p/{slug}/tasks/legacy/import` | Миграция legacy YAML-задач → DB (с WebSocket прогрессом) | `restate_importer.import_legacy_tasks` | ✅ | PCA-410 |
| `POST /p/{slug}/tasks/legacy/archive` | Архивация tasks.yaml → tasks.archived.yaml | filesystem rename | ✅ | PCA-410 |
| **Задачи — HTMX-фрагменты полей и статуса**  | | | |
| `GET /p/{slug}/tasks/{task_id}/fields/{field}/edit` | HTMX edit-form для description / acceptance | `task_service.get` | ✅ | WEB-071 |
| `GET /p/{slug}/tasks/{task_id}/fields/{field}/view` | HTMX view-fragment (Cancel target) | `task_service.get` | ✅ | WEB-071 |
| `POST /p/{slug}/tasks/{task_id}/fields/{field}` | Inline-патч поля (description / acceptance) | `task_service.update_description / update_acceptance` | ✅ | WEB-071 |
| `POST /p/{slug}/tasks/{task_id}/fields/{field}/improve` | LLM "improve" draft поля (без записи в БД) | `ai_text.improve_text_traced` | ✅ | WEB-071 |
| `POST /p/{slug}/tasks/{task_id}/status` | HTMX-смена статуса | `task_service.update_status` | ✅ | WEB-011 |
| `POST /p/{slug}/tasks/{task_id}/complete` | HTMX-завершение задачи | `task_service.complete` | ✅ | WEB-014 |
| **User Stories**  | | | |
| `GET /p/{slug}/stories` | Список user stories (group by section/persona/none) | `story_service.list_for_project` + `doc_service.list_for_project` | ✅ | COD-068 |
| `GET /p/{slug}/stories/{story_id}` | Деталь story + acceptance + linked tasks; «Задачи по истории» — быстрый ход ассистента `action=tasks` (ASI-071, заменил `/tasks/generate` и `/tasks/save`) | `story_service.get` + `list_acceptance` + `list_tasks` | ✅ | COD-069 |
| `POST /p/{slug}/stories/generate` | AI-генерация draft-историй из MASTER.md | `ai_generate.generate_stories` | ✅ | COD-068 |
| `POST /p/{slug}/stories/save` | Сохранение выбранных story drafts | `story_service.create` | ✅ | COD-068 |
| `POST /p/{slug}/stories/{story_id}/status` | Продвижение story между статусами | `story_service.update_status` | ✅ | COD-069 |
| `GET /p/{slug}/verification` | Истории, которые ждут проверки, по модулям; фильтр `show` = `ready`/`failed`/`empty` | `story_verification_service.undecided` + `scenario_run_service.open_stories` | ✅ | COR-047 |
| `GET /p/{slug}/verification/{story_id}` | Проход истории по сценариям: `at` — шаг (id сценария, `start`, `end`, `done`), `panel` — раскрытая форма; без `at` — первый сценарий без отметки | `story_verification_service.get` + `scenario_run_service.current` | ✅ | COR-047 |
| `POST /p/{slug}/verification/{story_id}/start` | Начать прогон на версии приложения; открытый прогон на другой версии заканчивается | `scenario_run_service.start` | ✅ | COR-047 |
| `POST /p/{slug}/verification/{story_id}/scenarios/{scenario_id}/result` | Отметка: работает, не работает (с описанием), не проверялось | `scenario_run_service.record` | ✅ | COR-047 |
| `POST /p/{slug}/verification/{story_id}/scenarios/{scenario_id}/confirm` | Подтвердить текст сценария | `scenario_service.confirm` | ✅ | COR-047 |
| `POST /p/{slug}/verification/{story_id}/scenarios/{scenario_id}/edit` | Поправить текст и подтвердить его | `scenario_service.update` + `set_steps` + `confirm` | ✅ | COR-047 |
| `POST /p/{slug}/verification/{story_id}/scenarios/{scenario_id}/reject` | Отклонить черновик (`retired`) | `scenario_service.retire` | ✅ | COR-047 |
| `POST /p/{slug}/verification/{story_id}/scenarios/{scenario_id}/bug` | Завести на историю баг по нерабочему сценарию; уже заведённый не дублируется | `story_decision_service.report_bug` | ✅ | COR-047 |
| `POST /p/{slug}/verification/{story_id}/decision` | Принять историю или вернуть с причиной | `story_decision_service.accept` / `send_back` | ✅ | COR-047 |
| `POST /p/{slug}/stories/coverage/analyze` | AI-анализ покрытия документов для story-generation | `ai_text._call_lite_raw` + `doc_service.list_for_project` | ✅ | COD-068 |
| `POST /p/{slug}/stories/section/{section_key}/analyze` | AI-summary для одной секции stories | `section_summary_service.generate` | ✅ | COD-069 |
| **ADR — Architecture Decision Records**  | | | |
| `GET /p/{slug}/adr` | Список ADR с фильтром по статусу | `adr_service.list_for_project` | ✅ | `ADR-004` |
| `GET /p/{slug}/adr/new` | Форма создания ADR | `adr_service` (форма) | ✅ | `ADR-005` |
| `POST /p/{slug}/adr/new` | Создание ADR | `adr_service.create` | ✅ | `ADR-005` |
| `GET /p/{slug}/adr/graph` | Supersede DAG в виде Mermaid | `adr_service.graph` | ✅ | `ADR-006` |
| `GET /p/{slug}/adr/{adr_id}` | Деталь ADR + диаграммы + форма редактирования | `adr_service.get` + `adr_to_dict` | ✅ | `ADR-005` |
| `POST /p/{slug}/adr/{adr_id}/edit` | Редактирование полей ADR | `adr_service.update` | ✅ | `ADR-005` |
| `POST /p/{slug}/adr/{adr_id}/diagram` | Добавление Mermaid-диаграммы к ADR | `adr_service.add_diagram` | ✅ | `ADR-005` |
| `POST /p/{slug}/adr/{adr_id}/supersede` | Запись supersede-ребра | `adr_service.supersede` | ✅ | `ADR-005` |
| `POST /p/{slug}/adr/{adr_id}/deprecate` | Перевод ADR в DEPRECATED | `adr_service.deprecate` | ✅ | `ADR-005` |
| `GET /p/{slug}/adr/shelves` | Полки ADR: порядок, состав, пустые полки, «No topic» | `adr_topic_service.list_for_project` | ✅ | `ARG-010` |
| `POST /p/{slug}/adr/shelves` | Создать / править / переставить / удалить полку (`action`) | `adr_topic_service.create` / `update` / `move` / `delete` | ✅ | `ARG-010` |
| `POST /p/{slug}/adr/{adr_id}/topic` | Положить ADR на полку с карточки | `adr_service.set_topic` | ✅ | `ARG-010` |
| `POST /p/{slug}/adr/{adr_id}/accept` | Принять черновик с карточки; без даты — сегодняшняя | `adr_service.update` | ✅ | `ARG-005` |
| `POST /p/{slug}/adr/{adr_id}/reject` | Отклонить черновик с карточки; причина — в ревизию | `adr_service.update` | ✅ | `ARG-005` |
| **Scenarios — сценарии тестирования (RFC 24 §9, авторская половина)** | | | |
| `GET /p/{slug}/scenarios` | Список сценариев по возможностям: фильтры вид/возможность/статус, счётчики, дрейф проекции | `scenario_service.list_for_project` + `project_coverage` + `projection_service.detect_project_drift` | ✅ | ADO-185 |
| `GET /p/{slug}/scenarios/{scenario_id}` | Карточка сценария: герой, предусловия, шаги, ожидаемый результат, связи, проекция | `scenario_service.get` + `list_steps` + `list_links` | ✅ | ADO-185 |
| `GET /p/{slug}/proposals` | Предложения куратора: ждущие `doc_patch` с операцией, обоснованием и diff; открытые вопросы автора `agent:curator` | `approval_service.list_approvals` + `question_service.list_for_project` | ✅ | ACU-011 |
| `POST /p/{slug}/proposals/{approval_id}/approve` | Одобрить: правка применяется в той же транзакции (ACU-009) или approval истекает как устаревший → редирект с `?notice=` | `approval_service.resolve` | ✅ | ACU-011 |
| `POST /p/{slug}/proposals/{approval_id}/deny` | Отклонить с причиной (`decision_comment`; куратор не повторит 30 дней) | `approval_service.resolve` | ✅ | ACU-011 |
| `GET /p/{slug}/proposals/queue?limit=20` | Очередь куратора фрагментом (страница грузит её после загрузки, `hx-trigger="load"`): вид, ссылка на предмет, причина, команда; строки несут `data-assist-*` линз `curator_item` / `finding` при ассистенте не off; без рабочей копии на узле — баннер | `curator_service.next` | ✅ | ASI-073 |
| `GET /p/{slug}/assist` | Сессии ассистента проекта: фильтр по предмету (`kind`, `ref`) и статусу со счётчиками, группы по статусу, последние 50 | `assist_service.list_sessions` | ✅ | ASI-050 |
| `GET /p/{slug}/assist/new` | Первая реплика без JS: тело панели предмета на полной странице; у предмета есть открытая сессия — 303 на её страницу | `assist_service.gaps` + `list_sessions` | ✅ | ASI-050 |
| `GET /p/{slug}/assist/{sid}` | Страница сессии: постоянная ссылка, цель хита поиска вида `assist`; пока ход активен — `<meta http-equiv="refresh" content="3">`; закрытая — итог, без композера | `assist_service.get` + `gaps` | ✅ | ASI-050 |
| `GET /p/{slug}/assist/panel` | Фрагмент панели ассистента для предмета (`kind`, `ref`): права, чипы, карточка пробелов, лента открытой сессии, композер; сессию не создаёт | `assist_service.gaps` + `list_sessions` + `get` | ✅ | ASI-049 |
| `GET /p/{slug}/assist/gaps` | Счётчик пробелов предмета для кнопки вызова | `assist_service.gaps` | ✅ | ASI-049 |
| `POST /p/{slug}/assist/turn` | Ход ассистента: ставится в запросе, исполняется в фоне; HTMX — `#assist-live` с опросом, без HTMX — 303 на страницу сессии; ожидаемые отказы — 200 + `X-Assist-State`; `action` — быстрое действие линзы (реплика и режим из реестра, `intent` дописывается): «Развернуть документ» на странице документа без секций — ход `generate` с предложениями `section_add`, «Применить комментарии» в блоке комментариев — `section_patch` с `comment_ids` (применение закрывает комментарии); прямой записи нет | `assist_service.turn_start` + `turn_run` | ✅ | ASI-049, ASI-062, ASI-063 |
| `GET /p/{slug}/assist/{sid}/messages` | Реплики после `after` (OOB в ленту) и `#assist-live`; опрос — пока ход активен | `assist_service.get` | ✅ | ASI-049 |
| `POST /p/{slug}/assist/{sid}/turns/{turn_no}/cancel` | Отмена хода (флаг `cancel_requested`) → обновлённый `#assist-live` | `assist_service.cancel` | ✅ | ASI-049 |
| `GET /p/{slug}/assist/{sid}/turns/{turn_no}/stream` | SSE блоков финального ответа идущего хода (`text/event-stream`, `Cache-Control: no-cache`, `X-Accel-Buffering: no`): события `block` (`{index, html}` — блок, отрисованный как в ленте, цитаты уже проверены), `reset`, завершающее `done`; пинг `: ping` раз в 15 с тишины с проверкой разрыва. Ключ узла `assist.stream` (по умолчанию `false`) выключен — 204, у `#assist-live` нет `data-stream-url`. Доступ — как у `…/messages`; поток только автору хода, прочим, завершённому ходу и ходу из другого процесса (MCP, CLI) — сразу `done`, итог приходит лентой | `assist_service.get` + концентратор `assist_service.streaming` | ✅ | ASI-083 |
| `POST /p/{slug}/assist/{sid}/context` | Чипы контекста: `add`/`remove` (повторяемые, ref RFC 39) → фрагмент `#assist-chips`; пока идёт ход — набор не меняется, 200 + `X-Assist-State: busy`; writer+ | `assist_service.context_set` | ✅ | ASI-051 |
| `GET /p/{slug}/assist/attach` | Поиск «приложить» (`q`, `sid`): хиты палитры кнопками с `data-ref`, закрытое от LLM (llm-ignore, restricted) отфильтровано; пустой `q` и нет FTS-индекса — подсказка | `search_service.search` | ✅ | ASI-051 |
| `POST /p/{slug}/assist/{sid}/close` | Закрыть сессию: итог моделью lite, при отказе — детерминированный → панель предмета без сессии; writer+ | `assist_service.summarize` + `close` | ✅ | ASI-051 |
| `GET /p/{slug}/settings/assist` | Настройки ассистента проекта: уровень проекта, потолок узла, действующий уровень (минимум), три лимита токенов (пусто — значение узла), состояние LLM, последние 10 `assist.policy_changed`; форма — только admin | `assist_service.policy_get` + `activity_service.list_events` | ✅ | ASI-059 |
| `POST /p/{slug}/settings/assist` | Сменить уровень и лимиты (admin, как `assist_policy_set`): лимит — целое 1…10⁹ или пусто; ошибка ввода — 303 с `?error=`, не admin — 403; сброс кэша `assist_ui` | `assist_service.policy_set` | ✅ | ASI-059 |
| `GET /p/{slug}/questions` | Открытые вопросы: фильтры статус/приоритет/владелец, счётчики open/resolved/dropped и битых ссылок | `question_service.list_for_project` + `broken_links` | ✅ | OQM-004 |
| `GET /p/{slug}/questions/new` | Форма нового вопроса: заголовок, вопрос, контекст, приоритет, владелец, варианты построчно | — | ✅ | OQM-004 |
| `POST /p/{slug}/questions/new` | Создать вопрос → редирект на карточку; ошибка валидации → форма с `?error=` | `question_service.create` | ✅ | OQM-004 |
| `GET /p/{slug}/questions/{qid}` | Карточка вопроса: вопрос и контекст (markdown), варианты, ссылки с бейджем verify и фрагментом кода, ответ, формы | `question_service.question_to_dict` + `code_excerpt` | ✅ | OQM-004 |
| `POST /p/{slug}/questions/{qid}/edit` | Правка полей вопроса | `question_service.update` | ✅ | OQM-004 |
| `POST /p/{slug}/questions/{qid}/resolve` | Закрыть с ответом: выбранный вариант, ADR и/или текст | `question_service.resolve` | ✅ | OQM-004 |
| `POST /p/{slug}/questions/{qid}/drop` | Снять без ответа с причиной | `question_service.drop` | ✅ | OQM-004 |
| `POST /p/{slug}/questions/{qid}/reopen` | Переоткрыть вопрос | `question_service.reopen` | ✅ | OQM-004 |
| `POST /p/{slug}/questions/{qid}/delete` | Удалить вопрос с вариантами и ссылками (confirm), назад к списку | `question_service.delete` | ✅ | — |
| `POST /p/{slug}/questions/{qid}/options` | Добавить вариант ответа | `question_service.add_option` | ✅ | OQM-004 |
| `POST /p/{slug}/questions/{qid}/options/{position}` | Правка (`op=update`) или удаление (`op=delete`) варианта | `question_service.update_option` / `remove_option` | ✅ | OQM-004 |
| `POST /p/{slug}/questions/{qid}/links` | Добавить ссылку с немедленной проверкой (`op=attach`) или убрать (`op=detach`) | `question_service.link` + `verify_links` / `unlink` | ✅ | OQM-004 |
| `POST /p/{slug}/questions/{qid}/verify` | Перепроверить ссылки вопроса | `question_service.verify_links` | ✅ | OQM-004 |
| `POST /p/{slug}/relations` | Добавить связь из панели «Связи» (`from_ref`, `type`, `to_ref`, `note`, `back`) → редирект на страницу сущности; ошибка → 422 с подсказкой | `relation_service.relate` | ✅ | REL-012 |
| **Ревизии, рутины, запуски агента**  | | | |
| `GET /p/{slug}/revisions` | Лог ревизий (фильтр по entity); id строки — ссылка на страницу ревизии, строка несёт `data-assist-kind="revision"` при ассистенте не off (ASI-075) | `revision_service.list_for_project` | ✅ | WEB-021 |
| `GET /p/{slug}/revisions/{revision_id}?full=1` | Одна ревизия: полный дифф (без `full` — первые 2000 строк с «Показать целиком»), автор, время, причина, сущность по публичному ключу, соседние ревизии сущности, «Пояснения» из `revision.annotated`; вход в линзу `revision`. Чужой проект общей БД — 404 | `revision_service.get` + `list_for_entity` + `activity_service.list_events` | ✅ | ASI-075 |
| `GET /p/{slug}/activity` | Лента activity_event за 7 дней: люди и агенты строками, рутины сводкой дня (`?who=people\|routines\|all`); `revision.annotated` ссылается на страницу ревизии (ASI-075) | `activity_service.summarize` + `list_events` | ✅ | WUI-012 |
| `GET /p/{slug}/routines` | Список routines + история запусков | `routine_service.list_routines` + `history` | ✅ | PCA-919 |
| `POST /p/{slug}/routines/create` | Создание routine | `routine_service.create` | ✅ | PCA-919 |
| `POST /p/{slug}/routines/{name}/toggle` | Включение/выключение routine | `routine_service.update_status` | ✅ | PCA-920 |
| `POST /p/{slug}/routines/{name}/run` | Ручной запуск routine | `routine_service.run_now` | ✅ | PCA-920 |
| `POST /p/{slug}/routines/{name}/delete` | Удаление routine | `routine_service.delete` | ✅ | PCA-920 |
| `GET /p/{slug}/run` | Live agent console + история запусков; Stop/Resume ставит `daemon_enabled` только этого проекта (глобальный daemon и in-flight run не abort'ятся) | `run_service.list_recent` + `activity_service`; HTMX POST project daemon stop/start | ✅ | WEB-030 / ADO-110 |
| `GET /p/{slug}/run/{run_id}` | Деталь одного запуска агента | `run_service.get_one` + `activity_service.events_for_run` | ✅ | WEB-030 |
| `GET /p/{slug}/run/{run_id}/step/{index}` | Полное тело одного шага прогона (кнопка «показать целиком»); страница его не зовёт | `run_service.get_step` | ✅ | ADO-115 |
| **Поиск, коммиты, code-refs, метрики, затраты**  | | | |
| `GET /p/{slug}/search` | FTS5-поиск по tasks/docs/stories/ADRs | `search_service.search` | ✅ | OBI-040 |
| `POST /p/{slug}/search/reindex` | Перестроение FTS-индекса проекта | `search_service.reindex_all` | ✅ | OBI-040 |
| `GET /palette` | HTMX-фрагмент палитры поиска (Cmd/Ctrl+K на любой странице): в проекте — хиты FTS по видам + переходы на вкладки, вне проекта — проекты реестра | `search_service.search` + `Config.list_projects()` | ✅ | WUI-006 |
| `GET /p/{slug}/commits` | Таблица commit↔task links | `commit_link_service.list_for_project` | ✅ | OBI-011 |
| `POST /p/{slug}/commits/import` | Рескан git log и импорт task-tagged commits | `commit_link_service.import_from_git_log` | ✅ | OBI-011 |
| `GET /p/{slug}/code-refs` | Список code-refs проекта | `link_service.list_code_refs` | ✅ | OBI-021 |
| `GET /p/{slug}/code-refs/preview` | Preview первых 20 строк файла (JSON) | `link_service.list_code_refs` + filesystem | ✅ | OBI-021 |
| `GET /p/{slug}/metrics` | Completion stats: sparkline + percentiles by type | `metrics_service.summary` + `sparkline_buckets` | ✅ | OBI-002 |
| `GET /p/{slug}/costs` | Dashboard затрат по моделям (trace calls + pricing); блок «Суточный расход» — `llm_spend` по дням и корзинам за 14 дней, остаток суточного лимита ассистента, участники за сегодня (схема без `llm_spend` — блок скрыт) | `trace_service.aggregate_by_model_for_project` + `llm_spend.daily_summary`/`by_actor` | ✅ | PCA-925, ASI-061 |

**Сортировка списков (WUI-006).** Списки tasks, docs, plans, stories, adr, questions и scenarios принимают `?sort=<ключ>&dir=asc|desc` — новых маршрутов это не добавляет. Механизм один (`cod_doc/api/web/sorting.py`): сортировка внутри группы (колонка доски, полка ADR, возможность), пустые значения в конце при любом направлении, неизвестный ключ — порядок страницы по умолчанию. Там же быстрый фильтр строк (клавиша `/`) — без запроса к серверу.

**Принцип:** обработчик не знает про SQL/репозитории. Только сервисы (`cod_doc.services.*`) и существующие helper-ы (`get_config`, `get_project`, `get_project_db`). См. §7.

> **Status (2026-05-02, post WEB-040):** правило восстановлено. `cod_doc/api/web/`
> импортирует только `cod_doc.services.*`, `cod_doc.api.deps`, `cod_doc.config`,
> `cod_doc.core`, `cod_doc.domain.entities`, `cod_doc.domain.roadmap` (RFC 36),
> `cod_doc.logging_config`. AST-тест
> [tests/api/test_web_layer_imports.py](../../../tests/api/test_web_layer_imports.py)
> блокирует регрессию.

## 4. HTML-структура

Снимок на 2026-09-17. `pages.py` и `fragments.py` давно стали пакетами, а
`db_resolver.py` удалён (WEB-040) — прежняя версия этого раздела помечала ❌
семь уже отгруженных шаблонов и ссылалась на удалённый файл.

```text
cod_doc/api/web/
├── __init__.py            # re-export pages_router / fragments_router
├── pages/                 # одна страница = один модуль (19 шт.)
├── fragments/             # HTMX swap-цели (tasks_status, tasks_fields, sections)
├── dates.py               # фильтры времени — единственная точка (ADO-154)
├── markdown.py            # свой рендерер, без библиотеки
├── errors.py              # WebError → alert-баннер + flash-cookie
└── templates_env.py       # Jinja2Templates, фильтры, globals, cache-bust

cod_doc/templates/web/     # 50 файлов
├── base.html              # <html>, htmx, mermaid, hljs, тема, #alerts
├── _layout/project_tabs.html   # единственный источник таб-бара
├── index.html, settings.html, standards/
├── project/               # 26 страниц проекта
└── _frag/                 # 19 HTMX-фрагментов

cod_doc/static/
├── app.css                # только @import трёх партиалов
├── css/_base.css          # дизайн-токены, каркас, .grid, .crumbs, .tabs
├── css/_components.css    # ~55 секций компонентов
├── css/_task_detail.css   # композиция детальной страницы
├── cod_doc_app.js, cod_doc_ws.js, htmx.min.js
```

Правило переиспользования (ADO-133): новая страница берёт разметку из общего
словаря — `.page-header`, `.filter-bar`, `.grid`, `.task-card`,
`.settings-form` + `.field` + `.form-actions`, `.badge`, `.task-hero`. Свой
класс заводится только под то, чему аналога нет, и **сразу с правилом**:
вкладка ADR полгода рисовалась браузерным дефолтом именно потому, что её 18
классов `adr-*` не имели ни одного правила. Стережёт
`tests/api/test_web_adr.py::test_no_dead_adr_selectors`.

Важная деталь словаря: у `.field` и `.form-actions` **нет собственных правил** —
существуют только `.settings-form .field`, `.docs-import-form .field` и т.п.
Без класса-предка на самой форме эти классы снова окажутся мёртвыми.

## 5. UX-инварианты

- Каждая страница рендерится за один SQL-запрос к данным + один к stats. Никаких N+1.
- Inline-редактирование (статус задачи, патч секции) идёт через HTMX `hx-post` → сервер возвращает HTML-фрагмент строки/секции, который заменяет старый. Никаких JSON-API в этих эндпоинтах — только HTML. JSON-вариант остаётся в `/api/*`.
- Любая ошибка сервиса (NotFound, Conflict, Validation) выводится в виде alert-баннера сверху страницы (HTMX target `#alerts`) либо красным текстом рядом с полем. Нет молчаливых редиректов.
- Все формы — обычные `<form method="post">`, работают и без JS. HTMX — прогрессивный enhancement.
- В URL-ах используется `slug` проекта и `doc_key` / `task_id` — те же ключи, что в БД и MCP. Это даёт совпадение URL ↔ ссылка в markdown.
- **Время форматирует шаблон, а не хендлер (ADO-154).** Страница отдаёт доменное значение как есть (`datetime` или ISO-строку из сервиса), шаблон выбирает форму фильтром из [`cod_doc/api/web/dates.py`](../../../cod_doc/api/web/dates.py): `relative_time` (свежесть), `short_datetime` (`2026-09-17 14:03`), `short_date`, `ts_tooltip` (полный ISO в `title=`, не в ячейке). `.isoformat()` в `cod_doc/api/web/pages/` законен **только** при сериализации — `JSONResponse` или JSON-файл на диске, — но никогда для контекста шаблона. `strftime`, `replace("T", " ")` и срезы `[:10]`/`[:19]` в шаблонах запрещены: до ADO-154 их было восемь штук, и каждый ломался по-своему. Стерегут `tests/api/test_web_template_dates.py` (линт по исходникам) и `tests/api/test_web_raw_datetime_guard.py` (инвариант на отрендеренной странице).

## 6. Live-операции и реплей прогона

Раздел приведён к коду в ADO-115. До этого он описывал систему, которой нет:
обещал SSE (`hx-ext="sse"`) и роут отмены `DELETE /p/{slug}/run/{run_id}`,
которого в приложении не существует.

**Живая лента — WebSocket, а не SSE.** Консоль агента подписана на
[`cod_doc_ws.js`](../../../cod_doc/static/cod_doc_ws.js), тот же канал, что
в [webhooks.py](../../../cod_doc/api/webhooks.py#L120). Переписывать на SSE
ради соответствия документу не надо — надо было починить документ.

**Отмена — `POST /api/daemon/stop`**, а не `DELETE` по прогону.

**Реплей.** Шаги прогона (`agent.thinking`, `agent.tool_call`,
`agent.tool_result`, `agent.error`, `agent.started`, `agent.stopped`) пишутся
в `activity_event` с `run_id` и `scope_kind='run'` — поэтому
`/p/{slug}/run/{run_id}` показывает тот же таймлайн после перезагрузки.
Kind'ы в реплее и в живой ленте совпадают намеренно: шаблон строит
`kind-<хвост>`, JS строит тот же класс из живого события, и одна разметка
строки обслуживает оба случая.

До ADO-115 шаги никуда не писались: лента жила только в шине, а
`/run/<id>` находил ноль строк и показывал «run упал до первого write-tool».
Прогоны, созданные раньше, так и останутся с пустым экраном — он про это
теперь и говорит.

**Обрезка и полный текст.** В `activity_event` текстовое поле шага обрезано
до 2000 символов, в БД пишется не больше 500 шагов на прогон (ровно тот
`limit`, который страница и запрашивает). Полное тело каждого шага лежит
рядом, в `<project>/.cod-doc/runs/<run_id>.jsonl`, и достаётся роутом
`GET /p/{slug}/run/{run_id}/step/{index}` по кнопке «показать целиком».
Подробности контура — в
[`agents-and-skills.md`](agents-and-skills.md#5-прогоны-оркестратора-и-их-шаги).

**ADR-012 не отменяется.** В ленте прогона видны шаги оркестратора, а не
мутации через MCP/CLI/REST: у последних `run_id IS NULL`, и это ожидаемое
состояние, а не пропущенная запись.

## 7. Соответствие сервисам и DI-конвенция

Web-страница не имеет права обходить сервис. Правило проверяется в `cod-doc audit`
(`web_calls_services_only`) и в банлисте импортов (ruff
`flake8-tidy-imports.banned-module-level-imports` после WEB-040).

| Страница | Разрешённые модули | Запрещено |
|----------|-------------------|-----------|
| `/` | `cod_doc.config`, `cod_doc.api.deps` | `cod_doc.infra.*` |
| `/p/{slug}/*` | `cod_doc.services.*`, `cod_doc.api.deps`, `cod_doc.domain.entities` (только enums) | `cod_doc.infra.*`, ORM-модели |
| `/settings` | `cod_doc.config`, `cod_doc.api.deps` | `cod_doc.infra.*` |

### DI: как страница получает DB session

Резолв «slug → SQLAlchemy Session + project_db_id» — единственный способ
работы с per-project БД из web-слоя. После закрытия WEB-040 он живёт в
[cod_doc/api/deps.py](../../../cod_doc/api/deps.py) как FastAPI dependency:

```python
# целевой контракт (после WEB-040):
def get_project_db(slug: str) -> tuple[Session, int]: ...
# возвращает (session, project_db_id) или поднимает HTTPException:
#   404 — проекта нет либо его БД не инициализирована;
#   503 — БД на месте, но её схема разъехалась с головой миграций
#         (тело: {"code": "schema_mismatch", "project", "detail", "hint"}).
# session — из кэшированного Engine-а (см. WEB-005)
```

> **STO-026 (2026-09-07):** рассинхрон схемы отличим от «проекта нет».
> `get_engine_for_slug` по-прежнему отдаёт `None` в обоих случаях — кому нужна
> разница, зовёт `deps.resolve_engine(slug)` и читает `schema_error`. Так
> сделаны `get_project_db` и legacy-эндпоинты задач; graceful-страницы
> (`try_open_project_db`) намеренно оставлены с общим «БД не инициализирована»:
> список не место для диагностики миграций.

Запрещено:
- `from cod_doc.infra.db import make_engine`,
- `from cod_doc.infra.repositories import ProjectRepository`,
- импорт ORM-моделей `from cod_doc.infra.models import …`.

Разрешено:
- `from cod_doc.domain.entities import TaskStatus, DocumentStatus, …` — только
  enums и dataclass-ы домена; они не привязаны к БД.

Прямой доступ из Web к `cod_doc.infra.db` или ORM-моделям — запрещён.

> **Закрыто (2026-05-02):** WEB-040 + WEB-005 закрыты; web-слой больше не
> импортирует `cod_doc.infra.*`. Регрессии ловятся AST-тестом
> [tests/api/test_web_layer_imports.py](../../../tests/api/test_web_layer_imports.py).

### Как добавить новую web-страницу (DI-pattern)

Recipe для нового handler'а в `cod_doc/api/web/pages.py` или `fragments.py`:

```python
from typing import Annotated
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from cod_doc.api.deps import get_project, get_project_db, try_open_project_db
from cod_doc.api.web.templates_env import templates
from cod_doc.services import doc_service as docs

router = APIRouter()

# ── Strict (404 если БД не готова) ───────────────────────────────────
@router.get("/p/{slug}/something")
def page_strict(
    request: Request,
    slug: str,
    db: Annotated[tuple[Session, int], Depends(get_project_db)],
):
    proj = get_project(slug)
    session, project_db_id = db
    # use session through services only — never `from cod_doc.infra...`
    items = docs.list_for_project(session, project_db_id)
    return templates.TemplateResponse(request, "..", {...})

# ── Graceful (рендер с warning если БД не готова) ────────────────────
@router.get("/p/{slug}/something-graceful")
def page_graceful(request: Request, slug: str):
    proj = get_project(slug)
    items = []
    db_available = False
    with try_open_project_db(slug) as (session, project_db_id):
        if session is not None and project_db_id is not None:
            db_available = True
            items = docs.list_for_project(session, project_db_id)
    return templates.TemplateResponse(request, "..", {..., "db_available": db_available})
```

Choosing between strict and graceful: **detail pages** (entity-by-id) →
strict (404 если БД нет). **List pages** (overview, table) → graceful
(показать warning, не падать). Cross-project guard для entity-id
endpoints — service-helper типа `plan_service.get_for_project(...)`.

## 8. Тестирование

- **Smoke**: `fastapi.testclient.TestClient`, каждая страница 200 на seed-проекте.
  Suite — `tests/api/`; на 2026-09-18 — 464 теста (снимок, число растёт).
- **Error-branch coverage** (часть DoD каждой write-path задачи):
  - валидация формы (400 на garbage),
  - конфликт ревизий (`RevisionConflictError`),
  - нарушение FK (`IntegrityError`),
  - доменный отказ (`ValueError` от сервиса).
  Без всех четырёх веток — не закрывать write-path.
- **Snapshot-тесты HTML-фрагментов** — нет, и не планируем. Фрагменты тестируются
  через service-тесты + smoke-структурные ассерты (`'badge-pending' in r.text`).
  HTML-snapshot шумит на каждой косметической правке.
- **Инварианты отрендеренной страницы** — можно и нужно, это не снапшот: они слепы
  к косметике и ловят класс ошибки, а не конкретную разметку. Действующий —
  `tests/api/test_web_raw_datetime_guard.py`: ни одна страница не отдаёт
  `str(datetime)` с микросекундами, `repr` datetime и ISO-`T` в видимом тексте.
  Такой тест обязан содержать проверку собственной не-вакуумности (сид реально
  наполняет страницу датами), иначе он зеленеет на пустом месте.
- **Линт по исходникам шаблонов** — `tests/api/test_web_template_dates.py`, по образцу
  `tests/test_tool_naming_style.py`: дата печатается только через одобренный фильтр,
  allowlist-ратчет внутри теста может только уменьшаться.
- **E2E (Playwright)** — отложено до закрытия §3. Триггер: появление ≥3 многошаговых
  сценариев (например, «создать → редактировать секцию → откатить ревизию»).

## 9. Roadmap

Реализация — [roadmap/web-frontend-task-plan.md](../roadmap/web-frontend-task-plan.md). Зависимости от ядра:

- Section A (scaffold) — независимо.
- Doc/Task/Plan-страницы — после соответствующих сервисов (COD-010 ✅ / COD-011 ✅ / COD-012 ✅).
- Revisions — после COD-015 ✅.
- Live-консоль — после стабилизации `Orchestrator` (вне этого плана).

## 10. Альтернатива, отвергнутая на старте

**SPA (Vite + React + TanStack Query).** Преимущества: богатые виджеты (drag-n-drop в плане, интерактивный граф), переиспользование на mobile. Недостатки на текущем этапе:

- Дублирование схем (TS-типы vs Pydantic) или генератор OpenAPI → лишний слой.
- Отдельный билд-пайплайн, отдельный deploy.
- CORS, токены, devtools.
- Регрессии по принципу «UI отстаёт от CLI/MCP» — то самое, чего избегаем по [ARCHITECTURE.md §1](../ARCHITECTURE.md).

Возврат к SPA возможен, когда понадобится один из non-goals выше (мобайл, интерактивный граф). До этого — server-rendered.

---

## 11. Текущее состояние (2026-05-02)

Срез по факту реализации. Поддерживается в синхроне с
[roadmap/web-frontend-task-plan.md](../roadmap/web-frontend-task-plan.md) и
[audit/2026-05-02-section-web-frontend.md](../audit/2026-05-02-section-web-frontend.md).

### 11.1 Метрики

| Метрика | Значение |
|---|---:|
| Endpoints shipped | **13 / 14** (~93 %) |
| LOC python (`api/web`) | ~900 |
| LOC templates | ~600 |
| LOC `app.css` | ~370 |
| Web-tests | 137 (`pytest tests/api/ -q` ⇒ зелёные) |
| Vendored JS | `htmx.min.js` v2.0.4 |
| Зависимостей в `pyproject.toml` сверх baseline | **0** (как обещано §2) |

### 11.2 Что работает «сегодня»

- **Список проектов** (`/`) — все registered проекты, их stats, warning при unconfigured.
- **Дашборд проекта** (`/p/{slug}`) — 7 KPI-карточек, MASTER preview (первые 80 строк),
  ссылка «Открыть целиком», табы.
- **Документы** (`/p/{slug}/docs` + `/p/{slug}/docs/{doc_key:path}`) — список, split-layout
  body+sections, graceful warning «БД не инициализирована».
- **Задачи** (`/p/{slug}/tasks`) — таблица с фильтром по статусу, color-coded badges + priority,
  HTMX inline status update (POST `/{task_id}/status`), `<noscript>` fallback,
  POST/Redirect/GET для не-HTMX клиентов.

### 11.3 Архитектурный долг

| Долг | Где | Закрывается в |
|---|---|---|
| ~~Web → infra direct import~~ | ~~`db_resolver.py`~~ | ✅ **WEB-040** done 2026-05-02 |
| ~~Engine на каждый запрос~~ | ~~`db_resolver.py`~~ | ✅ **WEB-005** done 2026-05-02 |
| ~~Index N+1 (`Project.stats()` per project)~~ | ~~`pages.py:27-35`~~ | ✅ **WEB-013** done 2026-05-02 |
| ~~Tabs дублируются в 3 шаблонах, в `doc_show` отсутствуют~~ | ~~`templates/web/project/*`~~ | ✅ **WEB-041** done 2026-05-02 |
| ~~Tabs ведут на 404 для нереализованных страниц~~ | ~~shared~~ | ✅ **WEB-041** done 2026-05-02 |
| ~~`<div id="alerts">` без модели — ошибки молча теряются~~ | ~~`base.html` + `fragments.py`~~ | ✅ **WEB-022** done 2026-05-02 |
| ~~`doc_show` body — raw markdown без anchor'ов~~ | ~~`doc_show.html`, `pages.py:162`~~ | ✅ **WEB-006** done 2026-05-02 |
| ~~`status_options` дубль~~ | ~~`pages.py:147`, `fragments.py:52`~~ | ✅ **WEB-041** done 2026-05-02 |

Полный разбор — в audit-отчёте от 2026-05-02 (см. ссылку выше).

## 12. Changelog

| Дата | Событие |
|------|---------|
| 2026-04-28 | Создан capability-документ (status: draft). |
| 2026-05-02 | Section A (Scaffold) + WEB-010/011 закрыты. Capability переведён в `active`. §3 расширен колонками Status/Task; §4 — пометкой «целевая структура», явное реальное состояние; §7 — DI-конвенция и ссылка на WEB-040; §8 — error-branch coverage в DoD; добавлен §11 «Текущее состояние». См. audit-отчёт `2026-05-02-section-web-frontend.md`. |
| 2026-08-28 | ADO-011: §3 синхронизирован со всеми живыми web-роутами (87 endpoints). Устранён WR-1 `/static/{path}`. |