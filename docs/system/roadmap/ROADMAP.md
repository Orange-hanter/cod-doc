---
type: index
scope: cod-doc-roadmap
status: active
source_of_truth: true
owner: cod-doc core
created: 2026-06-05
last_updated: 2026-12-26
audience: [contributors, agents]
related_docs:
  - ../MASTER.md
  - task-graph.md
  - ../../../proposals/README.md
  - ../audit/2026-07-29-state-of-the-project.md
  - ../../adoption-playbook.md
  - ../../../proposals/22-symbiosis-zairgrush-orakul.md
---

# COD-DOC — Roadmap (canonical index)

> Единая точка приоритизации поверх всех task-планов, RFC и аудитов.
> Пересобран 2026-07-29 после [state-of-the-project audit](../audit/2026-07-29-state-of-the-project.md):
> Трек A (стабилизация) закрыт 12/13, и главный дефицит сместился с качества
> кода на **отсутствие использования**.

## Правило источника истины

1. **БД приложения (`.cod-doc/state.db`) — source of truth для трекаемых задач.**
   Статус задачи определяется записью в БД, а не markdown.
2. **Код — арбитр при расхождении.** Если БД и markdown спорят — смотрим, что
   реально реализовано (`file:line` + тест), и приводим оба к нему.
3. **markdown Progress Overview — вторичен**, обновляется из БД/кода.

Процедура сверки формализована в skill
[`ground-truth-reconcile`](../../../cod_doc/skills/ground-truth-reconcile/SKILL.md).

## Navigation

- [System MASTER](../MASTER.md) · [Task graph](task-graph.md)
- [Proposals (RFC 01–21)](../../../proposals/README.md)
- [State-of-the-project audit 2026-07-29](../audit/2026-07-29-state-of-the-project.md)
- [Adoption playbook](../../adoption-playbook.md)

## Где мы находимся

Проверено прогоном 2026-07-29, не переписано из прошлых отчётов:

| Измерение | Состояние |
|---|---|
| Тесты / линт / типы | 1356 passed · ruff clean · mypy clean (287 файлов) |
| Drift | 106 документов `in_sync`, 0 расхождений |
| Планы | 5 планов, 0 issues в `plan audit` |
| Задачи | 179 `done` · 25 `pending` · 5 `cancelled` |
| Поверхность | 103 MCP-тула · 12 скиллов · 6 ADR · 25 stories |
| **Внешних пользователей** | **0 проектов, кроме самого cod-doc** |

Последняя строка — и есть новый приоритет.

## Ground-truth состояние планов

Числа здесь не хранятся: они устаревали между сверками. Актуальные
`done / total / remaining` отдаёт БД: MCP `plan_list(project="cod-doc")`, по
одному плану — `cod-doc plan show <scope> -p cod-doc`. Таблица отвечает на два
вопроса: какие планы есть и из какого RFC они выросли. Новый план или смена его
состояния — строка здесь.

`cancelled` терминален наравне с `done` и в остаток не входит; `backlog` входит:
это отложенная работа (ADO-078).

| План | Состояние | Откуда и что |
|---|---|---|
| **context-orchestrator-2026-12** | 🔄 в работе | [RFC 43](../../../proposals/43-context-orchestrator.md): контекст приложения вокруг намерения. Порядок секций A → D → B → E → G → F → C |
| **tech-debt** | 🔄 в работе | Технический долг по темам; префикс `DEBT`. Открытое из секции D `adoption-2026-08` |
| **web-ui** (трек W) | 🔄 в работе | Бывшая секция I `adoption-2026-08`; префикс новых задач `WUI` |
| **storage-parity** (трек S) | 🔄 в работе | Hub и PostgreSQL; бывшая секция G и SYM-011. Критерий выхода — трек S ниже |
| **cloud-remote-2026-10** | 🔄 в работе | [RFC 29](../../../proposals/29-cloud-remote-sync.md), ADR-016/017: репликация проекта по модели git |
| **relation-graph-2026-12** | 🔄 в работе | [RFC 39](../../../proposals/39-relation-graph.md). Фазы C и D — после проверки критериев §8 |
| **adr-registry-2026-10** | 🔄 в работе | [RFC 34](../../../proposals/34-adr-registry.md): связи, сигналы и полки ADR |
| **tasks-screen-2026-12** | 🔄 в работе | Экран задач: вкладки «Цикл» и «Эпики»; макет в `design/cod-doc.pen` |
| **idea-intake-2026-12** | 🔄 в работе | [RFC 31](../../../proposals/31-idea-intake.md): приём идей и точка обязательства |
| **flow-2026-10** | 🔄 в работе | [RFC 33](../../../proposals/33-flow-attention-quality-budget.md): поток, внимание, качество, бюджеты |
| **open-questions-2026-09** | 🔄 в работе | Открытые вопросы — сущность в БД |
| **agent-fit-2026-09** | 🔄 в работе | [RFC 27](../../../proposals/27-agent-fit.md) выпущен в v1.5.0; остались повторный замер и доработки по нему |
| **auto-curator-2026-09** | 🔄 в работе | [RFC 28](../../../proposals/28-auto-curator.md), фаза 1 |
| [stabilization-2026-06](../audit/2026-07-29-state-of-the-project.md) | 🔄 в работе | Остаток — STB-023 (`activity_subscribe`), закрыт до реального event-driven сценария |
| **stream** | 🔄 постоянный | Работы без RFC |
| **auto-curator-2-2026-12** | ⏳ не начат | [RFC 28](../../../proposals/28-auto-curator.md), фаза 2: сервис куратора с очередью |
| **rfc-lifecycle-2026-10** | ⏳ не начат | [RFC 30](../../../proposals/30-rfc-lifecycle.md): собственный статус RFC |
| **delivery-cycles-2026-11** | ⏳ не начат | [RFC 38](../../../proposals/38-delivery-cycles.md): срок есть только у цикла поставки |
| **question-kinds-2026-12** | ⏳ не начат | [RFC 40](../../../proposals/40-question-kinds.md): вид вопроса и обоснование |
| **diagram-pele-2026-12** | ⏳ не начат | [RFC 41](../../../proposals/41-diagram-renderer-pele.md): mermaid → pele |
| **web-accounts-2026-10** | ⏳ не начат | Пользователи и роли в вебе без shell на сервере |
| **task-quality-gates** | ⏳ не начат | Гейты против пустых задач (анализ `NXT-*` в ZAIrgRush) |
| **story-task-linkage-2026-09** | ⏳ не начат | Связь история ↔ задача как инвариант |
| **best-practices-2026-10** | ⏳ не начат | Пробелы по сверке с практиками ведения документации |
| **assist-2026-11** | ✅ закрыт | [RFC 37](../../../proposals/37-page-assistant.md): ассистент на странице |
| **personas-2026-12** | ✅ закрыт | [RFC 42](../../../proposals/42-story-personas.md): справочник ролей историй |
| **roadmap-2026-10** | ✅ закрыт | [RFC 36](../../../proposals/36-roadmap-planner.md): порядок планов и прогноз |
| **doc-curator-2026-09** | ✅ закрыт | [RFC 25](../../../proposals/25-doc-curator-agent.md): агент — куратор документации |
| **adoption-2026-08** | ✅ закрыт 2026-10-03 | Распилен на `web-ui`, `storage-parity` и `tech-debt`; [аудит закрытия](../audit/2026-10-03-adoption-2026-08-closure.md) |
| [paperclip-adoption-task-plan](paperclip-adoption-task-plan.md) | ✅ закрыт | RFC 01–15 |
| [adr-system-task-plan](adr-system-task-plan.md) | ✅ закрыт | Реестр ADR |
| [observability-and-indexing-task-plan](observability-and-indexing-task-plan.md) | ✅ закрыт | Наблюдаемость и индексация |
| [cod-doc-bootstrap](cod-doc-task-plan.md) | ✅ закрыт | Первый план проекта |

