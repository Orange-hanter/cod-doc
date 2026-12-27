# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Что это

COD-DOC — MCP-сервер + автономный агент для управления проектной документацией.
Документы, задачи, планы, истории, ссылки и ревизии живут **в БД**
(`<project>/.cod-doc/state.db`), markdown — вторичная проекция.

Обязательное чтение перед первым коммитом: [`AGENTS.md`](AGENTS.md) — правила
контрибьюции (DB-workflow, Definition of Done, PR-требования, validation
pattern, audit cadence). Этот файл их не дублирует.
Навигация: [`MASTER.md`](MASTER.md) (L0) → [`docs/system/MASTER.md`](docs/system/MASTER.md)
(canonical) → [`docs/system/roadmap/ROADMAP.md`](docs/system/roadmap/ROADMAP.md) (приоритеты).

## Команды

Виртуальное окружение — `.venv/` в корне (тесты сами ищут `.venv/bin/alembic`).

```bash
uv sync --extra dev                      # ровно окружение CI из uv.lock (pip install -e '.[dev]' — без лока)
alembic upgrade head                     # схема локальной SQLite

.venv/bin/pytest tests/ -n auto --dist loadfile -q --tb=short   # весь прогон
.venv/bin/pytest tests/services/test_task_create.py -q      # один модуль
.venv/bin/pytest tests/services/test_task_create.py::test_create_auto_generates_task_id -v   # один тест
.venv/bin/pytest tests/ -k "checkout" -q                    # по подстроке
```

`-n auto --dist loadfile` — только для полного прогона, ровно как в CI.
Распараллеливание по файлам, а не дефолтное `load` по отдельным тестам: тесты
делят внутрипроцессные глобалы (каталог тулов `mcp._tool_manager._tools`,
process-wide состояние API в autouse-фикстуре), и файл целиком на одном
воркере сохраняет ту же последовательность, что и обычный прогон; разница по
времени с `load` — в пределах 8%.

Флаги нарочно **не** в `addopts`: под воркерами не работают `-s` и `--pdb`, а
на одном модуле накладные расходы на их старт больше выигрыша. Отлаживаешь
конкретный тест — зови pytest без `-n`.

Gate перед hand-off — ровно то, что гоняет CI (`.github/workflows/ci.yml`),
всё блокирующее:

```bash
scripts/gate.sh --affected               # перед push ветки: pytest только по затронутым тестам
scripts/gate.sh                          # все четыре шага целиком; зелёный — одна строка
```

**Полный набор тестов локально и на arch не гоняй**: в цикле — тесты своего
модуля, перед push — `scripts/gate.sh --affected` (его же зовёт `pre-push`),
полный прогон делает CI на каждом PR. Полный гейт руками — если CI недоступен
или правка из тех, где `--affected` и сам берёт всё (`infra/models`, миграции,
`tests/conftest.py`, `uv.lock`). Отбор — `scripts/affected_tests.py`: граф
импортов на два шага от изменённых модулей плюс сверки дрейфа. Он может
пропустить дальнюю связь, поэтому PR вливается только по зелёному CI.

Полный гейт раскрывается ровно в то, что гоняет CI:

```bash
.venv/bin/ruff check cod_doc/ tests/
.venv/bin/ruff format --check cod_doc/ tests/
.venv/bin/mypy cod_doc/ tests/           # cod_doc — strict, tests — без требования аннотаций
.venv/bin/pytest tests/ -n auto --dist loadfile --tb=short --timeout=120
```

Звать раннер, а не четыре команды руками: зелёный прогон иначе печатает ~2400
точек прогресса, сводку warnings и четыре «ок» — информация с нулевой
энтропией, которая занимает и терминал, и контекст агента. Раннер держит полный
вывод в лог-файле, на stdout отдаёт одну строку, а при падении — выжимку по
каждому упавшему шагу (полосу прогресса и warnings из неё вырезает) и путь к
логу. Гоняет все четыре шага даже после раннего падения: один прогон должен
давать полную картину. Код возврата — число упавших шагов.

Шаг pytest раннер отправляет на arch через `test-remote`, если тот есть в
PATH: `uv run --frozen --extra dev pytest …` на синкнутом дереве, окружение из
`uv.lock`. Локальный полный прогон на Mac (8 ГБ) шёл 28 минут и падал
таймаутами в несвязанных тестах. Локально pytest идёт на CI (`CI`), при
`GATE_LOCAL=1`/`TEST_LOCAL=1`, без `test-remote` и при недоступном arch
(код 255, в итоге — примечание). ruff/format/mypy всегда локальные; в linked
worktree без своего `.venv` раннер берёт `.venv` основного чекаута.

**Зелёный гейт не результат и в отчёт не идёт** — ни числа тестов, ни «гейт
зелёный». Сообщается только красное. Зелёные тесты говорят одно: старое
поведение не сломано; доказательством правильности нового они не являются.

**«Гейт зелёный» = зелёный CI, а не локальный прогон** (ADO-070). Гейты
расходятся в обе стороны: CI не был зелёным ни разу с 2026-05-06 по 2026-09-03,
пока в DoD спринтов M1…M4 стоял «гейты зелёные» по прогону с ноутбука.
Проверяй `gh run list --branch main`. Правки, зависящие от окружения
(subprocess, пути, версии библиотек), прогоняй на свежем venv **до** пуша:

