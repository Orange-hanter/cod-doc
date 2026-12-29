r"""Tiny safe-by-default markdown renderer (WEB-006 + heading/blockquote).

Scope grew to cover MASTER.md preview on the project overview, in addition
to section bodies. Block-level features:
- ATX headings `# … ######`
- Bullet lists (`- ` / `* `)
- Ordered lists (`1. ` / `1) `, respects start number for resumed lists)
- Code fences ``` … ``` (language tag discarded; preserves whitespace)
- Blockquotes `> …` (collapsible consecutive lines)
- GFM tables: header `|`-row + delimiter `|---|:--:|` + body rows (COD-079)
- Paragraphs separated by blank lines
- Thematic break: `---` / `***` / `___` (три и более маркера, пробелы между
  ними допустимы) → `<hr />` (ADO-112)
- HTML-комментарии вырезаются; `<!-- @REVIEW: … -->` остаётся видимым как
  отдельный callout (ADO-111)
- Сворачиваемый блок: строка `<details>` / `<details open>` (можно сразу с
  `<summary>…</summary>` на той же строке), строка `<summary>…</summary>`,
  строка `</details>`. Это единственный «сырой» HTML, который проходит, и
  только целой строкой, без атрибутов, кроме `open`: рендерер выпускает
  собственные литералы тегов, текст summary идёт через `_render_inline`.
  Содержимое между тегами — обычный markdown.

What we still DO NOT render: footnotes, images, nested lists, GFM task-lists,
**setext-заголовки**. Последнее — сознательно: строка из дефисов под текстом
по CommonMark дала бы `<h2>`, и документ, начинающийся с YAML-frontmatter,
отрисовался бы как `<hr>` + `<h2>title: x</h2>` — YAML уехал бы в оглавление
и в `_slugify`-якоря. `<hr>` + абзац инертнее, а у единственного вызывающего
с сырым frontmatter (`pages/project.py`) блок срезает `strip_frontmatter`.

Inline features (escaped first, then matched):
- `code`, **bold**, *italic*, [text](url), [text](url "title")
- Markdown-active chars inside backticks are entity-shielded so `*foo*`
  inside `\`code\`` doesn't become italics inside <code>.

Adopted instead of pulling in `markdown-it-py` (~50 KB + transitive deps) to
honor capability §2 («no new deps without justification»).

Safety: every line is HTML-escaped before any markdown pattern runs — raw
HTML in user input cannot smuggle through.
"""

from __future__ import annotations

import re
from html import escape as html_escape

# ADO-112: одиночная строка из трёх и более `-`/`*`/`_`. Пробелы и табы
# между маркерами допустимы, поэтому `- - -` тоже горизонтальная черта —
# и именно поэтому ветка обязана стоять ВЫШЕ проверки буллита.
_THEMATIC_BREAK = re.compile(r"^ {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$")
# ADO-111: заметка ревьюера остаётся видимой, остальные комментарии глотаются.
_REVIEW_COMMENT = re.compile(r"^@REVIEW\b[:\s]*(.*)$", re.DOTALL)
_FRONTMATTER = re.compile(r"\A---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)

_INLINE_CODE = re.compile(r"`([^`]+)`")
_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_ITALIC = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
# Подсказка ссылки ищется в уже экранированном тексте: её кавычки — `&quot;`. Кавычки
# внутри допустимы, `](` — нет: незакрытая подсказка не должна съесть следующую ссылку.
_LINK_TITLE = re.compile(
    r"(\]\([^)\s]+\s+&quot;)((?:(?!\]\()[^<]|<code>[^<]*</code>)*?)(?=&quot;\s*\))"
)
_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)(?:\s+&quot;((?:(?!\]\()[^<])*?)&quot;\s*)?\)")
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_OL_ITEM = re.compile(r"^(\d+)[.)]\s+(.+)$")
# GFM table delimiter cell: optional leading/trailing colon (alignment), 1+ dashes.
_TABLE_DELIM_CELL = re.compile(r"^\s*:?-{3,}:?\s*$")
# ADR-049: сворачиваемый блок — только целой строкой. Атрибут допускается
# один — `open`; всё остальное (`onclick=…`) строку не матчит и уходит в escape.
_DETAILS_OPEN = re.compile(
    r"^\s*<details(?P<open>\s+open)?\s*>\s*(?:<summary>(?P<summary>.*?)</summary>)?\s*$",
    re.IGNORECASE,
)
_SUMMARY = re.compile(r"^\s*<summary>(?P<summary>.*?)</summary>\s*$", re.IGNORECASE)
_DETAILS_CLOSE = re.compile(r"^\s*</details>\s*$", re.IGNORECASE)