Без плана в БД, закрыты до переезда задач в неё:
[refactor-large-files](refactor-large-files-task-plan.md),
[web-frontend](web-frontend-task-plan.md),
[audit-followups](audit-followups-task-plan.md),
[agent-tools-completion](agent-tools-completion-task-plan.md).
RFC 16–21 (hackathon-track) отбракованы 2026-08-29 (ADO-056), пометки — в
[proposals/README.md](../../../proposals/README.md).

## Смена приоритета: почему Adoption вперёд фич

Сверка 2026-07-29 дала четыре находки, указывающие в одну сторону:

- **F2** — `repo_file`/`repo_symbol` были пусты: собственная capability
  (OBI-030) ни разу не запускалась на собственном проекте.
- **F5** — `~/.cod-doc/config.yaml` содержит `model: test/model` и один
  зарегистрированный проект — временную директорию pytest.
- **F6** — в корне нет README: проект нечем объяснить за 30 секунд.
- **F7** — **`doc export` повреждает документ** (склейка preamble с первым
  заголовком, потеря H1, подмена `type`). Не всплывало, потому что этой
  дорогой ни разу не прошли.

F7 — решающий аргумент. «Markdown — только проекция, генерируется из БД при
export» — центральное обещание [VISION §2](../VISION.md), и оно сейчас не
работает. Догфудинг нашёл за вечер то, чего не нашли 1356 тестов, два
LLM-ревью и три аудита: все они смотрели на код, а не пользовались им.

Инструмент, не заведённый ни на одном реальном проекте, **не проверен там,
где он ломается**. Поэтому:

> **Решение: Трек C (Adoption) приоритетнее Трека B (hackathon-фичи).**
> **ADO-010 (export) шёл вперёд обоих** — экспортом нельзя было пользоваться
> на пилотах, пока он портил документы. Закрыт 2026-08-25.

## Смена пилотов: программа Symbiosis (2026-08-25)

Решением владельца пилоты переназначены с «спокойных» репозиториев на два
живых, дающих обратный поток данных
([RFC 22](../../../proposals/22-symbiosis-zairgrush-orakul.md)):

- **ZAIrgRush** (пилот №1, ADO-016) — мульти-агентная петля разработки со
  свободным экспериментальным слотом E5 «Дрейф docs↔code»; cod-doc заходит
  туда как вариант C этого эксперимента.
- **Orakul / ai-review** (пилот №2, ADO-017) — LLM-ревью PR без БД; cod-doc
  становится хранилищем находок (дедуп, стабильность) и детерминированным
  drift-гейтом, которого у них нет.

Симбиоз двунаправленный: cod-doc отдаёт спеки/ADR/контекст, пилоты
возвращают findings, коммиты и измерения. ADO-003/ADO-004 закрыты как
`cancelled` с указанием причины; STB-012 закрыт как `cancelled`
(re-scoped в ADO-013). ADO-010 разбит на два этапа (guard сейчас,
byte-identical round-trip — перед первым `doc export` наружу).
Декомпозиция программы — секция E плана `adoption-2026-08` (SYM-001…011).

## Треки

### Трек RFC 25 — Doc-curator — **закрыт 2026-09-20**

Дефолтный ИИ-агент больше не исполняет продуктовые задачи. Роль: корпус,
доступность, поиск. Контракт — [RFC 25](../../../proposals/25-doc-curator-agent.md);
план в БД — **`doc-curator-2026-09`** (`cod-doc plan ready doc-curator-2026-09 -p cod-doc`),
18/18 задач `done`. Очередь ADO-/SYM- на профиле `standard` не отменяется —
её берёт человек или coding-агент, не оркестратор.

| Секция | Содержание | Статус |
|---|---|---|
| A | Политика: скилл `orchestrator`, VISION, AGENTS.md, MASTER | ✅ done (3/3) |
| B | Своп `AGENT_TOOLS` + MCP `ctx_search` (обёртка `search_service.search`) | ✅ done (6/6), аудит [2026-09-19-doc-curator-section-b.md](../audit/2026-09-19-doc-curator-section-b.md) |
| C | Качество поиска: пустой индекс, бюджет, кросс-проект (SYM-011) | ✅ done (6/6), аудит [2026-09-20-doc-curator-section-c.md](../audit/2026-09-20-doc-curator-section-c.md); полный кросс-проектный скоуп RFC 22 §3.6 (`[[doc:slug:key]]`, Chroma-фильтр, `GET /api/v1/search`) остаётся STO-015/SYM-011 в `adoption-2026-08` |
| D | `curator_next` (CUR-016) + ревизия daemon `cod-doc agent run` (CUR-017, legacy) | ✅ done (3/3), аудит [2026-09-20-doc-curator-section-d.md](../audit/2026-09-20-doc-curator-section-d.md) |

### Трек RFC 27 — Agent fit — **закрыт 2026-09-27 (v1.5.0)**

Замер 2026-09-23: за 40 сессий coding-агент 407 раз читал `state.db` SQL-ом
в обход тулов — больше, чем сделал MCP-вызовов вообще (398). Контракт —
[RFC 27](../../../proposals/27-agent-fit.md); план в БД —
**`agent-fit-2026-09`** (`cod-doc plan ready agent-fit-2026-09 -p cod-doc`).
Порядок: B → A → D → C → F → E.

| Секция | Содержание | Задачи |
|---|---|---|
| A | Выдача по бюджету: единая строка дрейфа, `curator_next` ≤ 8 КБ, компактный `plan_ready` | AFT-001…003 ✅ done, аудит [2026-09-27-agent-fit-sections-a-c-d-e.md](../audit/2026-09-27-agent-fit-sections-a-c-d-e.md) |
| B | Роль по профилю: `coder` на `standard`/`full`, карточка `agent_pick` без `orchestrator` | AFT-004…005 ✅ done (2/2), аудит [2026-09-23-agent-fit-section-b.md](../audit/2026-09-23-agent-fit-section-b.md) |
| C | Чтение без SQL: фильтры `task_list`, `plan_list`/проектный прогресс, лента ревизий, `doc_section_get`, `context_get(task)` | AFT-006…010 ✅ done, аудит [2026-09-27-agent-fit-sections-a-c-d-e.md](../audit/2026-09-27-agent-fit-sections-a-c-d-e.md) |
| D | Надёжный `task_create`: префикс из плана, коллизии без `IntegrityError` | AFT-011 ✅ done, аудит [2026-09-27-agent-fit-sections-a-c-d-e.md](../audit/2026-09-27-agent-fit-sections-a-c-d-e.md) |
| E | `local_only` в ready-выборке | AFT-012 ✅ done, аудит [2026-09-27-agent-fit-sections-a-c-d-e.md](../audit/2026-09-27-agent-fit-sections-a-c-d-e.md) |
| F | Канон скиллов — плагин, инструкции без `sqlite3`, один хук, скрипт-метрика | AFT-013…017 ✅ done, AFT-018 backlog; аудит [2026-09-27-agent-fit-section-f-and-plan-closure.md](../audit/2026-09-27-agent-fit-section-f-and-plan-closure.md) |

