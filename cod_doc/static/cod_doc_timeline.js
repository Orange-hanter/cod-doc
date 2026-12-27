/* COD-DOC web — таймлайн (COR-055): факт работы и прогноз на одной шкале.
 *
 * Данные — JSON в `.tl-data` (cod_doc/api/web/timeline_view.py), здесь
 * только раскладка: шкала тянется, масштабируется и открывается на весь экран.
 * Строка — группа (план или секция), раскрывается до задач. Полоса: сплошные
 * отрезки — задача в статусе «в работе», тонкая линия — между ними, светлая
 * часть — прогноз до p50, гаснущая — запас до p85. Тонкая линия под полосой — план,
 * прогноз из снимка (COR-056). Под датами — вехи (ромбы)
 * и релизы (точки). Нажатие на веху оставляет на шкале только её задачи.
 *
 * Время — UTC, как на остальных страницах. Координаты внутри SVG умножает на
 * регулятор размера текста viewBox, поэтому кегль здесь задан числами.
 */

(function () {
  const DAY = 86400;
  const NS = 'http://www.w3.org/2000/svg';
  const LABEL_WIDTH = 292;
  const NARROW = 700;
  const MIN_WINDOW = DAY * 0.4;
  // «Сегодня» стоит правее середины: справа прогноз, он короче прошлого.
  const PAST_SHARE = 0.57;
  // Отрезок без видимой ширины всё равно должно быть видно.
  const MIN_BAR = 4;
  const TIP_TASKS = 6;
  const AXIS_HEIGHT = 52;
  const MILESTONE_LANE = 27;
  const RELEASE_LANE = 30;
  // Точки релизов ближе этого сливаются в одну с числом.
  const RELEASE_GAP = 27;
  // Карточка → как снять её слушателей с document: htmx подменяет тело экрана.
  const live = new Map();
  let mounted = 0;

  const fmt = (options) => {
    const f = new Intl.DateTimeFormat('ru-RU', { timeZone: 'UTC', ...options });
    return (s) => f.format(new Date(s * 1000));
  };
  const dayMonth = fmt({ day: '2-digit', month: '2-digit' });
  const dayTime = fmt({ day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
  const dayOnly = fmt({ day: 'numeric' });
  const monthName = fmt({ month: 'long' });
  const yearOnly = fmt({ year: 'numeric' });
  const weekday = (s) => new Date(s * 1000).getUTCDay();
  const midnight = (s) => Math.floor(s / DAY) * DAY;
  // Прогноз «к концу дня» хранится полуночью следующего: подпись — сам день.
  const forecastDay = (s) => dayMonth(s - 1);

  const pen = document.createElement('canvas').getContext('2d');
  const sans = getComputedStyle(document.body).fontFamily;
  function textWidth(text, size = 13, weight = 400) {
    pen.font = `${weight} ${size}px ${sans}`;
    return pen.measureText(text).width;
  }
  function cut(text, width, size, weight) {
    if (textWidth(text, size, weight) <= width) return text;
    let lo = 0;
    let hi = text.length;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (textWidth(text.slice(0, mid) + '…', size, weight) <= width) lo = mid;
      else hi = mid - 1;
    }
    return text.slice(0, lo).trimEnd() + '…';
  }
  const clip = (text, n) => (text.length > n ? text.slice(0, n).trimEnd() + '…' : text);

  function el(name, attrs, parent, text) {
    const node = document.createElementNS(NS, name);
    for (const key in attrs) node.setAttribute(key, attrs[key]);
    if (text != null) node.textContent = text;
    parent.append(node);
    return node;
  }

  function duration(seconds) {
    const hours = seconds / 3600;
    if (hours < 1) return Math.max(1, Math.round(hours * 60)) + ' мин';
    if (hours < 48) return hours.toFixed(1).replace('.', ',') + ' ч';
    return Math.round(hours / 24) + ' дн';
  }
  const workTime = (tasks) =>
    tasks.reduce((n, t) => n + t.w.reduce((m, span) => m + span[1] - span[0], 0), 0);
  const min = (xs) => xs.reduce((m, x) => Math.min(m, x), Infinity);
  const max = (xs) => xs.reduce((m, x) => Math.max(m, x), -Infinity);

  function mount(card) {
    const source = card.querySelector('.tl-data');
    if (!source || card.dataset.ready) return;
    card.dataset.ready = '1';

    const data = JSON.parse(source.textContent);
    const head = card.querySelector('.tl-head');
    const body = card.querySelector('.tl-body');
    const rowsSvg = card.querySelector('.tl-rows');
    const overview = card.querySelector('.tl-overview');
    const tip = card.querySelector('.tl-tip');
    const fullButton = card.querySelector('[data-tl="full"]');
    const closedBox = card.querySelector('[data-tl="closed"]');
    const zoomButtons = card.querySelectorAll('[data-days]');

    const all = data.groups.flatMap((g) => g.tasks);
    // Без даты — в таблице вех, на шкале им места нет.
    const milestones = data.milestones.filter((m) => m.at).sort((p, q) => p.at - q.at);
    const unpick = card.querySelector('[data-tl="unpick"]');
    let picked = null;
    const closings = all.filter((t) => t.e).map((t) => t.e);
    const spans = all.flatMap((t) => t.w);
    const forecasts = all.filter((t) => t.p);
    const firstFact = Math.min(data.now, min(closings), min(spans.map((w) => w[0])),
      min(data.releases.map((r) => r.at)), min(milestones.map((m) => m.at)));
    const first = firstFact - 2 * DAY;
    // Закрытый план кончается последней работой, а не сегодняшним днём.
    const lastPoint = Math.max(max(closings), max(spans.map((w) => w[1])), max(forecasts.map((t) => t.p[2] || t.p[1])),
      max(data.releases.map((r) => r.at)), max(milestones.map((m) => m.hi || m.at)));
    const last = (Number.isFinite(lastPoint) ? lastPoint : data.now) + 2 * DAY;
    const maxWindow = Math.max(last - first, 420 * DAY);

    const clipId = `tl-window-${++mounted}`;
    const gone = new AbortController();
    const opened = new Set();
    let from = 0;
    let to = 0;
    let scale = 1;
    let width = 0; // ширина в координатах viewBox
    let left = 0;
    let right = 0;
    let moved = false;
    let animation = 0;

    const X = (s) => left + ((s - from) / (to - from)) * (right - left);
    const toTime = (x) => from + ((x - left) / (right - left)) * (to - from);
    const localX = (ev, svg) => (ev.clientX - svg.getBoundingClientRect().left) / scale;

    // ── Подсказка и нажатие ────────────────────────────────────────────
    function hideTip() { tip.classList.remove('is-shown'); }
    function showTip(target, title, text, ev) {
      const strong = document.createElement('strong');
      const rest = document.createElement('div');
      strong.textContent = title;
      rest.textContent = text;
      tip.replaceChildren(strong, rest);
      const box = target.getBoundingClientRect();
      const x = ev ? ev.clientX : box.left + 30;
      const y = ev ? ev.clientY : box.bottom - 12;
      const top = y + 20 + tip.offsetHeight > innerHeight ? y - tip.offsetHeight - 12 : y + 20;
      tip.style.left = Math.max(6, Math.min(x + 14, innerWidth - tip.offsetWidth - 8)) + 'px';
      tip.style.top = Math.max(6, top) + 'px';
      tip.classList.add('is-shown');
    }
    /* Полосы в Tab не участвуют: их сотни, а те же даты есть в подписи строки
       и в таблице под шкалой. */
    function describe(node, title, text) {
      node.setAttribute('aria-label', title + '. ' + text);
      node.addEventListener('pointermove', (ev) => { if (!drag) showTip(node, title, text, ev); });
      node.addEventListener('pointerleave', hideTip);
      node.addEventListener('focus', () => {
        if (node.matches(':focus-visible')) showTip(node, title, text);
      });
      node.addEventListener('blur', hideTip);
    }
    function press(node, key, action) {
      node.classList.add('tl-hit');
      node.setAttribute('role', 'button');
      node.setAttribute('tabindex', '0');
      node.dataset.key = key;
      node.addEventListener('click', () => { if (!moved) action(); });
      node.addEventListener('keydown', (ev) => {
        if (ev.key !== 'Enter' && ev.key !== ' ') return;
        ev.preventDefault();
        action();
      });
    }
    /* Ссылка в SVG даёт «открыть в новой вкладке»; шторке (cod_doc_peek.js)
       нужен HTML-элемент, поэтому обычное нажатие повторяет скрытая ссылка. */
    const proxy = document.createElement('a');
    proxy.className = 'rm-sr';
    proxy.tabIndex = -1;
    proxy.dataset.peek = '';
    proxy.setAttribute('aria-hidden', 'true');
    card.append(proxy);
    function taskLink(parent, task) {
      const href = data.task_base + encodeURIComponent(task.id);
      const link = el('a', { href, class: 'tl-hit' }, parent);
      link.addEventListener('dragstart', (ev) => ev.preventDefault());
      link.addEventListener('click', (ev) => {
        if (moved) { ev.preventDefault(); return; }
        if (ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
        ev.preventDefault();
        hideTip();
        proxy.href = href;
        proxy.click();
      });
      return link;
    }

    // ── Отрисовка ──────────────────────────────────────────────────────
    function visibleRows() {
      const rows = [];
      const ids = picked && new Set(picked.ids);
      data.groups.forEach((group) => {
        const tasks = ids ? group.tasks.filter((t) => ids.has(t.id)) : group.tasks;
        if (ids ? !tasks.length : closedBox && !closedBox.checked && !group.open) return;
        rows.push({ group, tasks });
        if (ids || opened.has(group.key)) tasks.forEach((task) => rows.push({ group, task, tasks: [task] }));
      });
      return rows;
    }

    function backdrop(svg, height, y, step, ticks, dayWidth) {
      if (dayWidth >= 9) {
        for (let t = midnight(from); t <= to; t += DAY) {
          if (weekday(t) % 6 !== 0) continue;
          const x = Math.max(left, X(t));
          const end = Math.min(right, X(t + DAY));
          if (end > x) el('rect', { x, y, width: end - x, height: height - y, class: 'tl-weekend' }, svg);
        }
      }
      ticks.forEach((t) => el('line', { x1: X(t), x2: X(t), y1: y, y2: height, class: 'tl-grid' }, svg));
    }

    function drawHead(step, ticks, dayWidth, todayVisible, narrow) {
      const spots = placeMilestones(narrow, dayWidth);
      const lanes = milestones.length ? Math.max(1, ...spots.map((s) => s.lane + 1)) : 0;
      const releasesTop = AXIS_HEIGHT + (lanes ? lanes * MILESTONE_LANE + 6 : 0);
      const height = releasesTop + (data.releases.length ? RELEASE_LANE : 0);
      size(head, height);
      backdrop(head, height, 44, step, ticks, dayWidth);
      const start = new Date(from * 1000);
      for (let i = 0; ; i++) {
        const month = Date.UTC(start.getUTCFullYear(), start.getUTCMonth() + i, 1) / 1000;
        if (month >= to) break;
        const next = Date.UTC(start.getUTCFullYear(), start.getUTCMonth() + i + 1, 1) / 1000;
        const x = Math.max(left, X(month));
        const room = Math.min(right, X(next)) - x;
        const name = monthName(month);
        const label = name[0].toUpperCase() + name.slice(1)
          + (room > 130 ? ' ' + yearOnly(month).replace(/\D/g, '') : '');
        if (room > textWidth(label, 13, 600) + 10) {
          el('text', { x: x + 4, y: 18, 'font-size': 13, 'font-weight': 600 }, head, label);
        }
      }
      const today = X(data.now);
      ticks.forEach((t) => {
        const x = X(t);
        if (x >= right - 8 || (todayVisible && Math.abs(x - today) < 42)) return;
        const daily = step === 1;
        el('text', {
          x: daily ? x + dayWidth / 2 : x + 4, y: 37, class: 'tl-soft', 'font-size': 11.5,
          'text-anchor': daily ? 'middle' : 'start',
        }, head, dayWidth > 4 ? dayOnly(t) : dayMonth(t));
      });
      if (todayVisible) drawToday(today, height);
      if (lanes) drawMilestones(spots, height, narrow);
      if (data.releases.length) drawReleases(releasesTop + 12, narrow);
    }

    function drawToday(today, height) {
      el('line', { x1: today, x2: today, y1: 42, y2: height, class: 'tl-today' }, head);
      el('rect', { x: today - 33, y: 24, width: 66, height: 19, rx: 9.5, class: 'tl-today-pill' }, head);
      el('text', {
        x: today, y: 37.5, 'text-anchor': 'middle', class: 'tl-today-text',
        'font-size': 11.5, 'font-weight': 600,
      }, head, 'сегодня');
    }

    // ── Вехи ───────────────────────────────────────────────────────────
    /* Название стоит рядом с ромбом, у правого края — слева от него; что
       налезает, уходит на дорожку ниже. */
    function placeMilestones(narrow, dayWidth) {
      const named = !narrow && dayWidth > 9;
      const taken = [];
      return milestones.filter((m) => m.at >= from && m.at <= to).map((milestone) => {
        const x = X(milestone.at);
        const name = named ? cut(milestone.t, 340, 12.5) : '';
        const room = named ? textWidth(name, 12.5) + 8 : 0;
        const flip = named && x + 18 + room > right;
        const start = x - 14 - (flip ? room + 4 : 0);
        const end = x + 14 + (flip ? 0 : room);
        let lane = 0;
        while (taken[lane] && taken[lane].some(([a, b]) => a < end + 8 && b > start - 8)) lane += 1;
        (taken[lane] ??= []).push([start, end]);
        return { milestone, x, name, flip, start, end, lane };
      });
    }
    function milestoneText(m) {
      const when = m.ok ? `Достигнута ${dayMonth(m.at)}`
        : `Прогноз, не срок: ≈ ${forecastDay(m.at)}, `
          + (m.hi ? `с запасом до ${forecastDay(m.hi)}` : 'запас дальше горизонта прогноза');
      return [`Горизонт: ${m.h}`, when, `Обязательного сделано: ${m.d} из ${m.n}`,
        picked === m ? 'Нажмите, чтобы вернуть все строки' : 'Нажмите, чтобы оставить только её задачи'].join('\n');
    }
    function pick(milestone) {
      picked = milestone;
      unpick.hidden = !milestone;
      if (milestone) unpick.textContent = `Веха: ${clip(milestone.t, 40)} ✕`;
      draw();
    }
    unpick.addEventListener('click', () => pick(null));
    function drawMilestones(spots, height, narrow) {
      const top = AXIS_HEIGHT + 14;
      if (!narrow) el('text', { x: 16, y: top + 4, 'font-size': 13, 'font-weight': 600 }, head, 'Вехи');
      spots.forEach(({ milestone, x, name, flip, start, end, lane }) => {
        const y = top + lane * MILESTONE_LANE;
        const on = picked === milestone;
        el('line', { x1: x, x2: x, y1: y + 10, y2: height, class: on ? 'tl-ms-line is-on' : 'tl-ms-line' }, head);
        const node = el('g', {}, head);
        el('rect', { x: start, y: y - 13, width: end - start, height: 26, rx: 13, class: on ? 'tl-ms-back is-on' : 'tl-ms-back' }, node);
        el('path', {
          d: `M${x} ${y - 9}L${x + 9} ${y}L${x} ${y + 9}L${x - 9} ${y}Z`,
          class: milestone.ok ? 'tl-ms is-reached' : 'tl-ms',
        }, node);
        if (name) {
          el('text', { x: x + (flip ? -15 : 15), y: y + 4.5, 'text-anchor': flip ? 'end' : 'start', 'font-size': 12.5 }, node, name);
        }
        describe(node, milestone.t, milestoneText(milestone));
        node.setAttribute('aria-label', milestone.t);
        node.setAttribute('aria-pressed', String(on));
        press(node, 'm:' + milestone.k, () => pick(on ? null : milestone));
      });
    }

    function releaseClusters() {
      const out = [];
      data.releases.filter((r) => r.at >= from && r.at <= to).forEach((release) => {
        const prev = out[out.length - 1];
        if (prev && X(release.at) - X(prev[0].at) < RELEASE_GAP) prev.push(release);
        else out.push([release]);
      });
      return out;
    }
    function releaseText(release) {
      const inside = release.n.slice(0, TIP_TASKS).join(', ')
        + (release.n.length > TIP_TASKS ? ` и ещё ${release.n.length - TIP_TASKS}` : '');
      return [`Выкачен ${dayTime(release.at)}`, clip(release.t || '', 200), inside && `Вошло: ${inside}`]
        .filter(Boolean).join('\n');
    }
    function drawReleases(y, narrow) {
      if (!narrow) el('text', { x: 16, y: y + 4, 'font-size': 13, 'font-weight': 600 }, head, 'Релизы');
      const clusters = releaseClusters();
      clusters.forEach((cluster, i) => {
        const [release] = cluster;
        // Точка — на первом релизе группы: так соседние группы не налезают.
        const x = X(release.at);
        const newest = cluster[cluster.length - 1];
        if (cluster.length > 1) {
          const node = el('g', {}, head);
          el('rect', { x: x - 13, y: y - 13, width: 26, height: 26, fill: 'transparent' }, node);
          el('circle', { cx: x, cy: y, r: 10, class: 'tl-release' }, node);
          el('text', {
            x, y: y + 4, 'text-anchor': 'middle', class: 'tl-release-count', 'font-size': 11, 'font-weight': 700,
          }, node, cluster.length);
          const names = cluster.slice(-TIP_TASKS).reverse()
            .map((r) => `${r.v} · ${dayTime(r.at)}${r.t ? '\n   ' + clip(r.t, 60) : ''}`);
          if (cluster.length > TIP_TASKS) names.push(`и ещё ${cluster.length - TIP_TASKS}`);
          describe(node, `Релизов: ${cluster.length}, ${release.v} … ${newest.v}`, names.join('\n'));
          press(node, 'r:' + release.v, () => {
            const pad = Math.max((newest.at - release.at) * 0.35, DAY / 4);
            markZoom(null);
            go(release.at - pad, newest.at + pad);
          });
          return;
        }
        const node = release.u
          ? el('a', { href: release.u, target: '_blank', rel: 'noopener', class: 'tl-hit' }, head)
          : el('g', {}, head);
        node.dataset.key = 'r:' + release.v;
        if (release.u) {
          node.addEventListener('dragstart', (ev) => ev.preventDefault());
          node.addEventListener('click', (ev) => { if (moved) ev.preventDefault(); });
        }
        el('rect', { x: x - 13, y: y - 13, width: 26, height: 26, fill: 'transparent' }, node);
        el('circle', { cx: x, cy: y, r: 5.5, class: 'tl-release' }, node);
        const next = clusters[i + 1] ? X(clusters[i + 1][0].at) - 14 : right;
        if (x + 11 + textWidth(release.v, 11.5) < next) {
          el('text', { x: x + 10, y: y + 4, class: 'tl-soft', 'font-size': 11.5 }, node, release.v);
        }
        describe(node, release.v, releaseText(release));
      });
    }

    // p85 за горизонтом прогноза — запас без конца, а не дата p50.
    const p85Of = (ahead) => (ahead.some((t) => !t.p[2]) ? null : max(ahead.map((t) => t.p[2])));
    function forecastText(ahead) {
      const p85 = p85Of(ahead);
      return `≈ ${forecastDay(max(ahead.map((t) => t.p[1])))}, `
        + (p85 ? `с запасом до ${forecastDay(p85)}` : 'запас дальше горизонта прогноза');
    }

    // ── План: прогноз из снимка ─────────────────────────────────────────
    /* Сдвиг считают только задачи, у которых план есть: заведённая позже
       не делает план просроченным. */
    function planOf(tasks) {
      const known = tasks.filter((t) => t.b);
      if (!known.length) return null;
      const end = max(known.map((t) => t.b[1]));
      const open = known.some((t) => !t.e && !t.p);
      const actual = max(known.map((t) => (t.e ? midnight(t.e) + DAY : t.p && t.p[1])));
      return { start: min(known.map((t) => t.b[0])), end, shift: open ? null : Math.round((actual - end) / DAY) };
    }
    const shiftText = (days) => (days > 0 ? `позже на ${days} дн.` : days < 0 ? `раньше на ${-days} дн.` : 'по плану');
    function planText(plan) {
      return `План: к ${forecastDay(plan.end)}` + (plan.shift === null ? '' : `, ${shiftText(plan.shift)}`);
    }
    function drawPlan(parent, tasks, y) {
      const plan = planOf(tasks);
      if (!plan) return;
      const x = X(plan.start);
      const w = Math.max(6, X(plan.end) - x);
      el('rect', { x, y: y + 3, width: w, height: 3, rx: 1.5, class: 'tl-plan' }, parent);
      if (plan.shift) {
        el('text', { x: x + w + 5, y: y + 9, 'font-size': 10.5, class: plan.shift > 0 ? 'tl-late' : 'tl-soft' }, parent,
          `${plan.shift > 0 ? '+' : '−'}${Math.abs(plan.shift)} дн.`);
      }
    }

    function rangeText(tasks) {
      const lines = [];
      const starts = tasks.flatMap((t) => t.w.map((w) => w[0]));
      const ends = tasks.flatMap((t) => (t.e ? [t.e] : t.w.map((w) => w[1])));
      if (starts.length) {
        lines.push(`Факт: ${dayMonth(min(starts))} → ${dayMonth(max(ends))}, `
          + `в работе ${duration(workTime(tasks))}`);
      } else if (ends.length) {
        lines.push(`Последнее закрытие: ${dayMonth(max(ends))}, начало не записано`);
      }
      const ahead = tasks.filter((t) => t.p);
      if (ahead.length) lines.push('Прогноз: ' + forecastText(ahead));
      const plan = planOf(tasks);
      if (plan) lines.push(planText(plan));
      const undated = tasks.filter((t) => !t.p && !t.e).length;
      if (undated) lines.push(tasks.length > 1 ? `Открытых задач без даты: ${undated}` : 'Прогноз: без даты');
      return lines.join('\n');
    }

    function groupLabel(parent, group, y, height, narrow) {
      const node = el('g', {}, parent);
      const baseline = y + (narrow ? 14 : 20);
      el('rect', { x: 0, y, width: narrow ? width : left - 12, height: narrow ? 20 : height, fill: 'transparent' }, node);
      el('path', {
        d: opened.has(group.key) ? `M14 ${baseline - 7}h8l-4 5z` : `M15 ${baseline - 9}v8l5 -4z`,
        class: 'tl-soft',
      }, node);
      const count = `${group.done} из ${group.total}`;
      const room = narrow ? width - 48 - textWidth(count, 11.5) : left - 48;
      el('text', { x: 30, y: baseline, 'font-size': 13, 'font-weight': 600 }, node, cut(group.label, room, 13, 600));
      if (narrow) {
        el('text', { x: width - 12, y: baseline, class: 'tl-soft', 'font-size': 11.5, 'text-anchor': 'end' }, node, count);
      } else {
        el('rect', { x: 30, y: y + 31, width: 120, height: 4, rx: 2, class: 'tl-meter' }, node);
        if (group.done) {
          el('rect', { x: 30, y: y + 31, width: Math.max(4, (120 * group.done) / group.total), height: 4, rx: 2, class: 'tl-fact' }, node);
        }
        el('text', { x: 158, y: y + 37, class: 'tl-soft', 'font-size': 11.5 }, node, count);
      }
      describe(node, group.label, [`Закрыто ${count}`, rangeText(group.tasks), clip(group.hint, 200)]
        .filter(Boolean).join('\n'));
      node.setAttribute('aria-expanded', opened.has(group.key));
      press(node, 'g:' + group.key, () => {
        if (!opened.delete(group.key)) opened.add(group.key);
        draw();
      });
    }

    function taskLabel(parent, task, y, height, narrow) {
      const node = taskLink(parent, task);
      node.dataset.key = 't:' + task.id;
      const baseline = y + (narrow ? 14 : 19);
      const idWidth = textWidth(task.id, 12, 600);
      el('rect', { x: 0, y, width: narrow ? width : left - 12, height: narrow ? 20 : height, fill: 'transparent' }, node);
      el('text', { x: 30, y: baseline, 'font-size': 12, 'font-weight': 600 }, node, task.id);
      el('text', { x: 38 + idWidth, y: baseline, class: 'tl-soft', 'font-size': 12 }, node,
        cut(task.t, (narrow ? width : left - 12) - 48 - idWidth, 12));
      describe(node, `${task.id} ${task.t}`, [`Статус: ${task.s}`, rangeText([task])].filter(Boolean).join('\n'));
    }

    function drawForecast(parent, tasks, who, isGroup, y, height) {
      const ahead = tasks.filter((t) => t.p);
      if (!ahead.length) return [];
      const start = min(ahead.map((t) => t.p[0]));
      const p50 = max(ahead.map((t) => t.p[1]));
      const p85 = p85Of(ahead) || last;
      const x = X(start);
      const w = Math.max(6, X(p50) - x);
      const node = el('g', {}, parent);
      if (p85 > p50) {
        el('rect', { x: x + w - 6, y, width: Math.max(6, X(p85) - x - w + 6), height, rx: 5, fill: 'url(#tl-fade)' }, node);
      }
      el('rect', { x, y, width: w, height, rx: Math.min(5, w / 2), class: 'tl-forecast' }, node);
      describe(node, who, 'Прогноз, не срок: ' + forecastText(ahead)
        + (isGroup ? `\nОткрыто задач: ${ahead.length}` : ''));
      return [[start, p85]];
    }

    /* Отрезки, между которыми на экране меньше 2 px, сливаются в одну полосу:
       иначе месяц работы — сотни наложенных прямоугольников. */
    function mergeSpans(items) {
      const merged = [];
      items.forEach((item) => {
        if (item.end < from || item.start > to) return;
        const prev = merged[merged.length - 1];
        if (prev && X(item.start) - Math.max(X(prev.end), X(prev.start) + MIN_BAR) < 2) {
          prev.end = Math.max(prev.end, item.end);
          prev.items.push(item);
        } else {
          merged.push({ start: item.start, end: item.end, items: [item] });
        }
      });
      return merged;
    }

    function factText(span) {
      const tasks = [...new Set(span.items.map((i) => i.task))];
      if (tasks.length > 1) {
        const a = dayMonth(span.start);
        const b = dayMonth(span.end);
        const names = tasks.slice(0, TIP_TASKS).map((t) => `${t.id} ${clip(t.t, 48)}`);
        if (tasks.length > TIP_TASKS) names.push(`и ещё ${tasks.length - TIP_TASKS}`);
        return [`${a === b ? a : a + ' → ' + b}, задач: ${tasks.length}`, names.join('\n')];
      }
      const [task] = tasks;
      const running = task.s === 'in_progress' && span.end === data.now;
      return [`${task.id} ${task.t}`, span.items[0].closing
        ? `Закрыта ${dayTime(task.e)}\nНачало работы не записано`
        : `${dayTime(span.start)} → ${running ? 'ещё в работе' : dayTime(span.end)}\n`
          + `Всего в работе: ${duration(workTime([task]))}`];
    }

    function drawFact(parent, tasks, isGroup, y, height) {
      const items = tasks.flatMap((task) => {
        if (task.w.length) return task.w.map(([start, end]) => ({ start, end, task }));
        return task.e ? [{ start: task.e, end: task.e, task, closing: true }] : [];
      }).sort((p, q) => p.start - q.start);
      if (!items.length) return [];
      const start = items[0].start;
      const end = max(items.map((i) => i.end));
      if (X(end) - X(start) > MIN_BAR) {
        el('rect', { x: X(start), y: y + height / 2 - 1, width: X(end) - X(start), height: 2, class: 'tl-link' }, parent);
      }
      mergeSpans(items).forEach((span) => {
        const x = X(span.start);
        const w = Math.max(MIN_BAR, X(span.end) - x);
        const [title, text] = factText(span);
        const only = span.items.every((i) => i.task === span.items[0].task) ? span.items[0].task : null;
        const node = only ? taskLink(parent, only) : el('g', {}, parent);
        if (only) node.setAttribute('tabindex', '-1');
        el('rect', { x: x - 5, y: y - 4, width: w + 10, height: height + 8, fill: 'transparent' }, node);
        // Закрытие без записанного начала — отметка, а не отрезок: у неё нет длины.
        el('rect', {
          x, y, width: w, height, rx: Math.min(isGroup ? 5 : 4, w / 2),
          class: span.items.every((i) => i.closing) ? 'tl-closing' : 'tl-fact',
        }, node);
        describe(node, title, text);
      });
      return items.map((i) => [i.start, i.end]);
    }

    /* Работа за краем окна — подсказка, где её искать. Справа она нужна и тогда,
       когда факт виден: прогноз плана может начинаться через месяц. */
    function drawHints(parent, ranges, undated, y) {
      const visible = ranges.filter(([s, e]) => s <= to && e >= from);
      const earlier = ranges.filter(([, e]) => e < from);
      const later = ranges.filter(([s]) => s > to);
      if (earlier.length && !visible.length) drawHint(parent, max(earlier.map(([, e]) => e)), false, y);
      if (visible.some(([, e]) => X(e) > right - 70)) return;
      if (later.length) drawHint(parent, min(later.map(([s]) => s)), true, y);
      else if (undated) {
        el('text', { x: right - 4, y, class: 'tl-soft', 'font-size': 11.5, 'text-anchor': 'end' }, parent, 'без даты');
      }
    }
    function drawHint(parent, goal, isLater, y) {
      const day = dayMonth(goal);
      const node = el('g', { class: 'tl-hit' }, parent);
      el('text', {
        x: isLater ? right - 4 : left + 4, y, class: 'tl-soft', 'font-size': 11.5,
        'text-anchor': isLater ? 'end' : 'start',
      }, node, isLater ? `${day} →` : `← ${day}`);
      describe(node, 'Перейти к ' + day, isLater ? 'Дальше видимого периода' : 'В видимом периоде работы нет');
      node.addEventListener('click', () => {
        if (moved) return;
        const half = (to - from) / 2;
        markZoom(null);
        go(goal - half, goal + half);
      });
    }

    function drawRows(step, ticks, dayWidth, todayVisible, narrow) {
      const rows = visibleRows();
      const above = narrow ? 20 : 0; // на узком экране подпись стоит над полосой
      const heightOf = (row) => (row.task ? 30 : 48) + above;
      const total = rows.reduce((n, row) => n + heightOf(row), 0) + 6;
      size(rowsSvg, total);
      backdrop(rowsSvg, total, 0, step, ticks, dayWidth);
      if (todayVisible) {
        el('line', { x1: X(data.now), x2: X(data.now), y1: 0, y2: total, class: 'tl-today' }, rowsSvg);
      }
      milestones.filter((m) => m.at >= from && m.at <= to).forEach((m) => {
        el('line', { x1: X(m.at), x2: X(m.at), y1: 0, y2: total, class: picked === m ? 'tl-ms-line is-on' : 'tl-ms-line' }, rowsSvg);
      });
      const window_ = el('clipPath', { id: clipId }, el('defs', {}, rowsSvg));
      el('rect', { x: left - 3, y: 0, width: right - left + 6, height: total }, window_);
      let y = 0;
      rows.forEach(({ group, task, tasks }) => {
        const height = heightOf({ task });
        const line = el('g', { class: 'tl-row' }, rowsSvg);
        el('rect', { x: 0, y, width: narrow ? width : left - 12, height: narrow ? above : height, class: 'tl-row-bg' }, line);
        if (task) taskLabel(line, task, y, height, narrow);
        else {
          if (y) el('line', { x1: 0, x2: width, y1: y, y2: y, class: 'tl-grid' }, line);
          groupLabel(line, group, y, height, narrow);
        }
        const plot = el('g', { 'clip-path': `url(#${clipId})` }, line);
        const barHeight = task ? 10 : 14;
        const barY = y + above + (task ? 9 : 16);
        const who = task ? `${task.id} ${task.t}` : group.label;
        const ranges = drawForecast(plot, tasks, who, !task, barY, barHeight)
          .concat(drawFact(plot, tasks, !task, barY, barHeight));
        drawPlan(plot, tasks, barY + barHeight);
        const undated = tasks.some((t) => !t.p && !t.e);
        drawHints(line, ranges, undated, barY + barHeight - 2);
        y += height;
      });
    }

    function drawOverview(narrow) {
      const height = 52;
      const floor = height - 10;
      size(overview, height);
      const at = (s) => left + ((s - first) / (last - first)) * (right - left);
      const dayWidth = ((right - left) * DAY) / (last - first);
      if (!narrow) {
        el('text', { x: 16, y: 24, 'font-size': 13, 'font-weight': 600 }, overview, 'Вся история');
        el('text', { x: 16, y: 40, class: 'tl-soft', 'font-size': 11.5 }, overview, 'закрыто задач по дням');
      }
      el('line', { x1: left, x2: right, y1: floor, y2: floor, class: 'tl-grid' }, overview);
      const perDay = new Map();
      closings.forEach((e) => perDay.set(midnight(e), (perDay.get(midnight(e)) || 0) + 1));
      const peak = max([...perDay.values()]);
      perDay.forEach((count, day) => {
        // Корень: день со 150 закрытиями не прижимает обычные дни к нулю.
        const h = Math.max(2, Math.sqrt(count / peak) * (height - 20));
        el('rect', { x: at(day), y: floor - h, width: Math.max(1, dayWidth - 1), height: h, rx: 1, class: 'tl-closed-day' }, overview);
      });
      const x = Math.min(right - 8, Math.max(left, at(from)));
      const end = Math.max(left, Math.min(right, at(to)));
      el('rect', { x, y: 5, width: Math.max(8, end - x), height: height - 10, rx: 6, class: 'tl-window' }, overview);
    }

    function size(svg, height) {
      svg.replaceChildren();
      svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
      svg.setAttribute('width', width * scale);
      svg.setAttribute('height', height * scale);
    }

    function draw() {
      hideTip();
      const active = document.activeElement;
      const key = body.contains(active) || head.contains(active) ? active.dataset.key : null;
      scale = parseFloat(getComputedStyle(card).getPropertyValue('--text-scale')) || 1;
      width = body.clientWidth / scale;
      const narrow = width < NARROW;
      left = narrow ? 12 : LABEL_WIDTH;
      right = width - 20;
      const dayWidth = ((right - left) * DAY) / (to - from);
      const step = [1, 2, 7, 14, 28].find((s) => dayWidth * s >= (s === 1 ? 30 : 46)) || 56;
      const ticks = [];
      // Недельные деления стоят на понедельниках: 1970-01-05 — понедельник.
      const anchor = 4 * DAY;
      const stepSeconds = step * DAY;
      for (let t = anchor + Math.ceil((from - anchor) / stepSeconds) * stepSeconds; t <= to; t += stepSeconds) {
        ticks.push(t);
      }
      const todayVisible = data.now >= from && data.now <= to;
      drawRows(step, ticks, dayWidth, todayVisible, narrow);
      drawHead(step, ticks, dayWidth, todayVisible, narrow);
      drawOverview(narrow);
      if (key) {
        const again = [...card.querySelectorAll('.tl-head [data-key], .tl-rows [data-key]')].find((n) => n.dataset.key === key);
        if (again) again.focus({ preventScroll: true });
      }
    }

    // Движение мыши чаще кадров: рисуем не больше раза за кадр.
    let queued = 0;
    function drawSoon() {
      if (queued) return;
      queued = requestAnimationFrame(() => { queued = 0; draw(); });
    }

    // ── Масштаб и сдвиг ────────────────────────────────────────────────
    function setWindow(start, end) {
      from = start;
      to = end;
    }
    function go(start, end) {
      const span = Math.min(maxWindow, Math.max(MIN_WINDOW, end - start));
      const centre = (start + end) / 2;
      const goal = [centre - span / 2, centre + span / 2];
      cancelAnimationFrame(animation);
      if (matchMedia('(prefers-reduced-motion: reduce)').matches || document.hidden) {
        setWindow(...goal);
        draw();
        return;
      }
      const [a, b] = [from, to];
      const began = performance.now();
      const frame = (now) => {
        const k = Math.min(1, Math.max(0, now - began) / 240);
        const eased = 1 - (1 - k) ** 3;
        setWindow(a + (goal[0] - a) * eased, b + (goal[1] - b) * eased);
        draw();
        if (k < 1) animation = requestAnimationFrame(frame);
      };
      animation = requestAnimationFrame(frame);
    }
    function around(days) {
      return [data.now - days * DAY * PAST_SHARE, data.now + days * DAY * (1 - PAST_SHARE)];
    }
    function windowFor(preset) {
      return preset === 'all' ? [first, last] : around(Number(preset));
    }
    function markZoom(preset) {
      zoomButtons.forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.days === preset)));
    }
    function zoom(factor) {
      const centre = (from + to) / 2;
      const half = ((to - from) / 2) * factor;
      markZoom(null);
      go(centre - half, centre + half);
    }

    zoomButtons.forEach((button) => button.addEventListener('click', () => {
      markZoom(button.dataset.days);
      go(...windowFor(button.dataset.days));
    }));
    card.querySelector('[data-tl="in"]').addEventListener('click', () => zoom(0.6));
    card.querySelector('[data-tl="out"]').addEventListener('click', () => zoom(1 / 0.6));
    card.querySelector('[data-tl="today"]').addEventListener('click', () => go(...around((to - from) / DAY)));
    if (closedBox) closedBox.addEventListener('change', draw);

    let drag = null;
    [head, rowsSvg].forEach((svg) => {
      svg.addEventListener('pointerdown', (ev) => {
        moved = false;
        if (ev.button !== 0) return;
        cancelAnimationFrame(animation);
        drag = { x: ev.clientX, from, to };
      });
      svg.addEventListener('pointermove', (ev) => {
        if (!drag) return;
        if (!ev.buttons) { drag = null; return; }
        const dx = ev.clientX - drag.x;
        if (!moved && Math.abs(dx) <= 4) return;
        if (!moved) {
          // Захват — только когда это уже перетаскивание: он уводит click с полосы.
          moved = true;
          svg.setPointerCapture(ev.pointerId);
          card.classList.add('is-dragging');
          markZoom(null);
        }
        const shift = ((dx / scale) * (drag.to - drag.from)) / (right - left);
        setWindow(drag.from - shift, drag.to - shift);
        drawSoon();
      });
      const stop = () => {
        drag = null;
        card.classList.remove('is-dragging');
        setTimeout(() => { moved = false; }); // после click, который придёт следом
      };
      svg.addEventListener('pointerup', stop);
      svg.addEventListener('pointercancel', stop);
      svg.addEventListener('wheel', (ev) => {
        if (ev.ctrlKey || ev.metaKey) {
          ev.preventDefault();
          const centre = toTime(localX(ev, svg));
          const factor = Math.exp(Math.max(-60, Math.min(60, ev.deltaY)) * 0.006);
          const span = (to - from) * factor;
          if (span < MIN_WINDOW || span > maxWindow) return;
          markZoom(null);
          setWindow(centre - (centre - from) * factor, centre + (to - centre) * factor);
          drawSoon();
        } else if (Math.abs(ev.deltaX) > Math.abs(ev.deltaY)) {
          ev.preventDefault();
          const shift = ((ev.deltaX / scale) * (to - from)) / (right - left);
          setWindow(from + shift, to + shift);
          drawSoon();
        }
      }, { passive: false });
    });

    function jump(ev) {
      const share = (localX(ev, overview) - left) / (right - left);
      const centre = first + Math.min(1, Math.max(0, share)) * (last - first);
      const half = (to - from) / 2;
      setWindow(centre - half, centre + half);
      drawSoon();
    }
    overview.addEventListener('pointerdown', (ev) => {
      if (ev.button !== 0) return;
      cancelAnimationFrame(animation);
      overview.setPointerCapture(ev.pointerId);
      markZoom(null);
      jump(ev);
    });
    overview.addEventListener('pointermove', (ev) => {
      if (overview.hasPointerCapture(ev.pointerId)) jump(ev);
    });

    // ── Полный экран ───────────────────────────────────────────────────
    const isFull = () => document.fullscreenElement === card || card.classList.contains('is-full');
    function afterFull() {
      const on = isFull();
      fullButton.textContent = on ? 'Свернуть' : 'На весь экран';
      fullButton.setAttribute('aria-pressed', String(on));
      document.documentElement.classList.toggle('tl-lock', on);
      draw();
    }
    function leaveOverlay() {
      card.classList.remove('is-full');
      afterFull();
    }
    async function toggleFull() {
      if (document.fullscreenElement === card) { await document.exitFullscreen(); return; }
      if (card.classList.contains('is-full')) { leaveOverlay(); return; }
      try {
        await card.requestFullscreen();
      } catch {
        // iPhone и встроенные окна полный экран не дают: карточка занимает окно.
        card.classList.add('is-full');
        afterFull();
      }
    }
    fullButton.addEventListener('click', toggleFull);
    document.addEventListener('fullscreenchange', afterFull, { signal: gone.signal });

    document.addEventListener('keydown', (ev) => {
      if (ev.defaultPrevented || ev.ctrlKey || ev.metaKey || ev.altKey) return;
      if (document.querySelector('dialog[open]')) return;
      if (ev.target.closest('input:not([type="checkbox"]), textarea, select, [contenteditable]')) return;
      if (ev.code === 'KeyF') {
        ev.preventDefault();
        toggleFull();
      } else if (ev.key === 'Escape' && card.classList.contains('is-full')) {
        leaveOverlay();
      } else if ((ev.key === 'ArrowLeft' || ev.key === 'ArrowRight') && (isFull() || card.contains(ev.target))) {
        ev.preventDefault();
        const shift = (to - from) * 0.2 * (ev.key === 'ArrowLeft' ? -1 : 1);
        go(from + shift, to + shift);
      }
    }, { signal: gone.signal });

    // Проект без работы за последний месяц открывается на всей истории.
    const [monthStart] = around(35);
    const quiet = !spans.some((w) => w[1] >= monthStart) && !closings.some((e) => e >= monthStart);
    const preset = quiet || card.dataset.range === 'all' ? 'all' : '35';
    markZoom(preset);
    setWindow(...windowFor(preset));
    if (data.groups.length === 1) opened.add(data.groups[0].key);
    const resized = new ResizeObserver(() => {
      if (Math.abs(body.clientWidth / scale - width) > 0.5) draw();
    });
    resized.observe(body);
    live.set(card, () => { gone.abort(); resized.disconnect(); });
    draw();
  }

  function mountAll() {
    live.forEach((unmount, card) => {
      if (card.isConnected) return;
      unmount();
      live.delete(card);
      document.documentElement.classList.remove('tl-lock');
    });
    document.querySelectorAll('.tl-card').forEach(mount);
  }
  mountAll();
  // htmx подменяет тело экрана при перестановке плана.
  document.addEventListener('htmx:load', mountAll);
})();