def _shield_inline_code(match: re.Match[str]) -> str:
    """Replace markdown-active chars inside `code` with HTML entities so
    later regex passes don't peek inside. Underscore is NOT shielded —
    we don't support `_italic_` syntax, and shielding it leaks ugly
    `&#95;` into source HTML for code snippets like `idempotency_key`.
    """
    content = match.group(1)
    for ch, entity in (("*", "&#42;"), ("[", "&#91;"), ("`", "&#96;")):
        content = content.replace(ch, entity)
    return f"<code>{content}</code>"


def _shield_link_title(match: re.Match[str]) -> str:
    """Подсказка ссылки — значение атрибута: тегов в ней быть не должно, поэтому
    `<code>` снимается, а `*` прячется от проходов bold/italic."""
    title = match.group(2).replace("<code>", "").replace("</code>", "")
    return match.group(1) + title.replace("*", "&#42;")


def strip_frontmatter(text: str) -> str:
    r"""Срезать ведущий YAML-frontmatter — блок между двумя строками ``---``.

    Публичная и **opt-in**: в теле документа из БД ведущий ``---`` — законная
    горизонтальная черта, и вырезать его нельзя. ``import_service`` разбирает
    frontmatter ещё при импорте, поэтому ``doc.preamble`` и тела секций сюда
    приходят уже без него. Единственный вызывающий с сырым файлом —
    ``pages/project.py`` (первые N строк MASTER.md с диска).
    """
    return _FRONTMATTER.sub("", text, count=1)


def _strip_html_comments(lines: list[str]) -> list[str]:
    """Вырезать HTML-комментарии, сохранив ``@REVIEW`` как маркер-строку.

    Почему отдельным проходом до основного цикла, а не веткой в нём:
    многострочный комментарий иначе рвётся blank-flush'ем на абзацы, а его
    внутренние ``#`` и ``- `` интерпретируются как разметка.

    Инвариантов четыре:

    * внутри тройной ограды не трогаем ничего — пример кода с комментарием
      обязан выжить;
    * текст до и после комментария на той же строке сохраняется;
    * строка, ставшая пустой после вырезания, удаляется целиком, иначе одна
      заметка посреди абзаца разорвёт его надвое;
    * незакрытый комментарий возвращается дословно вместе с хвостом документа
      — тот же принцип, что у незакрытой ограды: контент не теряем, ``<!--``
      отрисуется экранированным.

    Escape-first не нарушается: функция только удаляет символы из сырого
    текста, до ``html_escape`` в :func:`_render_inline`.
    """
    out: list[str] = []
    in_fence = False
    i = 0
    total = len(lines)

    while i < total:
        raw = lines[i]
        if raw.startswith("```"):
            in_fence = not in_fence
            out.append(raw)
            i += 1
            continue
        if in_fence:
            out.append(raw)
            i += 1
            continue

        kept = ""
        rest = raw
        markers: list[str] = []
        touched = False
        cursor = i

        while True:
            open_at = rest.find("<!--")
            if open_at == -1:
                kept += rest
                break
            kept += rest[:open_at]
            touched = True
            after = rest[open_at + 4 :]
            close = after.find("-->")
            if close != -1:
                body = after[:close]
                rest = after[close + 3 :]
            else:
                body_parts = [after]
                probe = cursor + 1
                while probe < total and "-->" not in lines[probe]:
                    body_parts.append(lines[probe])
                    probe += 1
                if probe >= total:
                    # Не закрыт до конца документа — отдать хвост как есть.
                    out.append(raw)
                    out.extend(lines[i + 1 :])
                    return out
                closing = lines[probe]
                at = closing.find("-->")
                body_parts.append(closing[:at])
                rest = closing[at + 3 :]
                body = "\n".join(body_parts)
                cursor = probe
            marker = _review_marker(body)
            if marker:
                markers.append(marker)

        # Пустой остаток непустой строки выбрасываем: иначе blank-flush
        # разорвёт абзац вокруг заметки.
        if not touched:
            out.append(raw)
        elif kept.strip():
            out.append(kept)
        out.extend(markers)
        i = cursor + 1

    return out


