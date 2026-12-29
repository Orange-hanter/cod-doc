"""Pure regex-based link parser — no DB, no I/O.

Stage 1 of the link pipeline: extracts every link form from a section body
into `ParsedLink`s. Subsequent stages (resolver / verifier / cascade) use
this output to look up targets in the DB.
"""

from __future__ import annotations

import re
from urllib.parse import unquote

from cod_doc.domain.entities import LinkKind
from cod_doc.services.markdown_parse import LINK_TITLE_PATTERN

from ._types import ParsedLink

_FENCE_RE = re.compile(r"```[A-Za-z0-9_+\-]*\n.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_WIKI_RE = re.compile(r"\[\[([^\]\n]+)\]\]")
# Группы: текст, адрес, подсказка (WUI-052). Подсказку каскады переименования
# возвращают в ссылку как есть. Начало подсказки — только первая ` "`, а `++` не даёт
# перебирать остальные: иначе строка из одних кавычек разбирается за квадрат.
_MD_LINK_RE = re.compile(
    r"\[([^\]\n]+)\]\("
    rf"((?:(?![ \t]+\")[^)\n])++(?={LINK_TITLE_PATTERN}\))|[^)\n]++)"
    rf"({LINK_TITLE_PATTERN})?\)"
)
_BARE_URL_RE = re.compile(r"https?://[^\s)\]]+")
# Bare ADR references: ADR-007, ADR-1234, etc. (3+ digits).  The pattern
# is unambiguous — does not collide with task ids (COD-NNN) or story ids
# (US-NNN). Matched only OUTSIDE existing wiki/markdown spans.
_ADR_BARE_RE = re.compile(r"\bADR-\d{3,}\b")
_PLACEHOLDER_TARGETS: frozenset[str] = frozenset(
    {
        "...",
        "<doc_key>",
        "ADR-NNN",
        "Document Name",
        "Doc|alias",
        "ID",
        "KEY",
        "NEW-DOC",
        "OLD",
        "OLD…",
        "Some Title",
        "Title",
        "Wiki Title",
        "doc-key",
        "href",
        "key",
        "path",
        "path/to",
        "rel",
        "relative/path",
        "src/file.py",
        "src/path.py",
        "url",
        "…",
    }
)

# OBI-020: code-ref extensions. A markdown link whose href ends in one of
# these is classified as LinkKind.CODE (not LinkKind.MARKDOWN). The list
# covers the languages COD-DOC's own codebase + projects it's expected to
# document: Python, JS/TS, Go, Rust, JVM family, C/C++, Ruby, PHP, Swift,
# shell, SQL, common config formats, web frontend.
_CODE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".pyi",
        ".pyx",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".mjs",
        ".cjs",
        ".vue",
        ".svelte",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".kts",
        ".scala",
        ".groovy",
        ".c",
        ".h",
        ".cpp",
        ".hpp",
        ".cc",
        ".hh",
        ".cxx",
        ".rb",
        ".php",
        ".swift",
        ".m",
        ".mm",
        ".sh",
        ".bash",
        ".zsh",
        ".fish",
        ".sql",
        ".yaml",
        ".yml",
        ".toml",
        ".json",
        ".ini",
        ".html",
        ".htm",
        ".css",
        ".scss",
        ".sass",
        ".less",
        ".dockerfile",
        ".lua",
        ".pl",
        ".r",
    }
)


# Ссылка на страницу веб-UI: ``/p/<slug>/<раздел>/<ключ>[#якорь]``. Так пишут
# MASTER и документы, выгруженные из веба; как путь к файлу она не резолвится:
# ``_href_to_doc_key`` срезал бы ``/`` и искал документ ``p/<slug>/docs/<key>``.
_WEB_ROUTE_RE = re.compile(r"^/p/[^/#?]+(?:/(?P<section>[^/#?]+)(?:/(?P<key>[^#?]*))?)?")
_WEB_ROUTE_KINDS: dict[str, LinkKind] = {
    "docs": LinkKind.MARKDOWN,
    "adr": LinkKind.ADR,
    "tasks": LinkKind.TASK,
    "stories": LinkKind.STORY,
}


_WEB_ROUTE_LINK_RE = re.compile(r"\]\(\s*/p/")


def is_web_route_link(raw: str) -> bool:
    """``raw`` — markdown-ссылка на страницу веб-UI (``[x](/p/<slug>/…)``)."""
    return _WEB_ROUTE_LINK_RE.search(raw) is not None


