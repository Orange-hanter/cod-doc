// Хелперы сборки экранов «As built» в cod-doc.pen (pen.dev execute).
// Подключение в execute: eval(ReadAsset("scripts/ab-kit.js")); затем AB.*.
// id компонентов — кит «AB · Кит (as built)» на странице «As built · кит».
// Экраны живут на страницах «As built · <группа>»: AB.screen(name, x, y, pageId).
var AB = (() => {
  const T = (name, content, o = {}) => ({type: "text", name, content, fontFamily: "$r-font-ui", fontSize: 13, fill: "$r-ink", ...o});
  const M = (name, content, o = {}) => T(name, content, {fontFamily: "$r-font-mono", fontSize: 12, ...o});
  const C = {
    page: "pgMn8", top: "Q6W3ry",
    groupTab: ["fSYVX", "AqWJT"], groupTabA: ["FACpi", "Nlpl5"],
    subTab: ["B0nFz", "NuRzL"], subTabA: ["v6kQ2F", "t9jcx"],
    crumbs: ["abvTD", "sWhb7", "Vpi3V"],
    btnSec: ["bsP9c", "p0odki"], btnPri: ["qVYdN", "cnPWA"],
    filter: ["c1McI", "N0hH1", "h9gpt"], filterA: ["B2JKk", "CeVCF", "us2XR"],
    progress: ["VlEUi", "NfdnR"],
    groupHead: ["St0fv", "VT9F8", "avSq0", "PY5Rs"],
    backBar: ["Mf6zT", "yHFIv", "Hi2cu", "BQE3k", "lXQnq", "no1u9"], id: ["qnFUf", "wGZgk"],
    select: ["AnPxU", "Y2JZs"], card: ["uyKP3", "aEROQ", "I4Yaq", "KK5rO"],
    row: ["wGTIc", "fyIgw", "f6Kc5", "WRuXQ", "R3WjOV", "M1MfFt"],
    rowMeta: ["m6CSV", "w12Ui", "ZDFgO", "AO95K", "A4Ban", "PiTLG", "hx3Ws", "IMugs"],
    segmented: "T3XAbf", sortBar: "CApKl", input: ["lEBgF", "rMxBR"],
    tags: {Neutral: ["EEvqx", "I2zoLh"], Ok: ["Ckpl9", "wzCbc"], Warn: ["nxm4q", "p1eKk1"], Signal: ["ELbe8", "hx3Ws"], Info: ["MeB57", "nySmk"]},
  };
  const TAG_COLORS = {Neutral: ["$ab-bg-soft", "$r-ink-2"], Ok: ["$r-ok-soft", "$r-ok"], Warn: ["$r-warn-soft", "$r-warn"], Signal: ["$r-signal-soft", "$r-signal"], Info: ["$r-info-soft", "$r-info"]};
  const GROUPS = [
    ["Overview", ["Overview", "Agent", "Metrics", "Costs"]],
    ["Docs", ["Docs", "Scenarios", "Code refs", "Search"]],
    ["Work", ["Tasks", "Stories"]],
    ["Plans", ["Plans", "Roadmap"]],
    ["Decisions", ["ADRs", "Questions", "Proposals"]],
    ["Activity", ["Feed", "Revisions", "Commits", "Routines"]],
  ];
  const tab = (spec, label, nm) => ({type: "ref", ref: spec[0], name: nm + " " + label, descendants: {[spec[1]]: {content: label}}});
  const tabs = (group, sub) => {
    const g = GROUPS.find((x) => x[0] === group);
    return {type: "frame", name: "Project Tabs", layout: "vertical", width: "fill_container", stroke: "$r-line", strokeWidth: {bottom: 1}, children: [
      {type: "frame", name: "Group Row", width: "fill_container", children: GROUPS.map(([l]) => tab(l === group ? C.groupTabA : C.groupTab, l, "Group"))},
      {type: "frame", name: "Sub Row", width: "fill_container", fill: "$ab-bg-alt", stroke: "$r-line", strokeWidth: {top: 1}, children: g[1].map((l) => tab(l === sub ? C.subTabA : C.subTab, l, "Sub"))},
    ]};
  };
  const crumbs = (trail, cur) => ({type: "ref", ref: C.crumbs[0], name: "Crumbs", descendants: {[C.crumbs[1]]: {content: trail}, [C.crumbs[2]]: {content: cur}}});
  // Newsreader без кириллицы: браузер берёт Georgia из стека --font-display.
  // Georgia в pen.dev нет — замена с кириллицей: $ab-font-display-cyr (PT Serif).
  const display = (text) => (/[А-яЁё]/.test(text) ? "$ab-font-display-cyr" : "$r-font-display");
  const header = (eyebrow, title, lead, actions = []) => ({type: "frame", name: "Page Header", width: "fill_container", gap: 24, alignItems: "end", children: [
    {type: "frame", name: "Titles", layout: "vertical", gap: 8, width: "fill_container", children: [
      M("Eyebrow", eyebrow.toUpperCase(), {fontSize: 11, fill: "$r-ink-2", letterSpacing: 1.2, lineHeight: 1.27}),
      T("Title", title, {fontFamily: display(title), fontSize: 32, fontWeight: /[А-яЁё]/.test(title) ? "400" : "500", fill: "$ab-fg-strong", lineHeight: 1.15, textGrowth: "fixed-width", width: "fill_container"}),
      ...(lead ? [T("Lead", lead, {fontSize: 14, lineHeight: 1.5, fill: "$r-ink-2", textGrowth: "fixed-width", width: "fill_container"})] : []),
    ]},
    ...(actions.length ? [{type: "frame", name: "Actions", gap: 8, alignItems: "center", children: actions}] : []),
  ]});
  const btn = (label, primary = false) => {
    const s = primary ? C.btnPri : C.btnSec;
    return {type: "ref", ref: s[0], name: "Button " + label, descendants: {[s[1]]: {content: label}}};
  };
  const filter = (label, count = "", active = false) => {
    const s = active ? C.filterA : C.filter;
    return {type: "ref", ref: s[0], name: "Filter " + label, descendants: {[s[1]]: {content: label}, [s[2]]: {content: String(count), enabled: count !== ""}}};
  };
  const tag = (kind, label) => ({type: "ref", ref: C.tags[kind][0], name: "Tag " + label, descendants: {[C.tags[kind][1]]: {content: label}}});
  const groupHead = (title, count, meta = "") => ({type: "ref", ref: C.groupHead[0], name: "Group " + title, width: "fill_container", descendants: {
    [C.groupHead[1]]: {content: title}, [C.groupHead[2]]: {content: String(count)}, [C.groupHead[3]]: {content: meta, enabled: meta !== ""}}});
  const backBar = (label, prev = "", pos = "", next = "") => ({type: "ref", ref: C.backBar[0], name: "Back Bar", width: "fill_container", descendants: {
    [C.backBar[1]]: {content: label}, [C.backBar[2]]: {content: prev}, [C.backBar[3]]: {content: pos}, [C.backBar[4]]: {content: next}, [C.backBar[5]]: {enabled: pos !== ""}}});
  const idChip = (label) => ({type: "ref", ref: C.id[0], name: "Id " + label, descendants: {[C.id[1]]: {content: label}}});
  const select = (value) => ({type: "ref", ref: C.select[0], name: "Select", descendants: {[C.select[1]]: {content: value}}});
  const card = (label, body, edit = true) => ({type: "ref", ref: C.card[0], name: "Card " + label, width: "fill_container", descendants: {
    [C.card[1]]: {content: label.toUpperCase()}, [C.card[2]]: {content: body}, [C.card[3]]: {enabled: edit}}});
  const listCard = (name, children) => ({type: "frame", name, layout: "vertical", width: "fill_container", fill: "$r-surface", stroke: "$r-line", strokeWidth: 1, cornerRadius: 8, clip: true, children});
  const row = (id, text, status, prio, close = true, kind = "Neutral") => ({type: "ref", ref: C.row[0], name: "Row " + id, width: "fill_container", descendants: {
    [C.row[1]]: {content: id}, [C.row[2]]: {content: text}, [C.row[3]]: {fill: TAG_COLORS[kind][0], enabled: status !== ""},
    [C.row[3] + "/" + C.tags.Neutral[1]]: {content: status, fill: TAG_COLORS[kind][1]}, [C.row[4]]: {content: prio, enabled: prio !== ""}, [C.row[5]]: {enabled: close}}});
  const PRIO = {critical: "$r-signal", high: "$r-ink", medium: "$r-ink-2", low: "$r-ink-3"};
  const rowMeta = (id, text, plan, section, kind, status, prio) => {
    const r = C.rowMeta, [bg, fg] = TAG_COLORS[kind];
    return {type: "ref", ref: r[0], name: "Row " + id, width: "fill_container", descendants: {
      [r[1]]: {content: id}, [r[2]]: {content: text}, [r[3]]: {content: plan}, [r[4]]: {content: section, enabled: section !== ""},
      [r[5]]: {fill: bg}, [r[5] + "/" + r[6]]: {content: status, fill: fg}, [r[7]]: {content: prio, fill: PRIO[prio] || "$r-ink-2"}}};
  };
  const input = (placeholder, width = 260) => ({type: "ref", ref: C.input[0], name: "Input", width, descendants: {[C.input[1]]: {content: placeholder}}});
  const bar = (width, ratio) => ({type: "ref", ref: C.progress[0], name: "Bar", width, descendants: {[C.progress[1]]: {width: Math.round(width * ratio)}}});
  // Таблица .grid: cols = [[label, width | "fill_container"], …]; ячейка — строка или узел.
  const table = (name, cols, rows, o = {}) => {
    const cell = (i, c) => ({type: "frame", name: "Cell", width: cols[i][1], padding: [8, 12], layout: "vertical", gap: 2,
      children: [typeof c === "string" ? T("V", c, {textGrowth: "fixed-width", width: "fill_container", lineHeight: 1.5}) : c]});
    return {type: "frame", name, layout: "vertical", width: "fill_container", fill: "$r-surface", stroke: "$r-line", strokeWidth: 1, cornerRadius: 6, clip: true, ...o, children: [
      {type: "frame", name: "Head Row", width: "fill_container", fill: "$ab-bg-alt", stroke: "$r-line", strokeWidth: {bottom: 1},
        children: cols.map(([l], i) => cell(i, T("Th", l.toUpperCase(), {fontSize: 11, fontWeight: "600", fill: "$r-ink-2", letterSpacing: 0.5})))},
      ...rows.map((r, j) => ({type: "frame", name: "Row " + j, width: "fill_container", stroke: "$r-line", strokeWidth: {bottom: 1}, children: r.map((c, i) => cell(i, c))})),
    ]};
  };
  const link = (text, mono = false, o = {}) => (mono ? M : T)("Link", text, {fill: "$r-info", ...o});
  // Старый заголовок .page-title (до Ledger): Inter 20/700 над вкладками.
  // WUI-018: повторы As built — компоненты в «AB · Кит · повторы» (страница «As built · кит»).
  const legacyTitle = (text) => ({type: "ref", ref: "r3Ite", name: "Page Title", descendants: {yFOh5: {content: text}}});
  const emptyDot = (glyph, text, hint) => ({type: "ref", ref: "hy24L", name: "Empty", width: "fill_container", descendants: {S4V9g: {content: glyph}, YS3cH: {content: text}, ZpDFU: hint ? {content: hint} : {enabled: false}}});
  const emptyDashed = (glyph, text, link, cmd) => ({type: "ref", ref: "d0DYl", name: "Empty", width: "fill_container", descendants: {WIHlA: {content: glyph}, b0mwsJ: {content: text}, SZ504: link ? {content: link} : {enabled: false}, w4WiX: {enabled: !!cmd}, iiJue: cmd ? {content: cmd} : {enabled: false}}});
  const stat = (label, value) => ({type: "ref", ref: "FFBNl", name: "Stat " + label, descendants: {F70dqB: {content: label}, ksrPv: {content: value}}});
  const nativeSelect = (value, styled = false, width) => ({type: "ref", ref: styled ? "ucgEv" : "V9RHw", name: "Native Select", ...(width ? {width} : {}), descendants: {[styled ? "UnqGf" : "h66asV"]: {content: value}}});
  const seg = (label, items, active) => ({type: "frame", name: "Seg " + label, height: 38, padding: 4, gap: 2, fill: "$ab-bg-alt", stroke: "$r-line", strokeWidth: 1, cornerRadius: 6, alignItems: "center", children: [
    T("Seg Label", label, {fontSize: 11, fill: "$r-ink-2"}),
    ...items.map((it) => ({type: "frame", name: "Seg " + it, height: 30, padding: [0, 12], cornerRadius: 4, alignItems: "center", fill: it === active ? "$r-surface" : "#00000000", stroke: it === active ? "$r-line" : "#00000000", strokeWidth: 1,
      children: [T("L", it, {fontWeight: it === active ? "600" : "500", fill: it === active ? "$ab-fg-strong" : "$ab-muted-strong"})]}))]});
  const screen = (name, x, y, page = C.page) => Insert(page, {type: "frame", name, x, y, width: 1440, height: 960, layout: "vertical", fill: "$r-paper", clip: true, placeholder: true, children: [
    {type: "ref", ref: C.top, name: "Top Bar", width: "fill_container"},
    {type: "frame", name: "Content", layout: "vertical", width: "fill_container", padding: [24, 104, 0, 104], gap: 24},
  ]});
  // Глобальные страницы (Projects / Standards / Settings): без ассистента и статуса демона, активный пункт навигации подчёркнут.
  const NAV = {Projects: ["z9uyt", "zG6Kt"], Standards: ["VFgCi", "iT5Wn"], Settings: ["GJSBR", "C7ur7V"]};
  const globalTop = (active) => ({type: "ref", ref: C.top, name: "Top Bar", width: "fill_container", descendants: {
    hTaQ8: {enabled: false}, gVgDr: {enabled: false},
    [NAV[active][0]]: {stroke: "$r-signal", strokeWidth: {bottom: 2}}, [NAV[active][1]]: {fill: "#FFFFFF"}}});
  const globalScreen = (name, x, y, active, page = C.page) => {
    const s = screen(name, x, y, page);
    const top = Get(s, {depth: 1}).children[0].id;
    for (const [k, v] of Object.entries(globalTop(active).descendants)) Update(top + "/" + k, v);
    return s;
  };
  const content = (s) => Get(s, {depth: 1}).children[1].id;
  return {T, M, C, globalTop, globalScreen, table, link, legacyTitle, emptyDot, emptyDashed, stat, nativeSelect, seg, display, groupHead, backBar, idChip, select, card, listCard, GROUPS, TAG_COLORS, PRIO, rowMeta, input, tabs, crumbs, header, btn, filter, tag, row, bar, screen, content};
})();