def _review_marker(body: str) -> str | None:
    """Свернуть тело ``@REVIEW``-комментария в одну служебную строку.

    ADO-111: acceptance требует, чтобы заметка осталась видна — как комментарий
    к секции или как callout, — но повторный GET не должен плодить дубликаты.
    Рендерим callout прямо в HTML: персистентности нет, значит и дублей нет.
    """
    m = _REVIEW_COMMENT.match(body.strip())
    if m is None:
        return None
    text = " ".join(m.group(1).split())
    return f"{_REVIEW_MARKER}{text}" if text else None


#: Служебный префикс между стрипом комментариев и диспетчером блоков.
#: В исходном markdown встретиться не может: символ вне BMP-набора разметки.
_REVIEW_MARKER = "\x00@REVIEW\x00"


#: Схемы, которые может нести ссылка из markdown. Экранирование не спасает
#: от `[x](javascript:…)`: кавычек там нет, а сам href исполняется по клику.
#: Тексты задач и документов пишут люди и агенты, читают все участники
#: проекта — `javascript:`, `data:`, `vbscript:` и прочие становятся текстом.
_SAFE_LINK_SCHEMES = frozenset({"http", "https", "mailto"})
_URL_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")
#: Браузер срезает ведущие управляющие символы URL: `\x01javascript:` — тоже
#: javascript. Такой href не пропускаем вовсе.
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _link(m: re.Match[str]) -> str:
    """`[label](url "title")` → ссылка, если схема безопасна; иначе — только текст."""
    label, url, title = m.groups()
    # Текст уже экранирован: ``<`` здесь — тег от кода или выделения внутри адреса. В
    # атрибуте он сбил бы разбор на теги у ``ProseLinks`` и выпустил текст из кавычек.
    if _CONTROL_CHARS.search(url) or "<" in url:
        return label
    scheme = _URL_SCHEME.match(url)
    if scheme and scheme.group(1).lower() not in _SAFE_LINK_SCHEMES:
        return label
    title_attr = "" if title is None else f' title="{title}"'
    return f'<a href="{url}"{title_attr}>{label}</a>'


def _render_inline(text: str) -> str:
    """Escape and apply inline markdown to a single line / paragraph."""
    text = html_escape(text)
    # Code first, with content shielded — so * inside backticks isn't bolded.
    text = _INLINE_CODE.sub(_shield_inline_code, text)
    text = _LINK_TITLE.sub(_shield_link_title, text)
    text = _BOLD.sub(r"<strong>\1</strong>", text)
    text = _ITALIC.sub(r"<em>\1</em>", text)
    return _LINK.sub(_link, text)


def render_inline(text: str) -> str:
    """Одна строка прозы (критерий истории) — экранирование и инлайн-разметка
    без абзаца: `<p>` внутри `<li>` критерия был бы лишним отступом (ADO-142)."""
    return _render_inline(text)