def _parse_web_route(href: str, raw: str, start: int) -> ParsedLink | None:
    """``/p/<slug>/…`` → ссылка на сущность проекта; ``None`` — не веб-роут.

    Документ, ADR, задача и история резолвятся как обычные ссылки на них;
    прочие страницы (план, роадмап, метрики) проверять нечем — это URL.
    Слаг в пути не сверяется: ссылка ищется в проекте документа-источника.
    """
    m = _WEB_ROUTE_RE.match(href)
    if m is None:
        return None
    kind = _WEB_ROUTE_KINDS.get(m.group("section") or "")
    key = unquote((m.group("key") or "").strip("/"))
    if kind is None or not key:
        return ParsedLink(raw=raw, kind=LinkKind.URL, start=start)
    anchor = href.partition("#")[2] or None
    if kind is LinkKind.MARKDOWN:
        if anchor:
            return ParsedLink(
                raw=raw,
                kind=LinkKind.SECTION,
                target_doc_key=key,
                anchor=unquote(anchor),
                start=start,
            )
        return ParsedLink(raw=raw, kind=kind, target_doc_key=key, start=start)
    if kind is LinkKind.ADR:
        return ParsedLink(raw=raw, kind=kind, target_adr_id=key, start=start)
    if kind is LinkKind.TASK:
        return ParsedLink(raw=raw, kind=kind, target_task_id=key, start=start)
    return ParsedLink(raw=raw, kind=kind, target_story_id=key, start=start)


def _is_code_href(href: str) -> bool:
    """OBI-020: is this href a code file (vs markdown doc / URL)?"""
    if not href:
        return False
    if href.startswith(("http://", "https://", "mailto:", "tel:")):
        return False
    path = href.split("#", 1)[0]
    path = path.split("?", 1)[0]
    # Reduce to extension — handles paths like 'cod_doc/services/foo.py'.
    if "." not in path:
        return False
    ext_idx = path.rfind(".")
    ext = path[ext_idx:].lower()
    return ext in _CODE_EXTENSIONS


def _split_code_href(href: str) -> tuple[str, str | None]:
    """Return (file_path, symbol) for a code-ref href.

    Symbol comes from the ``#fragment`` after the path; ``None`` if absent.
    Path normalization mirrors ``_href_to_doc_key`` for ``./``/``../`` chains.
    """
    file_path, _, symbol = href.partition("#")
    while file_path.startswith("../") or file_path.startswith("./"):
        file_path = file_path[3:] if file_path.startswith("../") else file_path[2:]
    if file_path.startswith("/"):
        file_path = file_path[1:]
    return file_path, (symbol or None)


def _strip_fenced_code(body: str) -> str:
    """Replace code spans/blocks with same-length whitespace to keep offsets."""
    without_fences = _FENCE_RE.sub(lambda m: " " * len(m.group(0)), body)
    return _INLINE_CODE_RE.sub(lambda m: " " * len(m.group(0)), without_fences)


def _href_to_doc_key(href: str) -> tuple[str | None, str | None]:
    """Resolve a markdown href to (doc_key, anchor). Returns (None, None) for URLs/empties."""
    if not href:
        return None, None
    if href.startswith(("http://", "https://", "mailto:", "tel:")):
        return None, None
    anchor: str | None = None
    if "#" in href:
        href, _, anchor = href.partition("#")
    # Strip leading `../` / `./` chains.
    while href.startswith("../") or href.startswith("./"):
        href = href[3:] if href.startswith("../") else href[2:]
    if href.startswith("/"):
        href = href[1:]
    if href.endswith(".md"):
        href = href[:-3]
    # Doc keys contain spaces, and a markdown href cannot (the web renderer's
    # link pattern stops at whitespace), so authors write `%20`. Decode last,
    # after the structural `../` / `.md` handling, so an encoded `%2E%2E/`
    # stays a literal name rather than turning into a path step.
    href = unquote(href)
    anchor = unquote(anchor) if anchor else anchor
    return (href or None, anchor or None)


def _is_placeholder_target(value: str | None) -> bool:
    """Return True for documentation examples that should not enter link graph."""
    if not value:
        return False
    cleaned = value.strip().split("#", 1)[0].split("?", 1)[0]
    while cleaned.startswith("../") or cleaned.startswith("./"):
        cleaned = cleaned[3:] if cleaned.startswith("../") else cleaned[2:]
    if cleaned.startswith("/"):
        cleaned = cleaned[1:]
    cleaned = cleaned[:-3] if cleaned.endswith(".md") else cleaned
    return cleaned in _PLACEHOLDER_TARGETS