### Трек RFC 29 — Cloud remote — **принят 2026-10-11**

Проект живёт одной `state.db` на машине: второй машины, команды и бэкапа нет.
Контракт — [RFC 29](../../../proposals/29-cloud-remote-sync.md) (решения Q-007…Q-017,
контракты §10, DoD §11.1); решения — ADR-016 (команда через реплики) и ADR-017
(идентичность и захват операций), оба приняты 2026-10-11. План в БД —
**`cloud-remote-2026-10`**. Порядок: A → B → C, D и E параллельно после B, F по ходу. Предусловия:
STO-018 и STO-024 закрыты миграцией `0047_project_scoped_uniques`, STO-023 и STO-029
(поиски по ключам и по `task_id` без `project_id`) и STO-030 (write-пути задач по
`task_id`) закрыты тем же PR #193 — все пять задач в секции A плана `storage-parity`
(`cod-doc plan show storage-parity -p cod-doc`); вне плана блокеров у секции A нет. Очередь: `cod-doc plan ready cloud-remote-2026-10 -p cod-doc`.

| Секция | Содержание | Задачи |
|---|---|---|
| A | Реестр классов, миграции `uid`/`rank`, HLC, хук захвата, снятие bulk-записи в authored | CLO-001…009 |
| B | Changeset, `RemoteStore`/`FileRemote`, push, pull, дайджест, CLI и MCP | CLO-010…016 |
| C | `sync_conflict`, LWW, 3-way, статус, рёбра, tombstone, натуральные ключи, ревизии, подсказки, куратор, сходимость | CLO-017…027 |
| D | `S3Remote`, снапшоты и clone, аренда номеров и checkout, эпохи, `restricted` | CLO-028…033 |
| E | Доступ, `/api/sync/v1`, Bearer и rate limit, роли, CLI доступа, Caddy | CLO-034…039 |
| F | Рутина `sync`, ARCHITECTURE/DATA_MODEL, capability и скилл, финальный прогон на двух машинах | CLO-040…043 |

Adoption (ниже) остаётся программой пилотов. Агент в пилотах — источник
контекста и санитар, не воркер, который закрывает чужой бэклог.

Задачи adoption жили в БД планом **`adoption-2026-08`**. 2026-10-03 план
закрыт и распилен ([аудит](../audit/2026-10-03-adoption-2026-08-closure.md)): открытое уехало в `web-ui`,
`storage-parity` и `tech-debt`, таблицы треков C/D/E ниже — история.
Очереди: `cod-doc plan ready <web-ui|storage-parity|tech-debt> -p cod-doc`.

### Трек C — Adoption (приоритет)

Цель: cod-doc используется на ≥ 2 реальных проектах владельца, и обратная
связь оттуда правит бэклог. Сценарии по типам проектов —
[adoption-playbook.md](../../adoption-playbook.md).

| ID | Задача | Приоритет | Блокируется |
|---|---|---|---|
| **ADO-001** | Починить `~/.cod-doc/config.yaml`: выкинуть `integration-test`, прописать реальную модель и ключ (F5) | critical | — |
| **ADO-002** | Корневой `README.md`: что это, кому, quick start, скриншот Web UI (F6) | high | — |
| ~~ADO-003~~ | ~~Пилот №1: Mushrooms Shuchin~~ — cancelled, пилот переназначен (RFC 22) | — | — |
| ~~ADO-004~~ | ~~Пилот №2: yana-reconciliation~~ — cancelled, пилот переназначен (RFC 22) | — | — |
| **ADO-016** | Пилот №1: `ZAIrgRush` (петля агентов, 28 root-доков, слот E5) | high | SYM-001, SYM-002, SYM-004, ADO-015, ADO-010 |
| **ADO-017** | Пилот №2: `Orakul` (371 док, Diátaxis, ai-review) | high | ADO-016 |
| **ADO-005** | Friction-лог: неделя в пилотах, ≥ 10 наблюдений из живой работы | high | ADO-016, ADO-017 |
| **ADO-006** | Закрыть top-3 находки friction-лога | high | ADO-005 |
| **ADO-007** | Routine `doc_drift` на пилотах — автопроверки вне cod-doc | medium | ADO-016 |

### Трек D — Остаточный долг (фоном)

> С 2026-10-03 открытый долг — план **`tech-debt`** (секции A–F по темам);
> таблицы ниже — опорные пункты на момент заведения.

| ID | Задача | Приоритет | Блокируется |
|---|---|---|---|
| ~~**ADO-010**~~ | ~~`doc export` повреждает документ (F7)~~ — **done 2026-08-25**: оба этапа. Guard (`--dry-run`, отказ писать поверх правки руками и в чужой checkout, `--force-write`) + byte-identical round-trip (71/71 дока `docs/`), миграция `0025_projection_fidelity` | — | — |
| **ADO-011** | Route drift: синхронизировать `capabilities/web-frontend.md §3` — 66 undocumented (F3) | medium | — |
| **ADO-012** | Поставить `audit --web-routes` в CI как advisory-шаг, чтобы дрейф не копился | medium | ADO-011 |
| **ADO-013** | Пересмотреть RFC #21: Tier-1 потерял основание после STB-010 (STB-012 закрыт `cancelled`, остаток живёт здесь) | medium | — |
| **ADO-015** | Enum `DocumentType`: + `design/audit/journal/plan/analysis/research/capability/audit-report` — 5 из 6 типов ZAIrgRush молча становятся `module-spec`; тихую подмену → предупреждение | medium | — |
| **ADO-014** | Актуализировать `capabilities/project-bootstrap.md`: `project new` vs `project add` + `init` | low | — |
| **STB-023** | `activity_subscribe` (SSE). Держать закрытым, пока не появится реальный event-driven сценарий | low | — |

Находки сверки 2026-09-02 (планирование M5) — очередь спринта, контракты в БД
(`task_doc key="contract"`):

