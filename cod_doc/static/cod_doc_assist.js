/**
 * ASI-053 (RFC 37 §16.3, §22.3): панель ассистента в `#assist-dock`.
 *
 * - Cmd/Ctrl+J с любой страницы проекта, в том числе из поля ввода, и клик по
 *   `#assist-open` открывают/закрывают панель; без скрипта кнопка — ссылка на
 *   `/assist/new` (ASI-052). Хоткей сверяется по `ev.code`: в русской раскладке
 *   `key` — «о». Открытая палитра закрывается; при открытой шторке peek молчим
 *   (док вне <dialog> инертен; вариант в шторке — ASI-067).
 * - Текущий объект — по разметке, от частного к общему: выделение в секции
 *   документа (`[data-anchor]`) → строка в фокусе с `data-assist-kind` →
 *   `main.content[data-assist-kind]` → линза project с `data-assist-screen`.
 *   Сервер разрешает объект заново и права клиенту не доверяет.
 * - Esc в панели закрывает её и возвращает фокус; Cmd/Ctrl+Enter в композере
 *   отправляет. Открытость панели живёт в sessionStorage вкладки.
 *
 * HTML из данных страницы не собирается: панель — фрагмент сервера через
 * htmx, текст выделения уходит параметром запроса и в DOM попадает только
 * как `textContent`/`value`.
 */