def _classify_wiki_inner(inner: str, raw: str, start: int) -> ParsedLink:
    """Classify the contents of a `[[...]]` wiki match."""
    if inner.startswith("doc:"):
        rest = inner[4:]
        if "#" in rest:
            doc_key, _, anchor = rest.partition("#")
            return ParsedLink(
                raw=raw,
                kind=LinkKind.SECTION,
                target_doc_key=doc_key or None,
                anchor=anchor or None,
                start=start,
            )
        return ParsedLink(
            raw=raw,
            kind=LinkKind.CANONICAL,
            target_doc_key=rest or None,
            start=start,
        )
    if inner.startswith("task:"):
        return ParsedLink(
            raw=raw,
            kind=LinkKind.TASK,
            target_task_id=inner[5:] or None,
            start=start,
        )
    if inner.startswith("story:"):
        return ParsedLink(
            raw=raw,
            kind=LinkKind.STORY,
            target_story_id=inner[6:] or None,
            start=start,
        )
    if inner.startswith("adr:"):
        return ParsedLink(
            raw=raw,
            kind=LinkKind.ADR,
            target_adr_id=inner[4:] or None,
            start=start,
        )
    if _ADR_BARE_RE.fullmatch(inner):
        return ParsedLink(
            raw=raw,
            kind=LinkKind.ADR,
            target_adr_id=inner,
            start=start,
        )
    return ParsedLink(raw=raw, kind=LinkKind.WIKI, target_label=inner, start=start)


def _classify_md_link(href: str, raw: str, start: int) -> ParsedLink | None:
    """Classify one ``[text](href)``; ``None`` — not a link (placeholder, empty)."""
    href_path = href.split("#", 1)[0].split("?", 1)[0]
    if _is_placeholder_target(href_path):
        return None
    if href.startswith(("http://", "https://")):
        return ParsedLink(raw=raw, kind=LinkKind.URL, start=start)
    web = _parse_web_route(href, raw, start)
    if web is not None:
        return web
    # OBI-020: code-ref detection BEFORE doc-key parsing — files like
    # `src/auth.py` should not be treated as document keys.
    if _is_code_href(href):
        file_path, symbol = _split_code_href(href)
        return ParsedLink(
            raw=raw,
            kind=LinkKind.CODE,
            target_file_path=file_path or None,
            target_symbol=symbol,
            start=start,
        )
    doc_key, anchor = _href_to_doc_key(href)
    if anchor:
        return ParsedLink(
            raw=raw, kind=LinkKind.SECTION, target_doc_key=doc_key, anchor=anchor, start=start
        )
    if doc_key:
        return ParsedLink(raw=raw, kind=LinkKind.MARKDOWN, target_doc_key=doc_key, start=start)
    return None


def parse(body: str) -> list[ParsedLink]:
    """Extract every link form from a section body, in order of appearance.

    Skips fenced code blocks. Handles canonical/section/task/story refs (`[[...]]`),
    plain wiki labels (`[[Title]]`), markdown links with relative paths or URLs,
    and bare URLs. Bare URLs that fall inside a markdown link are de-duped.
    """
    text = _strip_fenced_code(body)
    out: list[ParsedLink] = []
    md_spans: list[tuple[int, int]] = []
    wiki_spans: list[tuple[int, int]] = []

    for m in _WIKI_RE.finditer(text):
        wiki_spans.append((m.start(), m.end()))
        inner = m.group(1).strip()
        if _is_placeholder_target(inner.split(":", 1)[-1]):
            continue
        out.append(_classify_wiki_inner(inner, m.group(0), m.start()))

    for m in _MD_LINK_RE.finditer(text):
        md_spans.append((m.start(), m.end()))
        link = _classify_md_link(m.group(2).strip(), m.group(0), m.start())
        if link is not None:
            out.append(link)

    def _inside_md(pos: int) -> bool:
        return any(s <= pos < e for s, e in md_spans)

    for m in _BARE_URL_RE.finditer(text):
        if _inside_md(m.start()):
            continue
        url = m.group(0).rstrip(".,;:!?")  # trim trailing punctuation
        out.append(ParsedLink(raw=url, kind=LinkKind.URL, start=m.start()))

    def _inside_span(pos: int, spans: list[tuple[int, int]]) -> bool:
        return any(s <= pos < e for s, e in spans)

    for m in _ADR_BARE_RE.finditer(text):
        # Skip if already inside a wiki / markdown link span — that path
        # already created a ParsedLink (LinkKind.ADR via wiki, or LinkKind.MARKDOWN
        # if someone wrote `[ADR-007](some-url)`).
        if _inside_span(m.start(), wiki_spans) or _inside_span(m.start(), md_spans):
            continue
        out.append(
            ParsedLink(
                raw=m.group(0),
                kind=LinkKind.ADR,
                target_adr_id=m.group(0),
                start=m.start(),
            )
        )

    out.sort(key=lambda p: p.start)
    return out
