"""Приватность перед LLM: llm-ignore и маскировка секретов (RFC 37 §15.4, ASI-001).

Лист services: не знает о БД, проектах и шлюзе. Корень проекта и шаблоны передаёт
вызывающий. Решает «можно ли читать источник» (`is_ignored`) и «что вырезать из
текста перед отправкой» (`mask`, `guard_messages`).
"""

from __future__ import annotations

import copy
import functools
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast

from cod_doc.services.sensitivity_scanner import SECRET_PATTERNS

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

IGNORE_FILE: Final = ".cod-doc/llm-ignore"

_DOC_PREFIX: Final = "doc:"
_KIND_RE: Final = re.compile(r"^([A-Za-z_]{2,}):")
# Виды ссылок на сущности БД (грамматика `kind:ref` RFC 39), у которых нет файла:
# llm-ignore их не закрывает. Любой другой вид, кроме doc/section/code/design, — отказ.
_ENTITY_KINDS: Final = frozenset(
    {
        "task",
        "story",
        "criterion",
        "adr",
        "question",
        "scenario",
        "plan",
        "plan_section",
        "task_doc",
        "finding",
        "module",
        "persona",
        "url",
        "revision",
        "project",
    }
)
_MIN_BEARER_LEN: Final = 16
_MIN_SECRET_LEN: Final = 6
_MASKED_PREFIX: Final = "[masked:"
_TORN_WORD_MAX: Final = 200


class PrivacyConfigError(ValueError):
    """Невалидная дополнительная маска."""


@dataclass(frozen=True, slots=True)
class IgnoreRule:
    pattern: str  # как в файле, без ведущего '!'
    negated: bool
    regex: re.Pattern[str]


@dataclass(frozen=True, slots=True)
class PrivacyPolicy:
    ignore: tuple[IgnoreRule, ...]
    mask: tuple[tuple[str, re.Pattern[str]], ...]  # (вид, выражение)

    @property
    def has_doc_rules(self) -> bool:
        return any(r.pattern.lstrip("!").startswith(_DOC_PREFIX) for r in self.ignore)


@dataclass(frozen=True, slots=True)
class MaskResult:
    text: str
    hits: int


# ── Маски ────────────────────────────────────────────────────────────────────
# Группа `secret` — заменяется только она; нет группы — заменяется всё совпадение.
_BUILTIN_BEFORE: Final[tuple[tuple[str, str, int], ...]] = (
    (
        "pem_private_key",
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
        re.DOTALL,
    ),
    ("bearer", rf"\bBearer\s+(?P<secret>[A-Za-z0-9._~+/=-]{{{_MIN_BEARER_LEN},}})", 0),
    ("openai_key", r"\bsk-[A-Za-z0-9_-]{20,}", 0),
)
_BUILTIN_AFTER: Final[tuple[tuple[str, str, int], ...]] = (
    (
        "assignment",
        # Квантификаторы ограничены: `[\w.-]*` по обе стороны слова-ключа давали
        # квадратичный перебор на длинном идентификаторе без совпадения (ReDoS).
        r"\b[\w.-]{0,64}(?:PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY)[\w.-]{0,64}\s{0,8}[:=]\s{0,8}"
        rf"(?P<q>[\"'])?(?P<secret>(?(q)[^\"'\n]{{{_MIN_SECRET_LEN},}}"
        rf"|[^\s,;\"']{{{_MIN_SECRET_LEN},}}))",
        re.IGNORECASE,
    ),
    # Имя схемы ограничено по той же причине: `a.a.a…` без `://` перебиралось квадратично.
    (
        "dsn_password",
        r"\b[a-z][a-z0-9+.-]{0,30}://[^\s:/@]+:(?P<secret>[^\s/]+)@",
        re.IGNORECASE,
    ),
)
_PLACEHOLDER_RE: Final = re.compile(
    r"<.*>|\$\{.*\}|\{\{.*\}\}|none|null|true|false", re.IGNORECASE | re.DOTALL
)


def _builtin_masks() -> list[tuple[str, re.Pattern[str]]]:
    def comp(rows: tuple[tuple[str, str, int], ...]) -> list[tuple[str, re.Pattern[str]]]:
        return [(k, re.compile(p, f)) for k, p, f in rows]

    return [*comp(_BUILTIN_BEFORE), *SECRET_PATTERNS, *comp(_BUILTIN_AFTER)]


# ── llm-ignore ───────────────────────────────────────────────────────────────