(function () {
  'use strict';

  const dock = document.getElementById('assist-dock');
  const slug = document.body.dataset.project;
  if (!dock || !slug || !window.htmx) return;

  const KEY = 'codDocAssistOpen';
  const SELECTION_MAX = 2000; // = SELECTION_MAX_CHARS сервиса
  const isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
  const button = document.getElementById('assist-open');
  let opener = null;
  let focusOnOpen = false;

  if (!isMac) {
    const kbd = button && button.querySelector('.cmdk-kbd');
    if (kbd) kbd.textContent = 'Ctrl J';
  }

  function remember(on) {
    try {
      if (on) sessionStorage.setItem(KEY, '1');
      else sessionStorage.removeItem(KEY);
    } catch (e) { /* sessionStorage может быть запрещён — панель просто не вспомнится */ }
  }

  function remembered() {
    try { return sessionStorage.getItem(KEY) === '1'; } catch (e) { return false; }
  }

  function peekOpen() {
    const peek = document.getElementById('peek');
    return !!(peek && peek.open);
  }

  function isOpen() {
    return !!dock.querySelector('#assist-panel');
  }

  // Страница сессии (ASI-050) сама несёт панель: второй экземпляр в доке
  // задвоил бы id (#assist-live, #assist-chips).
  function pagePanel() {
    const panel = document.getElementById('assist-panel');
    return panel && !dock.contains(panel) ? panel : null;
  }

  function currentTarget(withSelection) {
    const main = document.querySelector('main.content');
    const page = main ? main.dataset : {};
    if (withSelection && page.assistKind === 'document') {
      const sel = window.getSelection();
      const text = sel && !sel.isCollapsed ? sel.toString().trim() : '';
      const node = sel && sel.anchorNode;
      const el = node && (node.nodeType === 1 ? node : node.parentElement);
      const section = el && el.closest('[data-anchor]');
      // Линзы section ещё нет (ASI-065): выделение едет предметом-документом с якорем.
      if (text && section && main.contains(section)) {
        return {
          kind: 'document', ref: page.assistRef, anchor: section.getAttribute('data-anchor'),
          selection: text.slice(0, SELECTION_MAX),
        };
      }
    }
    const active = document.activeElement;
    const row = active && active.closest ? active.closest('[data-assist-kind]') : null;
    if (row && row !== main) return { kind: row.dataset.assistKind, ref: row.dataset.assistRef || '' };
    if (page.assistKind) return { kind: page.assistKind, ref: page.assistRef || '' };
    return { kind: 'project', ref: '', screen: page.assistScreen || '' };
  }

  function open(target, focus) {
    opener = document.activeElement;
    focusOnOpen = focus;
    const params = new URLSearchParams();
    ['kind', 'ref', 'screen', 'anchor', 'selection'].forEach((k) => {
      if (target[k]) params.set(k, target[k]);
    });
    return window.htmx.ajax('GET', '/p/' + encodeURIComponent(slug) + '/assist/panel?' + params, {
      source: dock, target: dock, swap: 'innerHTML',
    });
  }

  // ASI-084: ниже 900 px панель — нижняя шторка поверх страницы (_ledger.css); страница
  // под ней выводится из Tab-порядка через inert. На широком экране панель немодальна.
  const sheet = window.matchMedia('(max-width: 899px)');
  function syncSheet() {
    const modal = sheet.matches && isOpen();
    document.querySelectorAll('body > header.topbar, body > main.content').forEach((el) => {
      el.inert = modal;
    });
  }
  sheet.addEventListener('change', syncSheet);

  function close() {
    dock.replaceChildren();
    syncSheet();
    remember(false);
    if (opener && document.contains(opener)) opener.focus();
    opener = null;
  }

  function focusComposer(root) {
    const box = root.querySelector('form.l-composer textarea:not([disabled])');
    if (box) box.focus();
  }

  function toggle() {
    const palette = document.getElementById('cmdk');
    const paletteOpen = !!(palette && palette.open);
    if (paletteOpen) palette.close();
    const page = pagePanel();
    const target = currentTarget(true);
    if (page) focusComposer(page);
    // Свежее выделение при открытой панели — переоткрыть на секцию, а не закрыть.
    else if (!isOpen() || target.selection) open(target, true);
    else if (paletteOpen) focusComposer(dock);
    else close();
  }

  function isAssistKey(ev) {
    const j = ev.code === 'KeyJ' || (ev.key || '').toLowerCase() === 'j';
    return j && (ev.metaKey || ev.ctrlKey) && !ev.altKey && !ev.shiftKey;
  }

  document.addEventListener('keydown', (ev) => {
    if (ev.defaultPrevented || peekOpen()) return;
    if (isAssistKey(ev)) {
      ev.preventDefault(); // Ctrl+J иначе открывает загрузки браузера
      toggle();
      return;
    }
    const t = ev.target;
    if (ev.key === 'Escape' && isOpen() && dock.contains(t) && !document.querySelector('dialog[open]')) {
      ev.preventDefault();
      close();
      return;
    }
    if (ev.key === 'Enter' && (ev.metaKey || ev.ctrlKey) && t.matches && t.matches('form.l-composer textarea')) {
      ev.preventDefault();
      t.form.requestSubmit();
    }
  });

  document.addEventListener('click', (ev) => {
    const t = ev.target;
    if (!t.closest) return;
    // Клик с модификатором — новая вкладка, как у обычной ссылки.
    if (button && t.closest('#assist-open') && !pagePanel()
        && !(ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.button !== 0)) {
      ev.preventDefault();
      toggle();
      return;
    }
    if (t.closest('[data-side-panel-close]') && dock.contains(t)) {
      close();
      return;
    }
    // «Приложить» до первого хода (без сессии у кнопки нет hx-post): ref уходит
    // скрытым полем с первой репликой, чип — превью.
    const item = t.closest('.l-assist-attach-item[data-ref]');
    if (item && !item.hasAttribute('hx-post')) attachBeforeTurn(item.getAttribute('data-ref'));
  });

  // ASI-062: ход кнопкой на странице предмета (`form[data-assist-open]`) отвечает в
  // `#assist-live` панели — панель сначала открывается на предмете формы, затем форма
  // уходит через htmx. Панель не открылась — обычный POST (303 на страницу сессии).
  function panelOn(kind, ref) {
    const panel = pagePanel() || dock.querySelector('#assist-panel');
    const composer = panel && panel.querySelector('form.l-composer');
    return !!(composer && panel.querySelector('#assist-live')
      && composer.elements.kind.value === kind && composer.elements.ref.value === ref);
  }

  document.addEventListener('submit', (ev) => {
    const form = ev.target;
    if (!form.matches || !form.matches('form[data-assist-open]')) return;
    const kind = form.elements.kind.value;
    const ref = form.elements.ref.value;
    if (panelOn(kind, ref)) return; // htmx формы отправит ход в #assist-live этой панели
    ev.preventDefault();
    ev.stopPropagation(); // фаза перехвата: до htmx формы событие не дойдёт
    const fallback = () => form.submit();
    open({ kind: kind, ref: ref }, false).then(
      () => (panelOn(kind, ref) ? form.requestSubmit() : fallback()), fallback,
    );
  }, true);

  function attachBeforeTurn(ref) {
    const panel = pagePanel() || dock.querySelector('#assist-panel');
    const form = panel && panel.querySelector('form.l-composer');
    if (!form) return;
    const taken = Array.prototype.some.call(form.querySelectorAll('input[name="context"]'), (i) => i.value === ref);
    if (taken) return;
    const input = document.createElement('input');
    input.type = 'hidden';
    input.name = 'context';
    input.value = ref;
    form.append(input);
    const chips = panel.querySelector('#assist-chips');
    if (chips) {
      const chip = document.createElement('span');
      chip.className = 'l-chip l-chip-neutral';
      const label = document.createElement('span');
      label.className = 'l-chip-text';
      label.textContent = ref;
      chip.append(label);
      chips.append(chip);
    }
  }

  // Режим хода не переключается, пока ход идёт (у #assist-live есть опрос).
  function syncMode() {
    document.querySelectorAll('form.l-composer').forEach((form) => {
      const fs = form.querySelector('fieldset');
      const box = form.querySelector('textarea');
      const live = document.getElementById('assist-live');
      if (fs && box) fs.disabled = box.disabled || !!(live && live.hasAttribute('hx-trigger'));
    });
  }

  // ASI-054: события assist.* шины (cod_doc_ws.js). `#assist-live` идущего хода
  // перезапрашивается сам (hx-trigger `assist:refresh from:body`); здесь — то, чего он
  // не видит: ход другого участника, сессию, открытую на предмете панели, смену чипов.
  document.body.addEventListener('assist:refresh', (ev) => {
    const msg = ev.detail || {};
    const panel = pagePanel() || dock.querySelector('#assist-panel');
    const form = panel && panel.querySelector('form.l-composer');
    const live = panel && panel.querySelector('#assist-live');
    if (!form || !live || !msg.session_id) return;
    const sid = form.elements.sid ? form.elements.sid.value : '';
    // Панель в доке перезагружается целиком; начатую реплику не затираем.
    const reloadable = dock.contains(panel) && !form.elements.text.value.trim();
    const reload = () => {
      focusOnOpen = false;
      const params = new URLSearchParams();
      ['kind', 'ref', 'anchor', 'selection'].forEach((k) => {
        if (form.elements[k] && form.elements[k].value) params.set(k, form.elements[k].value);
      });
      window.htmx.ajax('GET', '/p/' + encodeURIComponent(slug) + '/assist/panel?' + params, {
        source: dock, target: dock, swap: 'innerHTML',
      });
    };
    if (!sid) {
      // Сессии у панели нет: её мог открыть другой участник на этом же предмете.
      if (reloadable && msg.kind === 'assist.turn_started') reload();
      return;
    }
    if (sid !== msg.session_id) return;
    if (msg.kind === 'assist.turn_started' && !live.hasAttribute('hx-get')) {
      const after = document.getElementById('assist-live-after');
      const url = '/p/' + encodeURIComponent(slug) + '/assist/' + encodeURIComponent(sid)
        + '/messages?after=' + encodeURIComponent(after ? after.value : '0');
      window.htmx.ajax('GET', url, { source: live, target: live, swap: 'outerHTML' });
    } else if (msg.kind === 'assist.context_changed' && reloadable) {
      reload();
    }
  });

  // Индикатор хода не должен зависнуть: turn_done мог прийти до вставки #assist-live
  // ответом POST хода (быстрый ход) или во время обрыва WS. Один перезапрос ленты после
  // такой вставки и после переподключения; страховочный опрос every 10s — в шаблоне.
  function recheckLive() {
    const live = document.getElementById('assist-live');
    const url = live && live.getAttribute('hx-get');
    if (url) window.htmx.ajax('GET', url, { source: live, target: live, swap: 'outerHTML' });
  }
  document.body.addEventListener('assist:resync', recheckLive);
  document.body.addEventListener('htmx:afterSettle', (ev) => {
    const cfg = ev.detail && ev.detail.requestConfig;
    // afterSettle приходит на каждый вставленный элемент (OOB тоже) — берём только #assist-live.
    if (cfg && cfg.verb === 'post' && ev.target.id === 'assist-live') recheckLive();
  });

  // ASI-055: предложение применено (заголовок HX-Trigger) — страница под панелью
  // устарела. Точечной замены блоков нет: строка со ссылкой на перезагрузку.
  document.body.addEventListener('assist:applied', () => {
    const panel = dock.querySelector('#assist-panel');
    const thread = panel && panel.querySelector('#assist-thread');
    if (!thread || panel.querySelector('.l-assist-stale')) return;
    const line = document.createElement('p');
    line.className = 'l-assist-stale';
    line.setAttribute('role', 'status');
    const link = document.createElement('a');
    link.href = window.location.href;
    link.textContent = 'обновить';
    line.append('Страница изменилась — ', link);
    thread.before(line);
  });

  document.body.addEventListener('htmx:afterSwap', (ev) => {
    if (ev.detail.target === dock && isOpen()) {
      remember(true);
      // Автооткрытие при загрузке страницы фокус не забирает: страница листается клавишами.
      if (focusOnOpen) focusComposer(dock);
    }
  });
  document.body.addEventListener('htmx:afterSettle', syncMode);
  // Открытие, перезагрузка и очистка дока (в том числе OOB «ассистент выключен»).
  document.body.addEventListener('htmx:afterSettle', syncSheet);
  // Панель не открылась (нет линзы для объекта, ассистент выключен) — не
  // пытаемся снова на каждой следующей странице.
  document.body.addEventListener('htmx:afterRequest', (ev) => {
    if (ev.detail.target === dock && !ev.detail.successful) remember(false);
  });

  syncMode();
  if (remembered() && !pagePanel() && !peekOpen()) open(currentTarget(false), false);
})();