```bash
UV_PROJECT_ENVIRONMENT=/tmp/ci-repro uv sync --frozen --extra dev --python 3.14
/tmp/ci-repro/bin/ruff check cod_doc/ tests/   # те же версии, что в CI: обе стороны из uv.lock
```

CI ставит окружение `uv sync --frozen` из закоммиченного `uv.lock`. Правишь
зависимости в `pyproject.toml` — `uv lock` и коммить лок вместе с ним:
`--frozen` в CI падает на рассинхроне, а не пересчитывает молча. Обновление
версий — еженедельный PR Dependabot (`.github/dependabot.yml`).

Запуск поверхностей:

```bash
cod-doc --help                           # CLI (click); группы: task/plan/story/doc/link/revision/adr/project/runtime
cod-doc serve                            # REST API + web UI на :8765
cod-doc-mcp                              # MCP stdio; профиль по умолчанию agent (--profile / COD_DOC_PROFILE)
docker compose up -d                     # контейнер cod-doc, healthcheck /api/health
cod-doc update [--dry-run] [--ref <sha>] # ADO-192: рантайм → миграции → рестарт демонов → починка (алиас upgrade)
cod-doc runtime status|version|rollback  # пиннованная сборка ~/.cod-doc/runtime и три сервиса launchd
cod-doc doc drift --project cod-doc --all # дрейф БД ↔ markdown без перезаписи (+ осиротевшие секции)
cod-doc doc import <file> -p cod-doc --replace --dry-run  # что бы сделал --replace, без записи
cod-doc doc import <file> -p cod-doc --replace   # файл = всё тело: сироты удаляются, порядок = файлу
                                                 # спрашивает по числу удаляемых (--yes снимает);
                                                 # файл без секций отвергается (--force продавливает)
cod-doc doc delete-section <doc_key> <anchor> -p cod-doc  # точечно; --dry-run печатает удаляемое тело
cod-doc doc tree show -p cod-doc          # разделы дерева документации + Инбокс
cod-doc doc tree classify -p cod-doc      # сухая раскладка по правилам; --apply записывает
cod-doc doc tree health -p cod-doc        # пробелы в наполненности разделов; --sync пишет findings
cod-doc ctx docs|drift|search --json     # контекст для промпта в JSON (ctx docs --include-body — с телом)
cod-doc ctx get story US-001 -p cod-doc --depth L2 --json  # пакет контекста цели (зеркало MCP context_get)
cod-doc ctx next -p cod-doc --json       # doc card куратора: очередь «что чинить» (зеркало MCP curator_next)
cod-doc approval list|show|approve|deny -p cod-doc  # предложения куратора (doc_patch): approve исполняет правку
cod-doc ingest ai_review -p cod-doc --from-pr 123   # findings из артефакта PR через gh; далее finding_promote
cod-doc ctx drift -p orakul --pr 562 --comment      # drift-гейт PR: находки → идемпотентный комментарий (--dry-run для проверки)
cod-doc models refresh [--provider ollama-cloud]   # список LLM-моделей провайдера для /settings → $COD_DOC_HOME/model_catalog.json
cod-doc completion zsh                   # печатает готовый _cod-doc; установка — scripts/install-zsh-completion.sh
```

Zsh-дополнение (`docs/zsh-completion.md`): артефакт
`cod_doc/cli/completion/_cod-doc` **генерируется** из click-дерева
(`python -m cod_doc.cli.completion --write`) и коммитится. Руками его не
пересчитывают: `pre-commit` зовёт `scripts/regen.sh`, когда в коммите есть
`cod_doc/cli/` или `cod_doc/mcp/`; без хука падает
`tests/cli/test_zsh_completion_drift.py`.
Значения (слаги проектов, task_id, doc_key, plan.scope…) берутся напрямую из
`~/.cod-doc/config.yaml` и read-only SQLite: звать из дополнения сам `cod-doc`
нельзя: даже после ADO-179 `--help` стоит ~180 мс против ~20 мс у прямого
чтения SQLite, а на нажатие TAB это разница между «мгновенно» и «заметно».

Миграции: `alembic revision -m "<name>"` → заполнить симметричные
`upgrade()`/`downgrade()` → `alembic upgrade head` + `alembic downgrade -1`
как smoke-тест.

Производные значения — счётчики профилей MCP в прозе и `_cod-doc` — не
правятся руками (DEBT-001). `scripts/regen.sh` пересчитывает всё разом и
печатает изменённые файлы; `python -m cod_doc.mcp.profile_counts` печатает
живые счётчики, `--check`/`--write` сверяют и чинят прозу.

Git-хуки — `bash hooks/install.sh`: `pre-commit` зовёт `scripts/regen.sh` и
добавляет пересчитанное в коммит, затем проверяет формат гибридных ссылок
(`📁 … | 🗃️ …`, хвост `| 🔑 sha:…` необязателен);
`pre-push` гоняет `scripts/gate.sh --affected` (в main и develop — полный
гейт) и не выпускает красную ветку наружу; полный для ветки — `GATE_FULL=1 git
push`. Пуш выбран точкой перехода потому, что гейт идёт минуты (почти всё —
pytest), а коммитов в ветке десяток; обойти — `SKIP_GATE=1 git push` или
`--no-verify`. Скриптам/агентам: пушить в фоне или с таймаутом от 10 минут —
в пайпе вывод гейта появляется только по завершении.

