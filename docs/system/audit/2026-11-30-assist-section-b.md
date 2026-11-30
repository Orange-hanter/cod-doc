# Аудит: ассистент страницы, секция B «Ядро» (план assist-2026-11)

Дата: 2026-11-30. Задачи ASI-013…ASI-031. RFC: `proposals/37-page-assistant.md`.

## Что реализовано

- Сервис `assist_service`: сессии, ход (`turn_start` / `turn_run` / `turn`), цикл с транспортом
  действий, линзы и пробелы, read-тулы модели, политика и матрица ролей, приватность, аудит,
  ретеншн (`sweep`), фоновые задачи (`background`), восстановление (`recover_interrupted`).
- FTS-вид `assist` (итоги закрытых сессий); при уровне `off` итоги не индексируются, в том числе
  при потолке узла `cfg.assist.max_access_level = off` (ASI-029: `assist_level` передаётся
  индексатору и `reindex_all`).
- CLI `cod-doc ask`: ход, REPL, пробелы, show/list, open/cancel/close/context, policy show/set.
  Ctrl+C закрывает ход сам (`turns.abort`); `stopped=error` даёт код возврата 6.
- MCP `assist_*` (10 тулов): чтение (`assist_gaps`, `assist_get`, `assist_list`,
  `assist_policy_get`) на профиле `agent` и в `READER_TOOLS`; ход и управление — standard/full;
  `ASSIST_TURN_TOOLS` — второе объектное исключение для слабых ролей. Демон MCP на старте
  вызывает `recover_interrupted` по проектам реестра, на остановке — `background.shutdown`.
- Гейт паритета `test_assist_mutation_surface_parity.py` (сканер расширен `extra_audit_calls`).

## Принятые расхождения с RFC 37

Перечень `design_gaps` секций A–B — `proposals/37-page-assistant.md` §22.1 (принят целиком). Сверх него:

| Где | Расхождение | Решение |
|---|---|---|
| §17, ASI-031 (`author` по умолчанию `mcp`) | PQ-5 владельцем не решён | `author` обязателен у `assist_open`, `assist_turn`, `assist_close` (тратят токены); у `assist_turn_cancel`, `assist_context_set`, `assist_policy_set` остаётся `mcp` |
| §17 (`assist_apply_edited`) | Тула нет | правка предложения — `approval_resolve(edited_args=…)` (секция C) |
| §17 (`agent`: только чтение) | Заморозка набора `agent` — вопрос владельцу PQ открыт | четыре read-тула добавлены в `AGENT_TOOLS` (8 → 12) по карточке ASI-030 |
| ASI-031 (гейт паритета: `turn_run` в `known_mutations`) | `turn_run` пишет событие через `loop` (другой файл), call-graph не выходит за файл | `turn_run` не в `known_mutations`; `turn_start` и `abort` в `internal_only` с обоснованием |
| `assist_service.open`, `policy_set` | поверхности зовут функции через имя пакета, как ищет сканер | `open` и `policy_set` реэкспортированы из `__init__` |
| Индексатор без `cfg` | `reindex_all` из CLI поиска, веба и `ensure_index` не знает потолка узла | параметр `assist_level` необязателен; без него — только строка проекта (shortcut) |

## Перенесено в фазу C

- Операции `CURATOR_OPS` для линз `question` и `document` (храповик `PENDING_OPS`).
- Правка и применение предложения (`approval_resolve(edited_args=…)`, ASI-038…ASI-040).
- Передача `assist_level` в `reindex_all` из CLI поиска, веба и `ensure_index` (нужен `cfg` в этих путях).
- Событие шины веба от хода через MCP не приходит: панель обновляется опросом (RFC 37 §16.4).