| ID | Задача | Приоритет | Блокируется |
|---|---|---|---|
| ~~**ADO-070**~~ | ~~CI на main не был зелёным ни разу с 2026-05-06~~ — **done 2026-09-03** (`bcb32f2`): три слоя причин (alembic через `sys.executable -m`, герметичность окружения + таймаут 25 мин, хардкод `.venv/bin/python` и обёртки FastAPI 0.141). [Run 33765619088](https://github.com/Orange-hanter/cod-doc/actions/runs/33765619088) — success, все 7 джоб | — | — |
| ~~**ADO-069**~~ | ~~Красный гейт локально: v2-кейс отстал от адаптера~~ — **done 2026-09-03** (`3de0fd5`): негативный кейс на версию вне `_KNOWN_VERSIONS` + позитивный тест приёма v2 через API v1 | — | — |
| ~~**ADO-068**~~ | ~~Тесты пишут в реальный `~/.cod-doc/config.yaml`~~ — **done 2026-09-03** (`3de0fd5`): `config_dir()`/`config_file()` вместо import-time констант, `adapters.json` уважает `COD_DOC_HOME`; реестр вычищен, `cod-doc` зарегистрирован | — | — |
| ~~**ADO-066**~~ | ~~`capabilities`/`tool_search`/`tools_diff` падают под живым MCP-сервером~~ — **done 2026-09-03** (`3de0fd5`): тулы в async; тот же дефект в `snapshot_tools.py`; AST-гейт на `asyncio.run` под `cod_doc/mcp/` | — | — |
| **ADO-067** | `task_update`: description/acceptance/priority недоступны в MCP и CLI — агент не может грумить бэклог | high | — |
| **ADO-044** | Провенанс мутаций: run_id + audit_log + actor_kind — реализовать или снять контракт (консолидация ADO-043 + ADO-051) | medium | — |
| ~~ADO-043~~ | ~~audit_log мёртвая~~ — `cancelled` 2026-09-02, свёрнута в ADO-044 | — | — |
| ~~ADO-051~~ | ~~actor_kind startswith-эвристика~~ — `cancelled` 2026-09-02, свёрнута в ADO-044 | — | — |

### Трек W — Долг web-UI (план `web-ui`, бывшая секция I `adoption-2026-08`)

Сплошной UX-прогон 7–8 сентября 2026 завёл 58 задач ADO-098…ADO-155 и сложил их
в «Residual debt» вперемешку с миграциями и docs-долгом. Блок не двигался,
потому что у него не было ни собственной секции, ни очереди: ROADMAP о нём не
знал, рёбер зависимости нет ни у одной задачи. 2026-09-17 заведена секция **I
Web UI**, в неё перенесены 55 задач (ADO-116 и ADO-146 остались в «Residual
debt» — к вёрстке отношения не имеют).

Очередь — три волны; полная раскладка по PR с границами контрактов и
определением готовности живёт в плане сессии, здесь только порядок.

| Волна | Что | Задачи |
|---|---|---|
| 1 — сломанное и видимое | даты по всему UI; `---`/HTML-комментарии в рендерере; вёрстка вкладки ADR; переполнение kanban/revisions; рабочие ссылки Overview | ADO-154+106, ADO-111+112, ADO-133+136+135, ADO-121+122+153+126, ADO-109+107+152 |
| 2 — данные есть, UI не показывает | оживить брошенную ветку `worktree-story-sections` (готовая реализация, PR не открывался); replay консоли агента | ADO-143/144/145/140, ADO-146, ADO-157; ADO-115 |
| 3 — структурное | зоны навигации вместо 15 табов (поглощает 138/149/135/127/119), AI-потоки, Settings, крупные фичи | ADO-150 первой, далее 117/114/118/147/155, 101→103→104→102→105, 120/137/134/108/100 |

Предусловие волн (закрыто 2026-09-17): переносить задачу между секциями было
нечем ни на одной поверхности — добавлены `task_service.move_to_section`,
MCP `task_move_to_section` и CLI `cod-doc task move`.

**Состояние на 2026-09-18.** Волны 1 и 2 закрыты. Секция I — 18/58 (станет
19/58 с закрытием ADO-115). Считать прогресс волны только по секции I нельзя:
её задачи лежат в двух секциях сразу — ADO-146, ADO-157 и findings
ADO-159…164 числятся в «Residual debt», хотя сделаны той же волной.

| Волна | PR | Закрыто |
|---|---|---|
| 1 — сломанное и видимое | шесть PR | 15 задач: даты, рендерер, вкладка ADR, переполнения, ссылки Overview |
| 2 — данные есть, UI не показывает | #54, #55, #56, #57, #59, #60 | ADO-146, ADO-157, ADO-143/144/145/140, ADO-159/160/162/164, ADO-115 |

Волна 2 стоила шести PR вместо четырёх: три задачи (ADO-159/160/162) в первом
подходе были закрыты по плану исполнителя, а не по acceptance из БД, и
доделывались отдельно. Вывод записан в AGENTS.md §11 и стоит того, чтобы его
повторить: сверяйся с acceptance задачи, а не с собственным планом.

**Секция I — не только вёрстка, и это надо читать буквально.** Две задачи
волны 2 к вёрстке отношения не имеют вовсе: ADO-115 (шаги прогона не
переживали процесс — контур телеметрии, ADR-015) и связка ADO-143/144/145
(секции историй и флаг acceptance-критерия — доменная модель и три
поверхности). Планируя волну 3, не считайте «секция I» синонимом «CSS».

Открыто из волны 2, сознательно: ADO-161 (гонка `next_position` ждёт переезда
на Postgres — на SQLite закрыть нечем), ADO-186 (горизонтальная полоса на
390px у общего хрома), ADO-187 (два теста краснеют от нагрузки, а не от кода).

Найдено попутно и требует решения владельца: у проекта **orakul нет БД** —
только legacy-YAML, `state.db` отсутствует. Формулировки acceptance вида «на
orakul разбирается заметная доля из 33» в ADO-143/144 оказались непроверяемы;
33 истории orakul живут только в markdown. Бэкфилл
`scripts/backfill_orakul_story_sections.py` лежит в репозитории с баннером
«ONE-SHOT, НЕ ВЫПОЛНЕН» — запускать его пока не на чем.

### Трек S — Storage parity (план `storage-parity`)

**Откуда.** ADR-010 (принят 2026-09-06) закрепил два
профиля хранения — embedded SQLite и PostgreSQL — вместо трёх, обещанных
ADR-005 и ARCHITECTURE §4.1/§8. Сверка кода с этим решением в тот же день
завела **STO-001…020**: где документация обещает несуществующее (STO-001,
STO-003, STO-025), где миграции SQLite-only (STO-005, STO-019, STO-020, STO-007),
где нет Postgres-драйвера и CI-джобы (STO-004, STO-013), где репозитории слепы
к проекту в общей hub-БД (STO-018, STO-023, STO-024). Назавтра hub-режим в
бою дал **STO-021, STO-026…028** — резолверы, игнорирующие `db_url`; они
закрыты. Полный разбор происхождения — в [аудите закрытия adoption-2026-08](../audit/2026-10-03-adoption-2026-08-closure.md).

**Приоритет:** medium — предпосылка M6 «Hub + кросс-проектность»; пилоты на
embedded SQLite не блокирует.

**Критерий выхода:** CI гоняет job `test-postgres` (upgrade head → downgrade
-1 → `pytest -m pg`, STO-013) и он обязателен; ни один глобальный UNIQUE не
мешает двум проектам в одной hub-БД (STO-018, STO-023, STO-024); кросс-проектный
поиск SYM-011 отдаёт сравнимо ранжированные хиты из всех проектов hub.

### Трек E — Symbiosis ([RFC 22](../../../proposals/22-symbiosis-zairgrush-orakul.md))

Фаза 0 (самопочинка, блокирует пилоты) → Фазы 1–5 (hub, findings, петля,
ai-review, кросс-проектность). Фазы 0–4 закрыты; Фаза 5 (SYM-011,
кросс-проектность) с 2026-10-03 — в плане `storage-parity` (трек S).

| ID | Задача | Приоритет | Блокируется |
|---|---|---|---|
| **SYM-001** | B1: `project add/init` создаёт БД + починить прескрипт онбординга в 3 доках | **critical** | — |
| **SYM-002** | SQLite hardening: WAL + busy_timeout + synchronous; dialect-guard FTS5 | high | — |
| **SYM-003** | Безопасность: bind 127.0.0.1 по умолчанию + loopback-гейт `POST /settings` | high | — |
| **SYM-004** | `import docs --exclude` | medium | — |
| **SYM-005** | Фаза 1: hub.db + миграции 0026/0027 + finding_service | high | SYM-002 |
| **SYM-006** | Фаза 1: реестр ingest-адаптеров + CLI ingest/ctx + api/v1 + MCP finding_*/ctx_* | high | SYM-005 |
| **SYM-007** | ADR-мост ZAIrgRush: 13 ADR → adr-система + decisions.jsonl | medium | ADO-016 |
| **SYM-008** | Фаза 2: ctx docs + патч петли ZAIrgRush (E5 вариант C) + git-трейлеры | medium | SYM-006, ADO-016 |
| **SYM-009** | Фаза 3: ingest ai_review pull-моделью + upstream-PR slimFinding + finding stability | medium | SYM-006 |
| **SYM-010** | Фаза 4a: ctx drift → PR-комментарий (гейт ссылок/frontmatter Orakul) | medium | SYM-009, ADO-017 |
| **SYM-011** | Фаза 5: кросс-проектный поиск + `[[doc:slug:key]]` + фикс Chroma L3 + `agent_pick --projects` | low | SYM-005 |
| **TSC-001..014** (PR #27, commit-ids) | [RFC 24](../../../proposals/24-structure-contracts-scenarios.md) §9, авторская половина: таблицы `scenario`/`scenario_step`/`scenario_link` (миграция 0032), сервис + валидаторы `SCV-*`, проекция в `docs/system/scenarios/`, CLI + MCP `scenario_*`, skill `scenario-author`. Эти ID жили в коммитах PR, не в живой БД. | **✅ done 2026-09-08** | — |
| **TSC-001** (DB, corpus) | Первый корпус: пять RFC 24 §9 kinds для `plan-management`, claims против кода | **✅ done 2026-09-13** | — |
| **TSC-002** (DB, corpus) | Остальные capability-группы: пять kinds каждая, code-true; cleanup коллизии ID | high | TSC-001 (DB) |
| **STR-001..004** | [RFC 24](../../../proposals/24-structure-contracts-scenarios.md): контур structure/contracts/scenarios — фазы 3–6 (сторона cod-doc), **доказательная половина**: снапшоты, `scenario_assessment` поверх готового scenario index, structure drift, triage; producer смержен в ai-reviewer 2026-09-03 | medium | — (SYM-005..009 done) |

### Трек B — Feature-трек (hackathon RFC, после C)

❌ **Отбракован целиком 2026-08-29 (ADO-056, M3-кикофф).** Сверка секций
«Текущее состояние» RFC 16–21 по коду + сопоставление с friction-логом M2
(ADO-005, записи #8/#10/#11/#14) показали: ни одна RFC не закрывает
зафиксированный спрос. Пометки — в
[proposals/README.md](../../../proposals/README.md). Порядок B-MVP/B-Scale
ниже — исторический контекст.

- ~~**B-MVP:** RFC 18 Vibecoder's Diary → RFC 19 Context-Scout → RFC 17 Living Specification.~~
- ~~**B-Scale:** RFC 16 AI-Pair-Hacker → RFC 20 Multi-Agent Standup.~~

Каждая RFC декомпозируется в отдельный план (`plan_create`) перед стартом —
см. skill [`rfc-authoring`](../../../cod_doc/skills/rfc-authoring/SKILL.md).

> **Замечание о перекосе.** 21 RFC против 5 планов: предложений написано
> вчетверо больше, чем фронтов работ. ~~Перед стартом Трека B стоит
> перечитать RFC 16–20 и отбраковать те, чья секция «Текущее состояние»
> устарела — как это случилось с RFC #21.~~ Выполнено 2026-08-29 (ADO-056):
> отбракованы все шесть.

## Три ближайших милстоуна

> **Активный спринт — M5 «Гейт, которому можно верить + симбиоз в бою»:**
> [sprint-m5-trustworthy-gate.md](sprint-m5-trustworthy-gate.md) — очередь без
> дат: 1) ADO-070 CI не зелёный ни разу с 2026-05-06, 2) ADO-069 единственный
> красный тест локально, 3) ADO-068 тесты пишут в реальный конфиг (регресс F5),
> 4) ADO-066 `capabilities`/`tool_search`/`tools_diff` падают под живым сервером,
> 5) ADO-067 `task_update` в MCP/CLI, 6) ADO-065 разбор E5-C, 7) SYM-010
> drift-гейт Orakul, 8) ADO-044 провенанс мутаций. Контракт каждой задачи —
> в БД, `task_doc key="contract"`.
> **M4 «Доказательство ценности» закрыт 2026-09-02:**
> [sprint-m4-proof-of-value.md](sprint-m4-proof-of-value.md) — audit
> [2026-09-02-sprint-m4-proof-of-value.md](../audit/2026-09-02-sprint-m4-proof-of-value.md);
> все четыре пункта очереди выполнены (ADO-062/064, ADO-063, ADO-040, SYM-009),
> E5-C доказан боевым прогоном за $0.98 с вердиктом «масштабируем».
> **M3 «friction-log leftovers» закрыт досрочно 2026-08-30:**
> [sprint-2026-08-30-m3-friction-log.md](sprint-2026-08-30-m3-friction-log.md)
> — audit [2026-09-06-sprint-m3-friction.md](../audit/2026-09-06-sprint-m3-friction.md);
> friction-лог обнулён (#8/#10/#11/#14 → ADO-058…061), стретчи ADO-039 и
> SYM-008 выполнены.
> Спринт H1 закрыт досрочно 2026-08-29:
> [sprint-2026-08-29-hardening-m3-kickoff.md](sprint-2026-08-29-hardening-m3-kickoff.md)
> — audit [2026-09-05-sprint-h1-hardening.md](../audit/2026-09-05-sprint-h1-hardening.md).
> M2 закрыт досрочно 2026-08-29: [sprint-2026-08-28-m2-feedback-loop.md](sprint-2026-08-28-m2-feedback-loop.md)
> — audit [2026-09-11-sprint-m2-feedback-loop.md](../audit/2026-09-11-sprint-m2-feedback-loop.md).
> Предыдущие спринты:
> [sprint-2026-08-27-m1-phase1.md](sprint-2026-08-27-m1-phase1.md)
> (закрыт досрочно 2026-08-28, audit в `docs/system/audit/`).

### M1 — «Пилот работает» *(SYM-001..004, ADO-010 этап 1, 001, 002, 015, 016, 017; ~2–3 недели)*

Cod-doc заведён на двух реальных проектах и отдаёт контекст, а экспорт не
портит документы.

**Готово, когда:**
- [x] **ADO-010 закрыт целиком** (2026-08-25, а не в два захода): guard (`--dry-run`, `--force-write`, отказ писать поверх правки руками и в чужой checkout) **и** byte-identical round-trip — 71/71 дока `docs/` (миграция `0025_projection_fidelity`).
- [x] **SYM-001 закрыт:** `project add/init` создаёт БД — онбординг работает по документации.
- [x] `cod-doc project list` не содержит `integration-test`; конфиг указывает на рабочую модель *(ADO-001, 2026-08-25)*.
- [x] В корне есть `README.md`, объясняющий проект без чтения `docs/` (2026-08-25).
- [x] Два проекта проходят все 5 критериев «проект заведён» из skill `project-onboarding` — ZAIrgRush (ADO-016, 2026-08-28) и Orakul (ADO-017, 2026-08-28).
- [x] `cod-doc search` на каждом пилоте находит документы по доменному термину («swarm» в ZAIrgRush, «pulse» → 18 хитов в Orakul; оба — после `--reindex`, friction #5).

**Риск:** импорт затащит архивный/вендорный markdown → шум в FTS.
**Митигация:** `--dry-run` обязателен; решение по `Архив/` принимается до импорта (зафиксировано в скилле и playbook'е).

**Почему ADO-010 первым:** пилоты — это чужие рабочие репозитории. Ставить
туда инструмент, который может испортить markdown, нельзя.

### M2 — «Обратная связь встроена» *(ADO-005..007, 011, 012; ~3 недели)*

Пилоты прожиты, найденное — починено, дрейф не копится.

**Готово, когда:**
- [x] Есть friction-лог ≥ 10 наблюдений из реальной работы, не из чтения кода. *(ADO-005, 2026-08-28: 14 записей)*
- [x] Top-3 находки закрыты задачами в БД, а не заметками. *(ADO-006, 2026-08-28: top-1 ADO-023 + ADO-030/031/032/033)*
- [x] `capabilities/web-frontend.md §3` совпадает с живыми роутами; `audit --web-routes` в CI. *(ADO-011 `635b004`, ADO-012 `cf328e7`, advisory-job)*
- [x] Routine `doc_drift` отрабатывает на пилоте по расписанию. *(ADO-007/ADO-024: OS-cron `*/15` tick, реальный cron-fire подтверждён)*
- [x] Написан audit-отчёт по итогам пилота (skill `audit-cadence`). *([2026-09-11-sprint-m2-feedback-loop.md](../audit/2026-09-11-sprint-m2-feedback-loop.md), 2026-08-29)*

**Риск:** пилоты «заведены и заброшены» — трекинг переедет обратно в голову.
**Митигация:** M2 не закрывается без friction-лога из живой работы.

### M3 — «Первая фича по спросу» *(остатки friction-лога M2; ~2–3 недели)*

Одна RFC из hackathon-трека реализована — **выбранная по friction-логу M2**,
а не по порядку из README. *(2026-08-29: RFC не выбрана — см. резолюцию;
M3 перенацелён решением владельца.)*

> **Резолюция кикоффа 2026-08-29 (ADO-056): «отбракованы все».** Анализ
> RFC 16–21 против friction-лога M2 (ADO-005 #8/#10/#11/#14) и findings
> контракт-аудита (2026-08-29-contract-audit.md) не нашёл ни одной RFC,
> закрывающей зафиксированный спрос; секции «Текущее состояние» всех шести
> перепроверены по коду 2026-08-29 (подробности — task-doc 'acceptance'
> в ADO-056). Пометки об отбраковке — в `proposals/README.md` (ADO-013
> закрыт). `plan_create` для Трека B не выполняется.
>
> **Решение владельца 2026-08-29: M3 перенацелён на остатки friction-лога
> M2** — #8 dry-run лимит 50 строк, #10 битый path у `*.txt`, #11
> недокументированный скип скрытых каталогов, #14 маппинг `diataxis`/`quadrant`
> в DocumentType. Это подтверждённый спрос вместо hackathon-track.

**Готово, когда:**
- [x] Выбор RFC обоснован ссылками на конкретные наблюдения M2. *(исход: «отбракованы все», обоснование через ADO-005 #8/#10/#11/#14 + contract-audit)*
- [x] Секция «Текущее состояние» выбранной RFC перепроверена по коду. *(выбранной нет; сверены все шесть, 2026-08-29)*
- [x] Остатки friction-лога M2 (#8/#10/#11/#14) заведены задачами и закрыты. *(ADO-058…061, 2026-08-30; friction-лог обнулён)*
- [x] Каждый фикс проверен на пилотном корпусе Orakul (405 доков), не только в тестах. *(ADO-062, 2026-08-30: orakul перерегистрирован; dry-run `--limit 0` — 53 кандидата полным списком, счётчик hidden-dirs «(4): .claude, .cursor, .github, .graphify», чужие `type:` дают warning. Побочная находка: 405 stale_export — проекции Orakul не переэкспортировались после миграций, отдельное решение владельца.)*
- [x] Остальные RFC 16–20 пересмотрены: устаревшие помечены в `proposals/README.md`. *(16–21, 2026-08-29)*

**Риск:** соблазн начать с RFC 18 просто потому, что она первая в списке.
**Митигация:** первый чек-пункт — обоснование выбора данными M2.

### M4 — «Доказательство ценности + разбор долга» *(очередь без дат)*

Инфраструктура готова — спрос надо подтвердить артефактом, а не тестами.
*(2026-08-30: решение владельца — код пишет AI-агент, поэтому окна/сроки
не планируются; спринт = упорядоченная очередь с критерием выхода.)*

**Очередь (порядок = приоритет):**
1. Перерегистрация Orakul + верификация фиксов M3 на корпусе 405 доков
   (ADO-062, high) — закрывает открытый чек M3.
2. E5-C в бою: `doc_context=executor` на реальной задаче ZAIrgRush +
   маппинг .py→doc-пути + замер по RFC 22 §3.4 + решение
   «масштабируем/выключаем» артефактом (ADO-063, critical).
3. ADO-040 — единый write-path wrapper + emit во всех write-сервисах
   (high, единственный high секции D).
4. SYM-009 — ingest ai_review pull-моделью + upstream-PR slimFinding
   (medium; внешний риск — PR в ai-reviewer).

**Готово, когда:**
- [x] Orakul зарегистрирован; чек M3 «проверено на корпусе Orakul» закрыт. *(ADO-062, 405/405 in_sync)*
- [x] Решение по E5-C зафиксировано артефактом (ADR/findings + метрики). *(ADO-063: вердикт «масштабируем», $0.98, s5dc done с 1 итерации)*
- [x] ADO-040 done: write-path wrapper + 9 сервисов эмитят; ошибка emit видна. *(`3b2662b`)*
- [x] Audit-отчёт M4 (active, в БД), ROADMAP обновлён. *([2026-09-02-sprint-m4-proof-of-value.md](../audit/2026-09-02-sprint-m4-proof-of-value.md))*

**Риск:** E5-C покажет пустые блоки без маппинга путей; upstream-PR
может зависнуть (SYM-009 переносится, спринт не блокируется). *(Не реализовался:
маппинг путей включён в ADO-063, PR ai-reviewer#5 открыт.)*

### M5 — «Гейт, которому можно верить + симбиоз в бою» *(очередь без дат)*

Спринт задан не остатком бэклога, а шестью находками сверки 2026-09-02 (F1–F6
audit-отчёта M4). Общий сюжет: **тест-окружение и боевое разошлись в обе
стороны** — тесты не видят боевых дефектов и при этом пишут в боевое состояние,
а гейт, который должен был это ловить, не работает и не проверяется.

**Спринт закрыт 2026-09-06** — [audit-отчёт](../audit/2026-09-06-sprint-m5-trustworthy-gate.md).
Очередь пройдена целиком; вне очереди въехали RFC 24 (`0044324`) и ADO-077
(`a815866`). Заведено семь задач с замерами: ADO-071..075, ADO-077, STR-000.

**Очередь (порядок = приоритет).** Пункты 1–4 закрыты 2026-09-03
(`3de0fd5`, `087f00a`, `bcb32f2`), 5–8 — 2026-09-05/06.
1. ✅ ADO-070 (critical) — CI на main не был зелёным ни разу с 2026-05-06
   (`alembic` не на PATH); пункт «гейты зелёные» в DoD M1…M4 проверялся
   только локальным прогоном.
2. ✅ ADO-069 (critical) — единственный красный тест локально: v2-кейс отстал
   от адаптера, приехавшего тем же коммитом (SYM-009). Вместе с п.1 даёт
   первый зелёный прогон.
3. ✅ ADO-068 (critical) — тесты пишут в реальный `~/.cod-doc/config.yaml`;
   `CONFIG_DIR` заморожен на импорте; регресс F5 (ADO-001 прожил 5 дней).
4. ✅ ADO-066 (critical) — `capabilities`/`tool_search`/`tools_diff` падают под
   живым MCP-сервером; тесты зовут их синхронно и потому не видят.
5. ✅ ADO-067 (high) — `task_update` в MCP и CLI (`1dc97d4`); анти-drift на
   паритет поверхностей построен на AST-обнаружении, а не на ручном списке.
6. ✅ ADO-065 (high) — разбор E5-C (`8b71ee5`): тестировщик занял 67.8%
   wall-time, а не заявленные ~60%; F1–F5 разведены.
7. ✅ SYM-010 (medium) — drift-гейт в PR Orakul (`a815866`); закрыт с оговоркой
   по acceptance №4, живой прогон вскрыл ADO-077.
8. ✅ ADO-044 (medium) — провенанс мутаций, ADR-012: `audit_log` и `run_id`
   сняты, `actor_kind` сведён к одной точке вывода.

**Готово, когда:**
- [x] Зелёный прогон CI на main — со ссылкой на run id (главный критерий). *(ADO-070, `bcb32f2`: [run 33765619088](https://github.com/Orange-hanter/cod-doc/actions/runs/33765619088) — success, все 7 джоб, включая месяцами `skipped` Docker build)*
- [x] `capabilities` отвечает через живой MCP-сервер. *(ADO-066, `3de0fd5`: тулы переведены в async; AST-гейт на `asyncio.run` под `cod_doc/mcp/`)*
- [x] Прогон тестов не меняет реальный `~/.cod-doc/config.yaml`; `cod-doc` зарегистрирован. *(ADO-068, `3de0fd5`: `config_dir()`/`config_file()` вместо import-time констант; mtime после полного прогона не изменился)*
- [x] Грумминг бэклога выполним через MCP и CLI без скриптов в service-слой. *(ADO-067, `1dc97d4`; применено в бою к ADO-075 и ADO-077)*
- [x] Разбор E5-C — таблица по ролям, findings F1–F5 разведены. *(ADO-065, `8b71ee5`: [отчёт](../audit/2026-09-05-e5c-run-analysis.md))*
- [x] Audit-отчёт M5 (active, в БД), ROADMAP обновлён. *([отчёт](../audit/2026-09-06-sprint-m5-trustworthy-gate.md))*

**Риск:** зелёный CI вскроет слой дефектов, невидимых локально (CI ставит
ruff без пина). Это не повод откладывать — именно это гейт и обязан ловить.

## Порядок исполнения

1. **Фаза 0** (SYM-001..004 + ADO-001/010-этап-1/015) → cod-doc безопасен для чужого репозитория.
2. **M1** → ZAIrgRush и Orakul заведены (ADO-016/017), в их деревья не записано ничего лишнего.
3. **Фазы 1–4** (SYM-005..010) → hub, findings, петля E5-C, drift-гейт; параллельно M2 (friction-лог).
4. **M3 / Фаза 5** → кросс-проектность и фича, выбранная спросом.

Трек D идёт фоном; ADO-011/012 привязаны к M2, ADO-013 — к M3, ADO-014/015
опортунистично (ADO-015 удобно закрыть вместе с ADO-010 — общая корневая
причина).

## История сверки

- **2026-06-04** — [self-improvement audit](../audit/2026-06-04-self-improvement-compared.md): двойное LLM-ревью, P0/P1/P2 backlog, RFC #21.
- **2026-06-05** — [трёхсторонняя сверка](../audit/2026-06-05-doc-drift-source-of-truth.md) БД↔markdown↔код; Трек A заведён в БД (`stabilization-2026-06`).
- **2026-07-29** — [state-of-the-project audit](../audit/2026-07-29-state-of-the-project.md): Трек A закрыт 12/13; извлечены 3 скилла (9 → 12); найден F7 (`doc export` повреждает документ); приоритет смещён на adoption; заведён план `adoption-2026-08` (13 задач); этот роадмап пересобран.
- **2026-08-25** — программа Symbiosis ([RFC 22](../../../proposals/22-symbiosis-zairgrush-orakul.md)): пилоты переназначены на ZAIrgRush/Orakul (ADO-003/004 → cancelled, ADO-016/017); секция E (SYM-001…011); STB-012 → cancelled (re-scoped в ADO-013); ADO-010 разбит на 2 этапа; ADO-015 расширен под типы пилотов.
- **2026-08-27** — заведён спринт [sprint-2026-08-27-m1-phase1.md](sprint-2026-08-27-m1-phase1.md) (M1 + Фаза 1): SYM-005/006 декомпозированы в SYM-005A–D / SYM-006A–D (секция E, контракты в БД); найдены расхождения ground truth — миграция 0026 на невлитой ветке `worktree-swarm-ado022-ado015-sym004` (номера Фазы 1 сдвинуты на 0027/0028), ai-reviewer живёт в `/Users/dakh/Git/_my/ai-reviewer`, а не под Mozarella.
- **2026-08-28** — **M1 «Пилот работает» закрыт.** ADO-016 (ZAIrgRush, 31 док) и ADO-017 (Orakul, 405 доков) → done; SYM-003 (bind-hygiene + гейт loopback) → done (ae5911e); ветка `worktree-swarm-ado022-ado015-sym004` влита (1a66aaa — ADO-015 типы, SYM-004 `--exclude`, ADO-022 fidelity, миграция 0026). Friction-лог ADO-005: 14 записей (≥10 для M2). Оговорки: ADR ZAIrgRush без типов → SYM-007; stale_export после импорта (friction #7/#12) — кандидат в M2.
- **2026-08-28 (2)** — заведён спринт [sprint-2026-08-28-m2-feedback-loop.md](sprint-2026-08-28-m2-feedback-loop.md) (M2): friction-слоты ADO-030…033 (записи #5/#6/#9/#13 лога, решение владельца — все четыре), хвосты аудита F1/F2/F4 (ADO-027/028/029), route drift ADO-011/012, стретч SYM-007.
- **2026-08-29** — **M2 «Обратная связь встроена» закрыт досрочно** ([audit](../audit/2026-09-11-sprint-m2-feedback-loop.md)): все гола + стретч SYM-007 (13/13 ADR ZAIrgRush, 2 supersede). Коммиты `17b7137`…`cf328e7`. Suite 1562 passed, drift 123/123. Остаток friction-лога (#8/#10/#11/#14) → backlog, приоритизация на планировании M3.
- **2026-08-29 (2)** — **M3-кикофф (ADO-056): Трек B отбракован целиком.** Сверка RFC 16–21 по коду + friction-лог M2 (#8/#10/#11/#14) + contract-audit: спрос не закрывается ни одной RFC → решение «отбракованы все», пометки в `proposals/README.md` (ADO-013 закрыт). Решение владельца: M3 перенацелен на остатки friction-лога M2 (#8/#10/#11/#14). Параллельно спринт H1: hardening по contract-аудиту (ADO-035/036/037/038/052/053/055 done).
- **2026-08-30** — **M3 «friction-log leftovers» закрыт досрочно** (день в день со стартом; [audit](../audit/2026-09-06-sprint-m3-friction.md)): #8/#10/#11/#14 → ADO-058…061, friction-лог ADO-005 обнулён (0 открытых из 14); стретчи ADO-039 (enforce atomic checkout, `a2f3cfb`) и SYM-008 + ADO-057 (`cod-doc ctx docs|drift|search --json`, `0282835`; петля E5-C в ZAIrgRush, `4110cc6`) выполнены. Drift 130/130 (заодно зарегистрирован ранее не трекаемый `sprint-2026-08-27-m1-phase1.md`), ratchet 6 записей без роста. Незакрытый чек M3: проверка фиксов на корпусе Orakul — проект не зарегистрирован в этом окружении; фиксы верифицированы на живом корпусе ZAIrgRush (dry-run показывает warning'и неизвестных `type:`).
- **2026-09-02** — **M4 «Доказательство ценности» закрыт** ([audit](../audit/2026-09-02-sprint-m4-proof-of-value.md)): все четыре пункта очереди (ADO-062/064 Orakul 405/405, ADO-063 E5-C `7bc156d` — вердикт «масштабируем» за $0.98, ADO-040 write-path `3b2662b`, SYM-009 ingest ai_review `2ac0631`). **Главная находка закрытия: CI на main не был зелёным ни разу с 2026-05-06** — 10 прогонов из 10 failure, причина `FileNotFoundError: 'alembic'` в фикстурах; значит пункт «гейты зелёные» в DoD M1…M4 проверялся только локальным прогоном. Ещё пять находок сверки: единственный красный тест локально (v2-кейс отстал от SYM-009), три MCP-тула падают под живым сервером (`asyncio.run` в running loop), тесты пишут в реальный `~/.cod-doc/config.yaml` (регресс F5), грумминг бэклога недоступен агенту (`task_update` только в web), три объявленных контракта без реализации (run_id 2004/2004 NULL, audit_log 0 строк / 0 писателей). Заведены ADO-066…070; ADO-043 и ADO-051 свёрнуты в ADO-044. Заведён спринт [M5 «Гейт, которому можно верить»](sprint-m5-trustworthy-gate.md) с контрактами задач в БД (новый ключ task_doc — `contract`).
- **2026-09-03** — **M5: пункты 1–4 очереди закрыты, у проекта впервые зелёный CI.** [Run 33765619088](https://github.com/Orange-hanter/cod-doc/actions/runs/33765619088) — `conclusion: success`, все 7 джоб, включая `Docker build`, месяцами `skipped` (история main до этого: 10 failure + 2 cancelled, зелёных ноль). ADO-070 (`bcb32f2`), ADO-069/ADO-066/ADO-068 (`3de0fd5`) → done; доказательства «красное до / зелёное после» — в task_doc `verification` каждой задачи. Гейт лечился тремя слоями, и каждый следующий был не виден, пока держался предыдущий: (1) `alembic` — 24 места звали его через `.venv/bin` с подменой env на `PATH=/usr/bin:/bin`, то есть бинарь не находился никогда → единый `tests/_alembic.py` на `sys.executable -m alembic`; (2) прогон не был герметичным (workflow сам выставляет `COD_DOC_API_KEY`, а `Config` читает env по префиксу `COD_DOC_`) и `timeout-minutes: 10` убивал джобу на 64% тестов до печати трейсбеков; (3) хардкод `.venv/bin/python` в трёх тестах + FastAPI 0.141 обернул роуты в `_IncludedRouter` без `.path`, из-за чего `_real_web_routes()` молча возвращал пустое множество — **advisory-джоба «Web routes drift» была зелёной впустую**, ложное зелёное поверх красного гейта. Заодно закрыто расхождение гейтов: `ruff` запинен `>=0.16.5,<0.17` (CI ставил свежайший и приносил 10×RUF036), `mypy python_version=3.12` (под 3.11 падал на стабах numpy 2.5 и обрывал проверку целиком). Прогон 1639 passed локально и в репро-окружении CI. Остаток очереди M5: ADO-067, ADO-065, SYM-010, ADO-044.
- **2026-10-03** — **`adoption-2026-08` закрыт и распилен** ([аудит](../audit/2026-10-03-adoption-2026-08-closure.md)). Инструмент — `task_move_to_plan` (ADO-243, #164): перенос между планами с сохранением `task_id`, ревизий и зависимостей, `plan.id_prefix`. 137 задач перенесены: I (70) → `web-ui`, G (28) + SYM-011 → `storage-parity`, 39 открытых из D → `tech-debt` по шести темам. Перед распилом разобраны зомби D: ADO-165/173/181/198 и ADO-080 закрыты с коммитами, ADO-169 отменена. Заведён трек S с критерием выхода (ADO-084).