## Архитектура

Слои строго однонаправленные, ни один не ссылается на слой выше:

```
cli/ tui/ api/ mcp/   → services/   → domain/   ← infra/
(presentation)          (бизнес-логика)  (dataclass+StrEnum)  (SQLAlchemy, миграции, репозитории)
```

Вещи, которые не видно из одного файла:

- **Четыре равные поверхности.** Новая функциональность в `services/` обязана
  появиться и в CLI, и в MCP — агент и человек должны иметь тождественный
  интерфейс. Прямых SQL-запросов из presentation нет. Для мутаций задач,
  историй, документов и планов это правило машинно проверяется (ADO-067, ADO-159,
  STO-017): сканер `tests/services/_surface_parity.py` находит write-функции
  по AST и требует вызова из `cod_doc/mcp/` и `cod_doc/cli/`; его зовут
  `test_task_mutation_surface_parity.py` (`task_service`, `story_service/`) и
  `test_doc_mutation_surface_parity.py` (`doc_service`),
  `test_plan_mutation_surface_parity.py` (`plan_service`, ADO-209). Ловится отсутствие
  функции на поверхности, но **не** расхождение сигнатур: одноимённый тул с
  другим набором параметров тест пройдёт.
- **Исключение из «четырёх поверхностей» — `cod-doc update` (ADO-192).** На MCP
  выставлена только фаза D (`project_repair`); фаз A–C там нет и не будет, по
  убыванию силы аргумента: (1) свап рантайма плюс `launchctl kickstart -k
  com.cod-doc.mcp` завершает ровно тот процесс, который исполняет тул —
  клиент получит обрыв транспорта, а не результат; (2) проверить исход нечем:
  поверхность, через которую проверяют, и есть подменяемая; (3) у фазы A нет
  проектного скоупа, которого требует контракт `mcp/tools/_db.py` («`project`
  обязателен в каждом DB-туле»); (4) фаза B из тула накатила бы старую голову
  миграций — тул по построению исполняется старым кодом, ради чего и построен
  subprocess-relay.
- **Доступ удалённых пользователей — хранилище, а не флаг** (RFC 29 §3.8,
  CLO-034/036). `actor`/`api_token`/`project_member` живут в отдельной БД
  сервера (`$COD_DOC_HOME/access.db`, `services/access_service`). Нет файла —
  Bearer-гейт (`api/auth.py`, на `/api/v1` и streamable-http MCP) пропускает
  всё, поэтому локальные демоны работают как раньше; `cod-doc access init`
  включает его. Под токеном владелец привязан к контексту запроса
  (`services/request_identity`): `mcp/tools/_db.session_factory` пускает
  только в проект, где он участник (reader — лишь в тулы из
  `mcp/access_policy.READER_TOOLS`), а `activity_service.emit` — каждую запись
  — требует роль writer+ и свой `author`. Новый write-путь мимо `emit` эту
  проверку обходит — ещё одна причина ADO-040; новый тул чтения reader'у не
  виден, пока его не внесли в список. Умный remote `/api/sync/v1` (CLO-035) —
  тот же гейт, объекты в `FileRemote` сервера (`services/sync_service/server`),
  push проверяет `actor`/`author` changeset'а против владельца токена (CLO-037).
- **Резолв БД** (`infra/db.py::resolve_db_url`): explicit override → env
  `COD_DOC_DB_URL` → embedded `<project_root>/.cod-doc/state.db`. Реестр
  проектов — `~/.cod-doc/config.yaml` (переопределяется `COD_DOC_HOME`),
  парсинг закэширован по (mtime, size).
- **MCP: один файл = одна семья тулов.** `mcp/tools/*_tools.py` экспортируют
  `register(mcp)`; `mcp/server.py` вызывает их в цикле, затем `apply_profile()`
  **фильтрует уже зарегистрированный** каталог (`mcp/profiles.py`). Профиль
  `agent` — **дефолтный**, curator-тулы (RFC 25 §3.2/§3.5,
  CUR-007/008/016): `agent_capabilities`, `curator_next`, `ctx_search`,
  `ctx_drift`, `context_get`, `agent_report`. Роль оркестратора — куратор
  документации и поиска, не исполнитель задач; вход в работу —
  `curator_next(project=...)`: дрейф, битые ссылки, протухшие хэши MASTER.md
  и открытые findings одной очередью с готовой командой на каждый пункт
  (`services/curator_service.py`, зеркало CLI — `cod-doc ctx next`).
  `agent_capabilities()` на профиле `agent` отдаёт `role: "doc-curator"` и
  `forbidden: [agent_pick, task_checkout, task_complete]`, на
  `minimal`/`standard`/`full` — `role: "coder"` без запретов (RFC 27,
  AFT-004): там работает coding-агент по протоколу checkout → complete. Старые
  task-centric тулы (`agent_pick`, `agent_get`, `agent_complete`,
  `agent_release`) остались зарегистрированы, но видны только на
  `standard`/`full` — для coding-агента.
  Числа тулов профилей — `python -m cod_doc.mcp.profile_counts`; в прозу их не пишут
  (DEBT-001: 53 ручных вхождения в 8 файлах). Остались два места — докстринг
  `profiles.py` и `docs/mcp-integration.md` (вместе с таблицей семейств); их
  перечисляет `PROSE_COUNTERS` в `cod_doc/mcp/profile_counts.py`, а
  `scripts/regen.sh` из pre-commit переписывает. Добавил тул — впиши его имя в
  строку семейства в `docs/mcp-integration.md`, число посчитается само. Новые agent-фичи идут в `agent_*`, а не
  в расширение internal CRUD.