def _split_pipe_row(line: str) -> list[str]:
    """Split a GFM table row on `|`, ignoring leading/trailing pipe."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _parse_table_alignments(delim_line: str) -> list[str] | None:
    """Return per-column alignment ('left'|'right'|'center'|None) or None
    when ``delim_line`` is not a valid GFM delimiter row."""
    cells = _split_pipe_row(delim_line)
    if not cells or any(not _TABLE_DELIM_CELL.match(c) for c in cells):
        return None
    aligns: list[str] = []
    for raw in cells:
        c = raw.strip()
        left = c.startswith(":")
        right = c.endswith(":")
        if left and right:
            aligns.append("center")
        elif right:
            aligns.append("right")
        elif left:
            aligns.append("left")
        else:
            aligns.append("")
    return aligns


def _try_render_table(lines: list[str], i: int) -> tuple[str, int] | None:
    """If ``lines[i:]`` starts with a GFM table, render it; return
    ``(html, end_index_exclusive)``. Otherwise None.

    The caller should fall back to its normal line-by-line dispatch.
    """
    if i + 1 >= len(lines):
        return None
    head = lines[i]
    if "|" not in head or not head.strip():
        return None
    aligns = _parse_table_alignments(lines[i + 1])
    if aligns is None:
        return None
    headers = _split_pipe_row(head)
    if len(headers) != len(aligns):
        return None

    rows: list[list[str]] = []
    j = i + 2
    while j < len(lines):
        line = lines[j]
        if not line.strip() or "|" not in line:
            break
        cells = _split_pipe_row(line)
        # Pad / trim to the header width so jagged rows still render.
        if len(cells) < len(headers):
            cells.extend([""] * (len(headers) - len(cells)))
        elif len(cells) > len(headers):
            cells = cells[: len(headers)]
        rows.append(cells)
        j += 1

    def _cell_attr(idx: int) -> str:
        align = aligns[idx] if idx < len(aligns) else ""
        return f' style="text-align:{align}"' if align else ""

    out: list[str] = ['<table class="md-table">']
    out.append("<thead><tr>")
    for idx, h in enumerate(headers):
        out.append(f"<th{_cell_attr(idx)}>{_render_inline(h)}</th>")
    out.append("</tr></thead>")
    if rows:
        out.append("<tbody>")
        for row in rows:
            out.append("<tr>")
            for idx, cell in enumerate(row):
                out.append(f"<td{_cell_attr(idx)}>{_render_inline(cell)}</td>")
            out.append("</tr>")
        out.append("</tbody>")
    out.append("</table>")
    return "".join(out), j


def render_markdown(text: str) -> str:
    """Render markdown text into HTML. Returns "" for falsy inputs."""
    if not text:
        return ""

    blocks: list[str] = []
    in_fence = False
    fence_lang: str = ""
    fence_lines: list[str] = []
    paragraph_lines: list[str] = []
    list_items: list[str] = []
    ol_items: list[str] = []
    ol_start: list[int] = [1]  # mutable so inner closures can write without nonlocal
    blockquote_lines: list[str] = []
    details_depth = 0

    def flush_paragraph() -> None:
        if paragraph_lines:
            inline = _render_inline("\n".join(paragraph_lines))
            blocks.append(f"<p>{inline}</p>")
            paragraph_lines.clear()

    def flush_list() -> None:
        if list_items:
            rendered = "".join(f"<li>{_render_inline(item)}</li>" for item in list_items)
            blocks.append(f"<ul>{rendered}</ul>")
            list_items.clear()

    def flush_ol_list() -> None:
        if ol_items:
            rendered = "".join(f"<li>{_render_inline(item)}</li>" for item in ol_items)
            start_attr = f' start="{ol_start[0]}"' if ol_start[0] != 1 else ""
            blocks.append(f"<ol{start_attr}>{rendered}</ol>")
            ol_items.clear()
            ol_start[0] = 1

    def flush_blockquote() -> None:
        if blockquote_lines:
            inline = _render_inline("\n".join(blockquote_lines))
            blocks.append(f"<blockquote>{inline}</blockquote>")
            blockquote_lines.clear()

    def flush_all() -> None:
        flush_paragraph()
        flush_list()
        flush_ol_list()
        flush_blockquote()

    raw_lines = _strip_html_comments(text.splitlines())
    i = 0
    while i < len(raw_lines):
        line = raw_lines[i]
        if line.startswith("```"):
            flush_all()
            if in_fence:
                content = "\n".join(fence_lines)
                if fence_lang == "mermaid":
                    # Mermaid graphs render client-side via mermaid.js;
                    # the diagram source is escaped so untrusted input
                    # cannot inject HTML.
                    blocks.append(f'<div class="mermaid">{html_escape(content)}</div>')
                else:
                    # Emit a `language-<lang>` class so highlight.js can
                    # auto-detect and colourise the block. Bare ``` fences
                    # (no lang) get no class — highlight.js falls back to
                    # auto-detection on those.
                    lang_attr = f' class="language-{html_escape(fence_lang)}"' if fence_lang else ""
                    blocks.append(f"<pre><code{lang_attr}>{html_escape(content)}</code></pre>")
                fence_lines.clear()
                fence_lang = ""
                in_fence = False
            else:
                fence_lang = line[3:].strip().lower()
                in_fence = True
            i += 1
            continue
        if in_fence:
            fence_lines.append(line)
            i += 1
            continue
        if line.strip() == "":
            flush_all()
            i += 1
            continue
        # COD-079: GFM table — header row + delimiter row + body rows.
        # Tried before paragraphs / lists so leading `|` doesn't get
        # swallowed as plain text.
        table_render = _try_render_table(raw_lines, i)
        if table_render is not None:
            flush_all()
            html, end_idx = table_render
            blocks.append(html)
            i = end_idx
            continue
        # ADO-111: заметка ревьюера — отдельный блок, не проза документа.
        if line.startswith(_REVIEW_MARKER):
            flush_all()
            note = _render_inline(line[len(_REVIEW_MARKER) :])
            blocks.append(f'<aside class="md-review"><strong>REVIEW</strong> {note}</aside>')
            i += 1
            continue
        # ADO-112: горизонтальная черта. Порядок обязателен — ниже стоит
        # проверка буллита (`- `/`* `), которая превратила бы `- - -` в список
        # из одного пункта; выше стоит табличная, чтобы `|---|---|` остался
        # delimiter-строкой таблицы.
        if _THEMATIC_BREAK.match(line):
            flush_all()
            blocks.append("<hr />")
            i += 1
            continue
        # ADR-049: сворачиваемый блок. Теги — литералы рендерера, summary —
        # через `_render_inline` (escape-first). `</details>` без открытого
        # блока и `<summary>` вне блока остаются экранированным текстом.
        m_det = _DETAILS_OPEN.match(line)
        if m_det:
            flush_all()
            blocks.append("<details open>" if m_det.group("open") else "<details>")
            if m_det.group("summary") is not None:
                blocks.append(f"<summary>{_render_inline(m_det.group('summary'))}</summary>")
            details_depth += 1
            i += 1
            continue
        if details_depth:
            m_sum = _SUMMARY.match(line)
            if m_sum:
                flush_all()
                blocks.append(f"<summary>{_render_inline(m_sum.group('summary'))}</summary>")
                i += 1
                continue
            if _DETAILS_CLOSE.match(line):
                flush_all()
                blocks.append("</details>")
                details_depth -= 1
                i += 1
                continue
        # Heading? Slugify into id-attribute so anchor scroll works on TOC links.
        m = _HEADING.match(line)
        if m:
            flush_all()
            level = len(m.group(1))
            content = _render_inline(m.group(2))
            slug = _slugify(m.group(2))
            blocks.append(f'<h{level} id="{slug}">{content}</h{level}>')
            i += 1
            continue
        # Blockquote? Collapse consecutive `> …` lines into one <blockquote>.
        if line.startswith(">"):
            flush_paragraph()
            flush_list()
            flush_ol_list()
            blockquote_lines.append(line[1:].lstrip(" "))
            i += 1
            continue
        # Ordered list? (`1. item` or `1) item`)
        m_ol = _OL_ITEM.match(line)
        if m_ol:
            flush_paragraph()
            flush_blockquote()
            flush_list()
            if not ol_items:
                ol_start[0] = int(m_ol.group(1))
            ol_items.append(m_ol.group(2))
            i += 1
            continue
        # Продолжение пункта списка: строка с отступом или «ленивая» строка
        # без маркера сразу под пунктом (CommonMark). Без этого перенесённый
        # по ширине пункт рвался — хвост уезжал отдельным абзацем, а
        # следующий пункт открывал новый <ul>.
        # Маркер с отступом — вложенный список; вложенность не рендерим, он
        # становится соседним пунктом, а не текстом предыдущего.
        if list_items or ol_items:
            stripped = line.lstrip()
            if stripped.startswith(("- ", "* ")) or _OL_ITEM.match(stripped):
                line = stripped
            else:
                (list_items or ol_items)[-1] += "\n" + stripped
                i += 1
                continue
        # Bullet list?
        if line.startswith(("- ", "* ")):
            flush_paragraph()
            flush_blockquote()
            flush_ol_list()
            list_items.append(line[2:])
            i += 1
            continue
        flush_list()
        flush_ol_list()
        flush_blockquote()
        paragraph_lines.append(line)
        i += 1

    flush_all()
    if in_fence and fence_lines:
        # Unclosed fence — close gracefully so we never lose content.
        content = "\n".join(fence_lines)
        if fence_lang == "mermaid":
            blocks.append(f'<div class="mermaid">{html_escape(content)}</div>')
        else:
            lang_attr = f' class="language-{html_escape(fence_lang)}"' if fence_lang else ""
            blocks.append(f"<pre><code{lang_attr}>{html_escape(content)}</code></pre>")
    # Незакрытый блок закрываем, как и незакрытую ограду: разметка страницы
    # после тела не должна уехать внутрь чужого <details>.
    blocks.extend(["</details>"] * details_depth)

    return "\n".join(blocks)


_LEADING_NUMBER = re.compile(r"^\d+[.)]\s+")


def _prose_lines(text: str) -> list[str]:
    """Строки вне code fence и HTML-комментариев — то, что рендерер видит прозой."""
    out: list[str] = []
    in_fence = False
    for line in _strip_html_comments(text.splitlines()):
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return out


def outline(text: str, *, levels: tuple[int, ...] = (2, 3)) -> list[tuple[str, str]]:
    """Заголовки заданных уровней как ``(inline_html, anchor)``.

    Якорь тот же, что ставит :func:`render_markdown`, — ссылка из оглавления
    попадает в отрисованный заголовок. Ведущий номер («1. …») срезается:
    вызывающий выводит пункты нумерованным списком, и «1. 1.» было бы шумом.
    """
    items: list[tuple[str, str]] = []
    for line in _prose_lines(text or ""):
        m = _HEADING.match(line)
        if m and len(m.group(1)) in levels:
            title = m.group(2)
            items.append((_render_inline(_LEADING_NUMBER.sub("", title)), _slugify(title)))
    return items


def lead_paragraph(text: str, *, before_heading: bool = False) -> str:
    """Первый абзац прозы (не заголовок, не список, не таблица) как HTML.

    ``before_heading=True`` — только вводный абзац: если первым идёт
    заголовок, абзаца нет. Текст под заголовком — содержание раздела, а не
    суть документа (ADR-049: «Decision in brief»).
    """
    para: list[str] = []
    # Содержимое сворачиваемого блока — подробности, а не суть: пропускается.
    details_depth = 0
    for line in _prose_lines(text or ""):
        stripped = line.strip()
        if _DETAILS_OPEN.match(line) or (details_depth and _DETAILS_CLOSE.match(line)):
            if para:
                break
            details_depth += 1 if _DETAILS_OPEN.match(line) else -1
            continue
        if details_depth:
            continue
        if not stripped:
            if para:
                break
            continue
        if _HEADING.match(line):
            if para or before_heading:
                break
            continue
        if stripped.startswith(("|", ">", "- ", "* ")):
            if para:
                break
            continue
        para.append(stripped)
    return _render_inline("\n".join(para)) if para else ""


_SLUG_BAD = re.compile(r"[^\w\-]+", re.UNICODE)


def _slugify(text: str) -> str:
    """Compact heading → ASCII-ish id. Mostly for in-page anchor scroll."""
    s = text.strip().lower().replace(" ", "-")
    s = _SLUG_BAD.sub("", s)
    return s or "section"


# Autolink rewriter for bare ADR refs ('ADR-007') in already-rendered HTML.
# Skips matches inside <a ...>...</a>, <code>...</code>, and <pre>...</pre>
# so we don't rewrite already-linked text or in-code snippets.
_ADR_AUTOLINK_RE = re.compile(r"\bADR-\d{3,}\b")
_HTML_SKIP_RE = re.compile(
    r"(<a\b[^>]*>.*?</a>|<code\b[^>]*>.*?</code>|<pre\b[^>]*>.*?</pre>)",
    re.DOTALL | re.IGNORECASE,
)


def autolink_adr_refs(html: str, *, slug: str) -> str:
    """Wrap bare ``ADR-NNN`` mentions in already-rendered HTML with anchors
    to ``/p/<slug>/adr/<ADR-NNN>``.

    Used post-``render_markdown`` on pages where ADR cross-refs are likely
    (doc body, task description, ADR detail). Skips text inside ``<a>``,
    ``<code>``, ``<pre>`` so we never double-link or corrupt code samples.
    """
    if not html or "ADR-" not in html:
        return html

    parts: list[str] = []
    pos = 0
    for skip in _HTML_SKIP_RE.finditer(html):
        # Rewrite the chunk before the skipped span, leave the span as-is.
        parts.append(_rewrite_chunk(html[pos : skip.start()], slug))
        parts.append(skip.group(0))
        pos = skip.end()
    parts.append(_rewrite_chunk(html[pos:], slug))
    return "".join(parts)


def _rewrite_chunk(chunk: str, slug: str) -> str:
    return _ADR_AUTOLINK_RE.sub(
        lambda m: f'<a class="adr-ref" href="/p/{slug}/adr/{m.group(0)}">{m.group(0)}</a>',
        chunk,
    )