def _glob_to_regex(body: str, *, anchored: bool) -> str:
    out: list[str] = []
    i = 0
    while i < len(body):
        c = body[i]
        if body.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if body.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        out.append("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c))
        i += 1
    head = "" if anchored else "(?:.*/)?"
    return f"^{head}{''.join(out)}(?:/.*)?$"  # совпадение каталога закрывает и содержимое


def _compile_rule(line: str) -> IgnoreRule | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    negated = line.startswith("!")
    pattern = line[1:] if negated else line
    is_doc = pattern.startswith(_DOC_PREFIX)
    body = pattern[len(_DOC_PREFIX) :] if is_doc else pattern
    body = body.rstrip("/")
    anchored = is_doc or "/" in body
    body = body.lstrip("/")
    if not body:
        return None
    return IgnoreRule(pattern, negated, re.compile(_glob_to_regex(body, anchored=anchored)))


def _compile_mask(expr: str) -> re.Pattern[str]:
    try:
        return re.compile(expr)
    except re.error as exc:
        raise PrivacyConfigError(f"невалидное выражение маски {expr!r}: {exc}") from exc


@functools.lru_cache(maxsize=64)
def _build(
    content: str, extra_ignore: tuple[str, ...], extra_mask: tuple[str, ...]
) -> PrivacyPolicy:
    lines = content.splitlines()
    rules = tuple(r for r in map(_compile_rule, [*lines, *extra_ignore]) if r is not None)
    masks = [*_builtin_masks(), *(("custom", _compile_mask(e)) for e in extra_mask)]
    return PrivacyPolicy(rules, tuple(masks))


def load_policy(
    project_root: Path | None,
    *,
    extra_ignore: Sequence[str] = (),
    extra_mask: Sequence[str] = (),
) -> PrivacyPolicy:
    """Политика из `<root>/.cod-doc/llm-ignore` + `extra_*`. Нет корня/файла — без правил файла."""
    # Кэш ключуется содержимым файла, а не (mtime, size): перезапись тем же размером
    # в пределах гранулярности mtime иначе оставляла бы прежние правила.
    content = ""
    if project_root is not None:
        try:
            content = (Path(project_root) / IGNORE_FILE).read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            content = ""
    return _build(content, tuple(extra_ignore), tuple(extra_mask))


def _normalize_path(raw: str) -> str | None:
    """Путь от корня проекта в канонической форме; ``None`` — путь выходит за корень.

    Без нормализации `src//secrets/x`, `src/./secrets/x` и `a/../src/secrets/x` не
    совпадали бы с правилом `src/secrets/**`, хотя указывают на тот же файл.
    """
    path = raw.replace("\\", "/").strip()
    if not path or path.startswith("/"):
        return None if path.startswith("/") else path
    # Любой сегмент `..` — отказ, а не лексическое сворачивание: если `lib` — симлинк,
    # `lib/../x` на диске указывает не туда, куда `normpath`, и правило сверялось бы
    # не с тем файлом, который прочтут.
    if ".." in path.split("/"):
        return None
    norm = posixpath.normpath(path)
    return "" if norm == "." else norm


def _verdict(policy: PrivacyPolicy, target: str, *, is_doc: bool) -> bool:
    verdict = False
    for rule in policy.ignore:
        if rule.pattern.lstrip("!").startswith(_DOC_PREFIX) == is_doc and rule.regex.match(target):
            verdict = not rule.negated
    return verdict


def is_path_ignored(policy: PrivacyPolicy, path: str) -> bool:
    """То же для пути файла с диска. Это не ссылка: ``#`` и ``:`` — часть имени файла."""
    normalized = _normalize_path(path)
    return not normalized or _verdict(policy, normalized, is_doc=False)


def is_ignored(policy: PrivacyPolicy, ref: str) -> bool:
    """True, если источник закрыт для LLM. Последнее совпавшее правило побеждает."""
    ref = ref.strip()
    m = _KIND_RE.match(ref)
    # Вид сравнивается без учёта регистра: `Code:`/`DOC:` иначе проходили мимо правил.
    kind = m.group(1).lower() if m else ""
    if kind in ("doc", "document", "section"):
        # `section:KEY#anchor` (грамматика RFC 39) — часть документа: правила doc: к ней применяются.
        key = _normalize_path(ref[len(kind) + 1 :].split("#", 1)[0])
        if key is None:
            return True  # fail-closed: ключ выходит за пределы дерева
        target = _DOC_PREFIX + key
        is_doc = True
    elif kind in ("code", "design") or not kind:
        # `design:файл.pen#узел` — тоже файл репозитория.
        path = ref[len(kind) + 1 :] if kind else ref
        normalized = _normalize_path(path.split("#", 1)[0])
        if not normalized:
            return True  # fail-closed: вне корня проекта или пустой путь
        target, is_doc = normalized, False
    else:
        # Сущность БД (task:, adr:, …) — не файл, правилам llm-ignore не подлежит.
        # Незнакомый вид (опечатка `docs:`, новый вид) — fail-closed: закрыт.
        return kind not in _ENTITY_KINDS
    if is_doc:
        target = target[len(_DOC_PREFIX) :]
    return _verdict(policy, target, is_doc=is_doc)


# ── Маскировка ───────────────────────────────────────────────────────────────


def mask(policy: PrivacyPolicy, text: str, *, keep_lines: bool = False) -> MaskResult:
    """Текст под масками. ``keep_lines`` — секрет на несколько строк закрыт построчно:
    номера остальных строк не сдвигаются."""
    hits = 0

    def marker(kind: str, removed: str) -> str:
        # "x" — чтобы перевод строки в самом конце тоже считался.
        lines = len(f"{removed}x".splitlines()) if keep_lines else 1
        return "\n".join([f"{_MASKED_PREFIX}{kind}]"] * lines)

    for kind, rx in policy.mask:

        def repl(m: re.Match[str], kind: str = kind) -> str:
            nonlocal hits
            secret = m.groupdict().get("secret")
            if secret is None:
                hits += 1
                return marker(kind, m.group(0))
            if secret.startswith(_MASKED_PREFIX) or (
                kind == "assignment" and _PLACEHOLDER_RE.fullmatch(secret)
            ):
                return m.group(0)
            hits += 1
            start, end = m.span("secret")
            whole = m.group(0)
            off = m.start()
            return f"{whole[: start - off]}{marker(kind, secret)}{whole[end - off :]}"

        text = rx.sub(repl, text)
    return MaskResult(text, hits)


def masker(policy: PrivacyPolicy) -> Callable[[str], str]:
    """Маска для кода, который о политике не знает: ``context_get``, ``search``, индексатор."""
    return lambda text: mask(policy, text).text


def cut(policy: PrivacyPolicy, text: str, limit: int) -> str:
    """Начало текста для промпта. Маска — до обрезки: разрезанный секрет выражение не узнает.

    Текст, который входит целиком, не меняется: его замаскирует отправка.
    """
    return text if len(text) <= limit else mask(policy, text).text[:limit]


def cut_words(text: str, limit: int) -> str:
    """Начало текста без разорванного слова — для заголовков, которые режут до политики.

    Маска дальше по пути не узнает начало секрета, поэтому половина слова не остаётся.
    Слово длиннее ``_TORN_WORD_MAX`` — не секрет, а сплошной текст: оно режется как есть,
    иначе с ним пропало бы почти всё начало.
    """
    if len(text) <= limit or text[limit].isspace():
        return text[:limit]
    return re.sub(rf"\s\S{{0,{_TORN_WORD_MAX}}}\Z", "", text[:limit])


def count_masked(text: str) -> int:
    """Сколько мест в тексте закрыто маской, в том числе ещё до обрезки (``cut``)."""
    return text.count(_MASKED_PREFIX)


def _mask_any(policy: PrivacyPolicy, value: object) -> tuple[object, int]:
    if isinstance(value, str):
        res = mask(policy, value)
        return res.text, res.hits
    return value, 0


def guard_messages[M: Mapping[str, object]](
    policy: PrivacyPolicy, messages: Sequence[M]
) -> tuple[list[M], int]:
    """Копия сообщений чата с замаскированными content и tool_calls[].function.arguments."""
    out = [copy.deepcopy(dict(m)) for m in messages]
    total = 0
    for msg in out:
        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    part["text"], n = _mask_any(policy, part.get("text"))
                    total += n
        else:
            msg["content"], n = _mask_any(policy, content)
            total += n
        calls = msg.get("tool_calls")
        for call in calls if isinstance(calls, list) else ():
            fn = call.get("function") if isinstance(call, dict) else None
            if isinstance(fn, dict):
                fn["arguments"], n = _mask_any(policy, fn.get("arguments"))
                total += n
    # Ключи и формы сообщений не менялись — только строки внутри.
    return cast("list[M]", out), total