- **`mcp/tools/_db.py`** — общий вход в БД для тулов: `session_factory(project)`
  резолвит слаг (или workspace-default) → Config → engine. `project=None`
  падает с подсказкой, а не с None-ключом.
- **Слой services не смотрит вверх.** Ни одного импорта `cod_doc.mcp/api/cli/tui`
  из `services/` — общий код едет вниз (сериализаторы задач живут в
  `services/serializers.py`, `mcp/tools/_db.py` их только ре-экспортирует).
  Стережёт AST-гейт `tests/services/test_services_layering.py` (аналог
  `tests/api/test_web_layer_imports.py`).
- **Импорт в теле функции цикл не разрывает** (SVC-006). Он снимает ошибку
  загрузки, но не зависимость: так ядро services срослось в кольцо из 16
  модулей. `tests/services/test_services_import_cycles.py` считает и такие
  импорты (кроме `TYPE_CHECKING`) и держит потолок самой большой компоненты
  (`MAX_SCC_SIZE`, только вниз). Нужен общий код двум сторонам — вынеси его в
  лист: исключения — `doc_errors`/`task_errors`, разбор markdown —
  `markdown_parse`, `run_id` — свой модуль, откат ревизий — `revert_service`
  над сервисами-владельцами. Остаток потолка — кольцо `sync_service`
  (`apply ↔ journal`, `apply ↔ tombstone`).
- **Каскад ссылок — подписчик события, а не вызов** (SVC-007, ADR-018).
  `doc_service` не знает про `link_service`: он публикует
  `doc_events.SectionWritten` / `SectionAnchorChanged` / `DocumentRenamed`, а
  `link_service.doc_event_handlers` их обрабатывает — синхронно, в той же
  транзакции. Связывает их `services/event_wiring.install()`; её зовут корень
  CLI (кроме `runtime`/`completion`), `mcp/server.py`, `api/server.py` и
  session-фикстура `tests/conftest.py`. Новая точка входа, которая пишет
  документы, обязана её звать: публикация без подписчика падает
  `MissingSubscriberError`, а не теряет каскад молча (гейт
  `tests/services/test_doc_events.py`).
- **Атомарный checkout — протокольное правило (ADO-039).** Переход
  `todo→in_progress` разрешён только через `task_checkout`: прямой
  `update_status` падает, если не передан `via_checkout=True`. `complete()`
  сам делает checkout-ногу (ADO-038), так что закрывать задачу из `todo`
  по-прежнему можно.
- **Типы вместо `Any`** (DEBT-079…083). Ответ, который собираем мы, —
  `TypedDict` с именем `<Понятие>Payload` рядом с сервисом-владельцем; чужой ввод —
  pydantic; произвольный JSON — `domain/json_types.py`; идентификаторы —
  `NewType` из `domain/ids.py` (`ProjectId` не перепутать с `row_id` задачи).
  Колонка с закрытым словарём — `StrEnumType` (`infra/models/types.py`):
  неизвестное значение читается строкой с предупреждением в лог, поэтому
  сравнивай `==`, а не `is`, и в JSON отдавай `str(x)`, а не `.value`.
  Параметр тула со своей подсказкой или алиасом — `Annotated[str, one_of(Enum)]`
  (`mcp/tools/_params.py`).
- **Тесты тоже под mypy** (DEBT-084): аннотации в них не обязательны, но тела
  функций проверяются. Номер строки сохранённой сущности — `saved_row_id(entity)`
  (`domain/entities.py`), а не `assert x.row_id is not None` и не `cast`; id проекта
  в хелпере — `ProjectId`, а не `int`; JSON-ответ с известной тесту формой читается
  через `tests/_json.py::as_json`.
- **Write-path обязан оставлять след (ADO-040).** Мутирующие сервисы пишут
  revision и activity event одним атомарным вызовом
  `activity_service.write_revision_and_emit_event` (или `emit_for_write` там,
  где ревизии нет) внутри транзакции мутации; ошибки не глотаются, `actor_kind`
  выводится из `author`. Новый write-сервис без события — регресс, ловится
  `tests/services/test_activity_write_path.py`.
- **run_id — телеметрия, не контракт** (ADR-012). `run_scope`
  (`services/run_context.py`) открывает только встроенный оркестратор,
  которым не пользуются: на живой БД `revision` 2166/2166 и
  `activity_event` 1114/1114 с `run_id IS NULL`. Колонка оставлена
  nullable; не пиши код, рассчитывающий на её непустоту. Провенанс несёт
  `author` / `actor_id`, а роль выводится **только** через
  `domain.entities.actor_kind_for_author` — единственную точку вывода.
  Таблица `audit_log` удалена (миграция 0029), журнал write-операций —
  `activity_event`.
