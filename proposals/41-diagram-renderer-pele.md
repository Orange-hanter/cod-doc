---
type: rfc
---

# 41 — Рендер диаграмм: mermaid.js → pele

> Категория: 🟡 Адаптация · Риск: средний · Зависимости: нет

## 1. Контекст

Запрос владельца (2026-11-04): «можем в проекте вместо mermaid перейти на
https://pele.run/examples».

**Pele** — рендерер диаграмм команды Obsidian ([obsidianmd/pele](https://github.com/obsidianmd/pele),
MIT, v1.x): ESM, синхронный `render(text) → {svg}` / `mount(el, text)`,
без runtime-зависимостей, цвета через CSS-переменные `--pele-*`. Синтаксис —
**тот же Mermaid**: таргет 12.1.0, парсеры прогнаны против спецификаций
mermaid и differential fuzzing'ом. Поэтому переезд меняет рендерер, а не
контент: фенсы ` ```mermaid `, ADR-диаграммы в БД и серверные генераторы
графов остаются валидными.

Боли текущего mermaid, часть которых уже закрыта воркараундами в коде:

- **3.4 МБ вендор-бандл** (UMD 11.17.2, единственный файл в
  `static/vendor/`) с транзитивными зависимостями — dagre, DOMPurify и пр.
- **Кэшированный промис отказа**: при падении рендера библиотека держит
  rejected promise и повторный вызов не ретраится — в `base.html` стоит
  сброс `mermaidLib = null` с комментарием «отказ не кэшируется».
- **`run()` съедает исходники**: текст блоков приходится снимать в массив
  до вызова, чтобы fallback `<pre>` показал исходник.
- **Темы — JS-конфиг, не CSS**: смена light/dark требует ре-рендера всех
  схем, а тема у нас переключается атрибутом `data-theme` на `<html>`.
- **Чисто клиентский рендер** — FOUC: до загрузки JS схемы сырым текстом.

Порог RFC (skill `rfc-authoring`): трогает ≥ 2 слоя — `static/` +
`templates/` (лоадер, CSS), env-конфиг, вендор; ~5 задач. Новых сущностей
БД нет.

## 2. Текущее состояние (проверено по коду 2026-11-04)

| Факт | Где | Следствие |
|---|---|---|
| Вендорен UMD-бандл mermaid **11.17.2**, 3.4 МБ — единственный файл `vendor/` | `cod_doc/static/vendor/mermaid.min.js`, `api/web/templates_env.py:161-167` (ADO-233) | замена = один файл + два Jinja-глобала |
| `COD_DOC_MERMAID_SRC` переопределяет источник: URL на `.mjs` грузится `import()`, остальное — `<script>` | `templates_env.py:166`, `templates/web/base.html:49-76` | переименование env делаем через deprecated-алиас |
| `codDocMermaid(root)`: фильтр `.mermaid`-дивов по `dataset.codMermaid`; снимает `textContent` **до** `run()` («после run() текста в блоке уже нет»); `m.run({nodes, suppressErrors: true})`; при отказе `mermaidLib = null`; fallback `<pre class="mermaid-fallback">`; диспатчит `mermaid:rendered` c `detail.root` (WUI-003) | `templates/web/base.html:77-107` | контракты для сохранения: класс `.mermaid`, событие, fallback |
| Fence ` ```mermaid ` → `<div class="mermaid">` с `html_escape`, два кодпути | `api/web/markdown.py:370-374, 485-486` | **не меняется вообще** |
| `codDocEnhance` зовёт `codDocMermaid(root)` для страницы и каждого htmx-фрагмента; hljs пропускает `language-mermaid` | `static/cod_doc_app.js:59,67` | точка входа одна |
| Peek реагирует на `mermaid:rendered` → `holdScroll('mermaid')` | `static/cod_doc_peek.js:185-187` | имя события сохраняем |
| Темы — токены `--fg/--bg/--accent…` в `_base.css`, переключение `data-theme="dark"` на `<html>` | `static/css/_base.css:16-32,102-116`, `base.html:2,33` | pele-переменные ложатся на существующий механизм |
| Серверные генераторы mermaid-текста: граф решений ADR (ARG-006), dependency-граф plan-export; `adr_add_diagram` хранит mermaid в БД | `api/web/pages/adr.py:313,673-715`, `services/plan_service/export.py:60-88`, `mcp/tools/adr_tools.py`, `cli/adr/cmd_graph.py` | producers не трогаем |
| Тесты fence→div, экранирование, незакрытый фенс | `tests/api/test_web_markdown.py:190-209` | остаются зелёными без правок |
| ~17 ` ```mermaid `-блоков в `docs/system/`, 4 capability-дока описывают mermaid | `docs/system/capabilities/web-frontend.md` и др. | синтаксис простой (`graph TD`/`flowchart`) — совместим |

## 3. Предложение

### 3.1. Принцип: меняем рендерер, не формат

Всё, что *производит* mermaid-текст (markdown-фенсы, ADR-диаграммы в БД,
plan-export, страницы), остаётся без изменений. Меняется только
client-side rendering path: вендор, лоадер, тема.

### 3.2. Вендор

`cod_doc/static/vendor/pele.min.js` (ESM) вместо `mermaid.min.js`; старый
файл удаляется (история — в git). Полный бандл без tree-shaking
(`pele/core` + подтипы — не-goal, §5): pele без зависимостей и на порядок
меньше.

### 3.3. Лоадер в `base.html`

Тела `loadMermaid`/`codDocMermaid` меняются на pele; все внешние имена
сохраняются (`.mermaid`, `dataset.codMermaid`, `mermaid:rendered`,
`mermaid-fallback`) — `markdown.py`, `cod_doc_app.js`, `cod_doc_peek.js`
не трогаются:

```js
let peleLib = null;
const loadPele = () => peleLib || (peleLib = import(src).then((m) => m.default ?? m));
window.codDocMermaid = async (root) => {
  const blocks = [...root.querySelectorAll('.mermaid')]
    .filter((b) => !b.dataset.codMermaid);
  if (!blocks.length) return;
  blocks.forEach((b) => { b.dataset.codMermaid = '1'; });
  try {
    const pele = await loadPele();
    for (const b of blocks) pele.mount(b, b.textContent);
  } catch (e) {
    console.warn('[pele]', e);
    peleLib = null;   // тот же контракт «отказ не кэшируется»
  }
  blocks.forEach((b) => {
    if (b.querySelector('svg')) return;
    const pre = document.createElement('pre');
    pre.className = 'mermaid-fallback';
    pre.textContent = b.textContent;
    b.replaceChildren(pre);
  });
  document.dispatchEvent(new CustomEvent('mermaid:rendered', { detail: { root } }));
};
window.codDocMermaid(document);
```

Отличия от mermaid-версии: `mount(el, text)` держит исходник сам — снятие
`textContent` до рендера и `suppressErrors` уходят; после загрузки модуля
рендер синхронный. Имя функции `codDocMermaid` и маркеры оставлены
историческими — только тело меняется.

### 3.4. Тема через CSS-переменные

В `_base.css` рядом с токенами light/dark — блок `--pele-*`:

```css
html { --pele-bg: transparent; --pele-fg: var(--fg); --pele-accent: var(--accent); /* + series */ }
html[data-theme="dark"] { /* те же имена, тёмные значения */ }
```

Ре-рендер на смену темы не нужен — pele перекрашивает SVG без повторного
прохода. Точные значения series-цветов подбираются на реализации по
существующим токенам.

### 3.5. Конфиг

- `templates_env.py`: Jinja-глобалы `mermaid_src`/`mermaid_vendor_path` →
  `diagram_src`/`diagram_vendor_path` (единственный потребитель —
  `base.html`); env `COD_DOC_PELE_SRC`, вендор-путь `vendor/pele.min.js`;
  комментарий ADO-233 обновляется.
- `COD_DOC_MERMAID_SRC` — deprecated: при установке warning в лог и
  работает как алиас `COD_DOC_PELE_SRC`, пока последний не задан.

### 3.6. Тесты и проверка

- `tests/api/test_web_markdown.py:190-209` — зелёные без правок
  (fence-контракт не меняется).
- Новые: глобал `diagram_vendor_path` указывает на `vendor/pele.min.js`;
  override `COD_DOC_PELE_SRC` доезжает до `base.html`; deprecated
  `COD_DOC_MERMAID_SRC` логирует warning.
- Визуальный прогон вручную (light+dark): страница ADR-графа, страница
  плана с dependency graph, док с ` ```mermaid `-фенсами, peek-шторка
  (WUI-003 — `holdScroll` по событию).

## 4. Миграция / обратная совместимость

- **Контент не мигрирует.** Фенсы в `docs/system/`, ADR-диаграммы в БД,
  plan-export валидны: pele парсит Mermaid 12.1.0, в проекте простой
  синтаксис (`graph TD`, `flowchart`). GitHub продолжает рендерить фенсы
  как раньше.
- **Env**: `COD_DOC_MERMAID_SRC` → `COD_DOC_PELE_SRC` через
  deprecated-алиас (§3.5). На hermes переменная не задана (вендор по
  умолчанию) — переезд бесшовный.
- **Откат** — revert одного PR: вендор, лоадер и конфиг изолированы;
  фенсы и БД не затронуты.

## 5. Риски и что не делаем

**Риски:**

- **Молодость pele** (v1, активная разработка): API может меняться чаще,
  чем у mermaid. Митигация: вся интеграция в одном лоадере (~60 строк),
  откат одним revert'ом.
- **Не пиксель-в-пиксель**: у pele своя раскладка и стиль. Обязателен
  визуальный прогон §3.6; если раскладка графов деградирует — откат.
- **Диалект 11.17.2 → 12.1.0**: между минорами mermaid менялись дефолты
  стилей/конфига. В проекте простые `graph TD`/`flowchart`, но прогнать
  все ~17 блоков `docs/system/` и ADR-диаграммы в БД.

**Non-goals:**

- **Серверный рендер SVG** (sync `render()` в `markdown.py`) — отдельное
  решение после переезда; FOUC уходит только с ним, в этом RFC остаются
  fallback `<pre>` и клиентский рендер.
- **Tree-shaking** по типам диаграмм (`pele/core` + подтипы) — сначала
  целый бандл.
- **Переименование фенсов** (` ```diagram `) или миграция контента — нет.
- **Новые типы диаграмм** (sequence, gantt, C4) — по мере надобности; pele
  их уже поддерживает, это не задача RFC.
- **TUI** — mermaid там нет.

## 6. Оценка

~5 задач, ≤ 1 недели:

1. Вендор `pele.min.js` + правка `templates_env.py` (глобалы, env,
   deprecated-алиас).
2. Лоадер в `base.html` + CSS-переменные темы.
3. Тесты: новые + прогон существующих.
4. Визуальный прогон light+dark (ADR-граф, план, доки, peek).
5. Обновление `docs/system/capabilities/web-frontend.md` и
   ADO-233-комментария.

После принятия — `plan_create` scope `pele-renderer-2026-11`
(id_prefix `PEL`), декомпозиция skill'ом `plan-to-tasks`.