- **Статусы задач** — 7 канонических bucket'ов плюс legacy-алиасы
  (`pending`≡`todo`, `in-progress`≡`in_progress`), нормализация и
  `ALLOWED_TRANSITIONS` в `services/task_status_machine.py`. Единственный
  источник истины; docstring'и и скиллы проверяются тестом на соответствие.
- **Снежный ком контекста** (`services/context_service.py`): L0 = только
  MASTER, L1 = + прямые связи, L2 = + цепочки зависимостей. Возвращает JSON +
  markdown-выдержки под token budget.
- **Скиллы** — `cod_doc/skills/<name>/SKILL.md` (YAML-frontmatter + Markdown),
  подбираются `agent/skill_matcher.py`. Новое поведение агента → новый/правленый
  скилл, **не** правка системного промпта.
- **Куратор видит неразобранный Инбокс.** `curator_service.next` отдаёт один
  пункт очереди на весь Инбокс (`doc_tree_classify`), а не по документу на
  строку, и ранжирует его ниже любой проблемы целостности: неразложенный
  документ находим поиском, сломанная ссылка — нет. Рутина `doc_unplaced` в
  `CHECK_CATALOG` делает то же самое находкой; на проекте без дерева она
  молчит. Роли разделов и grooming после хаотичного импорта — скилл
  `doc-structure`.
- **Дерево отвечает «где лежит», здоровье — «чего не написано».**
  `doc_node_health` считает пробелы детерминированно по «Критериям живого
  дерева» из скилла `doc-structure`: раздел пуст при `min_docs > 0`, ниже
  порога, без `intent`; доля самого частого типа выше 60%; от трёх одноимённых
  индексов в разделе. Пороги откалиброваны замером на живом корпусе — на нём
  правила молчат, срабатывают на вырожденном. Одна находка на раздел, а не на
  условие. `sync` пишет их в общую таблицу `finding` как `source="routine"` с
  `source_ref="doc_node_health"`; этот же `source_ref` — партиция
  автозакрытия, потому что упавшая проверка не вправе закрывать чужие находки.
  Дерева нет — не только не пишем, но и **не сверяем**: пустой набор
  отпечатков закрыл бы всё как «вылеченное».
- **Находки умеют закрываться и возвращаться.**
  `finding_service.reconcile_partition` закрывает открытые находки партиции,
  которых производитель больше не видит, и переоткрывает вернувшиеся. Без
  второго рецидив пропадал бы навсегда: `ingest_findings` на конфликте
  поднимает только `times_seen`, а `curator_next` фильтрует по `open`.
  `dismissed` и `promoted` терминальны — решения человека автоматика не
  отменяет. `resolved` не индексируется в FTS: закрытая находка не работа.
  **Закрытие с гистерезисом**: `close_after_misses` задаёт, сколько прогонов
  подряд находку должны не увидеть. Детерминированная партиция идёт с
  дефолтной единицей (правила не промахиваются), LLM-партиция просит два —
  вердикт субъективен и мигает, а без отсрочки каждый хвостовой вердикт давал
  бы пару событий `resolved`/`reopened` на прогон. Серия живёт в
  `finding.miss_streak`, пишет её только `reconcile_partition`, обнуляет
  `_set_status`; возврат отпечатка обнуляет серию целиком, а не уменьшает её.
  **Молчание производителя — не «вылечено».** Промпт требует вердикт на каждый
  раздел, но ответ приходит валидным и неполным, а раздел без вердикта
  выглядит в точности как вылеченный: отпечатка нет ни там, ни там.
  `unjudged_fingerprints` выводит из сверки то, о чём прогон судить не смог;
  остальное не трогается — ни закрытия, ни счётчика. Частично полезный прогон
  при этом не пропадает: разделы с вердиктом сверяются как обычно. Список
  именно **запретный**: производитель знает, о чём промолчал, но не знает,
  какие ещё находки лежат в партиции, а находку о выпавшем из промпта разделе
  закрывать как раз законно — её предмет исчез. Мягче, чем `can_close` из
  `structure_drift`, и точнее: там сигнал про весь прогон, здесь про каждую
  находку.
- **Дерево документации — данные, не вёрстка** (ADO-116). Разделы живут в
  `doc_node` (паттерн `plan_section`/`story_section` плюс `parent_id` и
  `intent`), документ ссылается на раздел через `document.node_id`. Правила
  раскладки — `services/doc_taxonomy.py`: конъюнкция условий внутри правила,
  побеждает первое совпадение. Это граница с `nav_service._JOURNEY`, где
  `type_ok or pat_ok` загоняет все `module-spec` в шаг «Data Model». Что
  правилам не подошло, лежит в Инбоксе — `node_id IS NULL`, единственное
  представление состояния «не разложен»; привязка к разделу-инбоксу
  нормализуется в NULL. Раскладка не двигает `document.last_updated`: это
  отметка о свежести содержимого, и `classify --apply` обнулил бы её всему
  корпусу разом.
- **Порядок — ранг, не `position`** (RFC 29 §3.2, CLO-003/004). Одиннадцать
  мест порядка несут дробный `rank` (у `document` — `node_rank`,
  `infra/rank.py`); читать — `ordering.order_by(Model)` (`rank, uid, row_id`),
  вставлять и двигать — `ordering.insert_rank`/`place`: новый ранг получает
  одна строка, соседи не трогаются. `position` — local: там, где он индекс,
  пересчитывается `ordering.renumber`; там, где адрес (критерий истории,
  опция вопроса, диаграмма ADR), остаётся append-счётчиком. Строка без ранга
  получает его в `before_flush` по своему `position`. UNIQUE на позиции нет и
  не будет — гейт `test_order_places_have_no_position_unique`.
- **Миграции, трогающие таблицу с CASCADE-детьми (`document`, `user_story`,
  `task`…), — без `batch_alter_table`.** На SQLite batch пересоздаёт таблицу, а
  DROP старой уносит по CASCADE дочерние строки. Потеряно так: 1379 секций и
  841 ссылка (первая 0035, до мержа), критерии и связи историй пяти живых баз
  (0034, DEBT-012). На пустой тестовой БД такая миграция зеленеет.
- **Проекция markdown** — артефакт, не исходник: `Document.projection_hash`
  ловит edit-in-place (`cod-doc doc drift`). Реестр ссылок в `MASTER.md`
  хэшей не хранит (DEBT-001): хранимый `🔑 sha:` дублировал этот дрейф и
  переписывался при каждой правке документа — 40 из 78 коммитов в
  `MASTER.md` с июня. Формат с хэшем поддерживается для чужих проектов
  (`cod-doc hash update`, `core/hash_calc.py::update_hashes`); в ссылку на
  документ из БД его не возвращай — это стережёт
  `tests/test_master_registry_consistency.py`.

## Anti-drift тесты

В `tests/` есть мета-тесты, которые падают при рассинхроне кода и документации —
если правишь одну сторону, правь обе:

| Тест | Что стережёт |
|---|---|
| `test_mcp.py::test_mcp_lists_tools` | имена тулов в каталоге |
| `test_tool_naming_style.py` | только `name="snake_case"`, никаких `name="doc.list"` |
| `test_task_status_docstring_alignment.py` | docstring'и task-тулов и скилл `task-standard` перечисляют все 7 статусов |
| `test_orchestrator_skill_refs.py` | orchestrator SKILL.md не зовёт несуществующие тулы |
| `test_proposals_numbering.py` | номер RFC в `proposals/` занят одним файлом, строка README ведёт на файл со своим номером; новый номер — `scripts/next_number.py proposals` (видит все worktree и ветки) |
| `test_mcp_integration_doc.py` | числа в `docs/mcp-integration.md` = реальный `len(list_tools())` |
| `test_web_routes_audit.py` | живые web-роуты задокументированы |
| `test_server_profiles.py` | состав профилей: allowlist'ы `agent`/`minimal`, legacy вне `standard` |
| `test_profile_counts_prose.py` | `profile_counts --check`: числа в `profiles.py` и `docs/mcp-integration.md` = живому каталогу, каждый тул перечислен в одной строке семейств |
| `test_actor_kind_single_source.py` | `actor_kind` выводится только через `domain.entities.actor_kind_for_author` (ADR-012) |
| `infra/test_totals_status_aliases.py` | `section_totals`/`plan_totals`/`ready_tasks` перечисляют все написания статуса из `TASK_STATUS_ALIASES` (миграция 0035) |
| `infra/test_task_status_canonicalisation_migration.py` | бэкфилл 0037 сводит легаси-написания в канон, ready-множество при этом не гаснет |
| `services/test_task_status_write_canonicalisation.py` | ни один write-путь не пишет легаси-написание статуса в `task.status` |
| `services/test_services_layering.py`, `api/test_web_layer_imports.py` | слои не импортируют вверх |
| `services/test_explicit_any_ceiling.py` | явных `Any` в `cod_doc/` не больше `CEILING` по файлам, потолок плотный, исключений ANN401 в `pyproject.toml` нет (DEBT-083) |
| `test_mcp_closed_params_have_enum.py` | параметр MCP-тула с закрытым словарём несёт `enum` в схеме, открытые — в `OPEN` с причиной; у каждой схемы ответа корень `type: object`, без него клиент отвергает весь `tools/list` (DEBT-079) |
| `conftest.py::mcp_payload_parity` | у каждого вызванного в тестах MCP-тула `structuredContent` равен ответу: ключ, забытый в `TypedDict`, FastMCP молча выбрасывает (DEBT-082) |
| `services/test_services_import_cycles.py` | самая большая компонента циклов импортов в `services` (с импортами в телах функций) не больше `MAX_SCC_SIZE`, и потолок плотный (SVC-006) |
| `services/test_doc_events.py` | точки входа (CLI, MCP, web) зовут `event_wiring.install()`; `doc_service` не импортирует `link_service`; событие без подписчика падает (SVC-007) |
| `services/test_project_lookup_single_source.py` | `cod_doc/{cli,api,mcp}` не ищут проект по слагу сами: только `services.project_lookup` (в CLI — `cli/_common.require_project_id[_click]`) (SVC-008) |
| `services/test_presentation_no_orm_writes.py` | `cod_doc/{mcp,cli,api}` не пишут в ORM мимо сервисов: ни `session.add/delete/merge`, ни `*Repository(...).add/update/delete` (включая форму через локальную переменную); allowlist пуст (ADO-208, RFC 26 §5.1) |
| `services/test_activity_write_path.py` | каждый write-сервис эмитит activity event |
| `services/test_entity_deleted_published.py` | каждая функция services, что удаляет строку сущности (`RefKind`), публикует `entity_events.EntityDeleted`; прочие удаления — в `NOT_ENTITY` с обоснованием, список только сокращается (RFC 39 §3.5, REL-007) |
| `services/test_swap_boundary_imports.py` | границу свапа рантайма: `runtime_service`/`launchd_service` импортируют только stdlib, а у `update_service` нет ленивых импортов (инверсия правила ADO-179) |
| `services/test_task_mutation_surface_parity.py` | мутация в `task_service` и `story_service/` выставлена и в MCP, и в CLI (allowlist с обоснованиями внутри) |
| `services/test_doc_mutation_surface_parity.py` | то же для `doc_service` (STO-017) и `doc_tree_service` (ADO-116); долга нет — `update_status` и `delete` выставлены в DEBT-005/006 |
| `services/test_plan_mutation_surface_parity.py` | то же для `plan_service` (ADO-209): секции и планы на MCP и CLI; `freeze_projection` вне спеки — пишет через `doc_service` |
| `services/test_queue_mutation_surface_parity.py` | то же для `queue_service` (COR-033): `move`, а также чтения `items` и `transfer_hints` на MCP и CLI |
| `services/test_adr_mutation_surface_parity.py` | то же для `adr_service` (ARG-001): `relate`/`unrelate` на обеих поверхностях; долг CLI — `update`, `add_diagram`, `link_task`, каждый с обоснованием |
| `services/test_approval_mutation_surface_parity.py` | то же для `approval_service` (ACU-010): `resolve`/`cancel` на MCP и CLI; `request_doc_patch` — внутренний (собирает куратор), `request` — долг CLI с обоснованием |
| `services/test_migration_0034_preserves_data.py` | 0034 не теряет критерии и связи историй; новая миграция не зовёт `batch_alter_table` на таблице, на которую ссылаются по `ON DELETE CASCADE` (DEBT-012) |
| `api/test_agent_off_by_default.py` | `cod-doc serve` на свежем конфиге не запускает встроенного агента; `approval_resolve` не отсылает к `run_agent_once` (DEBT-036) |
| `services/test_migration_0035_preserves_data.py` | миграция не теряет секции и ссылки: наливает данные на предыдущей ревизии, потом гонит upgrade. На пустой БД такая потеря не видна |
| `domain/test_relation_vocabulary_unambiguous.py` | встроенный словарь отношений без неоднозначных троек `(токен, from, to)`; `blocked_by` у задач и у вопросов разведён (RFC 39 §3.2, REL-004) |
| `domain/test_relation_types_have_consumers.py` | у каждого встроенного типа отношения есть потребитель из `KNOWN_CONSUMERS`: тип без читателя — метка (REL-004) |
| `infra/test_no_new_link_tables.py` | новая таблица-связь (`to_kind`+`to_ref`, `*_kind`+`*_uid`, два FK на сущности, `*_link`/`*_relation`/`*_edge`) вне `ALLOWLIST` роняет CI; список только сокращается, цель — `relation*` (RFC 39 §3.8, REL-008) |
| `api/test_assist_target_on_pages.py` | обработчик страницы проекта (шаблон расширяет `base.html`, не `_frag/`) передаёт `assist_target` — иначе `⌘J` без предмета; `ALLOWLIST` — только страницы узла и входа, список только сокращается; экраны `SCREEN_*` уникальны и описаны в `skills/assist/lenses/project.md` (RFC 37 §16.3, ASI-077) |
| `cli/test_zsh_completion_drift.py` | `_cod-doc` = живое click-дерево; новая команда роняет CI до регенерации |
| `cli/test_zsh_completion_queries.py` | SQL дополнения выполняется на свежей схеме (ловит переименование колонки) |
| `cli/test_zsh_completion_runtime.py` | prelude в настоящем zsh: WAL-БД без `-shm`, Postgres-проект, нет файла — молчат, а не шумят |
| `cli/test_cli_startup_is_light.py` | `import cod_doc.cli` не тянет SQLAlchemy/Alembic; импорты `infra`/`services` живут в телах команд (ADO-179) |
| `cli/test_json_output_is_parseable.py` | `--json` печатается через `click.echo`, а не rich: иначе перенос и разметка молча портят значения (ADO-176) |

## Тестовые фикстуры

- `tests/conftest.py` — autouse-изоляция: подменяет `COD_DOC_HOME` на tmp,
  глушит workspace-discovery, сбрасывает process-wide API state между кейсами.
- `tests/services/conftest.py::engine_with_schema` — прогоняет
  `alembic upgrade head` в tmp SQLite, поэтому новая миграция подхватывается
  автоматически, без правки фикстур.
- `tests/_alembic.py::run_alembic` — единственная точка запуска alembic из
  тестов. `upgrade head` по ещё не существующему файлу SQLite обслуживается
  **копией шаблона**: настоящий alembic гоняется один раз за процесс, дальше
  `shutil.copyfile` (~1 мс вместо ~0.5 с). Один этот кэш срезал
  последовательный прогон с 644 с до 78 с; вместе с `-n auto --dist loadfile`
  (см. §«Команды») — ~60 с локально и 124 с на джобе `Test py3.13` против
  934 с до обеих правок.
  Кэш инвалидируется по размеру/mtime файлов
  `cod_doc/infra/migrations/versions/*.py`. Всё остальное — конкретная ревизия,
  `downgrade`, non-SQLite URL, уже существующий файл (миграционные тесты
  наливают данные на старой ревизии, потом гонят upgrade) — идёт в подпроцесс,
  как раньше. Пишешь фикстуру со схемой — зови `run_alembic`, а не
  `subprocess.run` напрямую.
- `tests/conftest.py::cheap_databases` — тот же шаблон получает код продукта
  (`init_project`, `init_hub`, `init_store` зовут `alembic.command.upgrade`), а
  SQLite и `os.fsync` в тестах не ждут диск. Настоящие прагмы — только в
  `test_sqlite_pragmas.py`.
- `tests/conftest.py::forget_compiled_statements` — чистит кэш маппера после
  теста: иначе запросы под движок прошедшего теста копятся в памяти воркера.
- `asyncio_mode = "auto"` — async-тесты не требуют маркера.

## Инструментарий сессии

- MCP-сервер `cod-doc` — **один постоянный HTTP-демон на машину**, а не
  субпроцесс на сессию (ADO-171). `com.cod-doc.mcp` на `127.0.0.1:8801`
  (профиль `standard`, тулы `task_*`/`doc_*`/`plan_*`/…) и
  `com.cod-doc.mcp-agent` на `:8802` (профиль `agent`, curator-тулы —
  `curator_next`/`ctx_*`/`context_get`/`agent_capabilities`/`agent_report`).
  Тем же launchd и тем же рантаймом живёт веб-UI — `com.cod-doc.web`. Доставка
  ревизий — `cod-doc update` (ADO-192): собирает ветку remote'а свежим venv,
  свапает рантайм, катит миграции уже новым бинарём, перезапускает демонов и
  чинит состояние проектов; откат — `cod-doc runtime rollback`, остальное
  управление сервисами — `cod-doc runtime status|version|restart|install|…`.
  Предпочитай тулы ad-hoc Python-скриптам.
  **`project` обязателен в каждом DB-туле:** демон общий для всех харнессов,
  поэтому дефолтного проекта у него нет вовсе, а `set_default_project`
  отказывает (`mcp/tools/_workspace.py`). Под stdio поведение прежнее.
  Профиль задаётся портом, не флагом клиента; бинарь — пиннованная
  non-editable сборка в `~/.cod-doc/runtime`, чтобы грязное рабочее дерево
  не роняло все харнессы разом.
- `/gate` — полный CI-гейт одной командой (обёртка над `scripts/gate.sh`).
- Скиллы `cod-doc:task-flow` (checkout → complete c sha, создание
  задач/секций) и `cod-doc:doc-sync` (markdown ↔ БД, hash-реестр,
  drift-семантика) живут в `plugins/cod-doc/skills/{task-flow,doc-sync}` —
  единственная копия (RFC 27 F14, AFT-013); локальных копий в `.claude/`
  больше нет. Скиллы проектно-агностичны, репо-специфику они намеренно не
  несут:
  - слаг проекта в cod-doc — `cod-doc`;
  - коммиты — по §«Конвенции» (conventional + ID задачи);
  - автор в `task_complete` / revision — имя агента сессии; трейлер
    соавторства — по инструкциям харнесса, а не из скилла.
- PostToolUse-хук напоминает про `doc import` после правки `.md` — это не шум,
  это закон репозитория.

## Конвенции

- **Русский текст в коде — норма.** `RUF001/002/003` и `E501` отключены для
  `cod_doc/**` и `tests/**` именно поэтому; не «чини» кириллицу в докстрингах.
- ruff: line-length 100, `select = E,W,F,I,UP,B,SIM,TCH,RUF` + политика
  качества `ANN,C901,PLR2004,RET,PERF,PTH` (голый `Any` запрещён, магические
  числа запрещены, сложность ≤15); mypy `strict` + `warn_unreachable` +
  `disallow_any_unimported`. Существующий долг — в ratchet-списке
  `per-file-ignores` (может только уменьшаться); правила и обоснования —
  `docs/system/standards/code-quality.md`.
  FastAPI/Pydantic/SQLAlchemy-типы намеренно живут вне `TYPE_CHECKING`
  (см. `runtime-evaluated-*` в `pyproject.toml`).
- Прогоняя тесты из окрашенного терминала — `env -u FORCE_COLOR`: rich красит
  вывод CLI в `CliRunner`, строковые ассерты падают на ANSI-кодах.
- Коммиты — conventional + ID задачи: `feat(flow): STB-014 (COD-052) — …`.
- Закрытие задачи — записью в БД (`task_complete` / `task_update_status`),
  не только правкой markdown. Закрытие секции плана → audit-отчёт в
  `docs/system/audit/`.
