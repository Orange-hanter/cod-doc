"""PER-006 (RFC 42 §4.1): нормализатор ролей — черновик файла сопоставления.

``draft`` только читает БД: истории и справочник ролей проекта. Решения принимает
чистая ``plan`` над списком ``(story_id, persona, narrative)``, справочником и
конфигом; ``render`` печатает черновик в YAML. Запись по файлу — ``--apply``
(PER-007).

Файл сопоставления (ключи в этом порядке)::

    personas:        # справочник, который --apply создаёт/досоздаёт: справочник БД,
      - {key: buyer, title: Закупщик, kind: human, aliases: [Товаровед]}
                     # поверх него personas: из --config (по key), затем предложенные роли
    qualifiers: {"РФ": market:ru, "-юрлицо": legal:entity}   # хвост/слово роли → тег
    flags: {"🇷🇺": market:ru}                                  # флаг в «[US-… · 🇷🇺]» → тег
    beneficiaries: {"монетизац": platform-team}              # маркер в «чтобы …» → адресат
    rows:            # строка на каждое разное user_story.persona, по числу историй
      "Закупщик / Управляющий":
        stories: [US-004, US-009]
        acted_by: [buyer]          # ключи справочника; значение большинства историй строки
        concerns: [venue-manager]
        tags: []                   # из qualifiers
        review: false              # эвристика угадывала или роль предложена заново
        rewrite: {US-006: "Система должна …"}          # правило системы, новый нарратив
        stories_override:          # отличия отдельной истории от строки:
          US-006: {acted_by: […], concerns: […]}       #   заменяют значения строки,
          US-015: {tags: [market:ru]}                   #   добавляются к тегам строки,
          US-007: {unresolved: правило без адресата}    #   история пропускается
      "Как Гость / персонал: QR-меню…":
        stories: [US-019]
        unresolved: нарратив — заголовок фичи          # строка пропускается целиком

``qualifiers``/``flags``/``beneficiaries``/``personas`` читаются из ``--config``
(тот же файл с прошлого прогона); раздела нет — берутся умолчания ниже. Черновик
всегда пересобирается: правки в ``rows`` не переносятся.

Сопоставление «Как X» с ролью (правило 4): слова имени роли по порядку сравниваются
со словами после «Как»; слово совпадает, если общий префикс не короче
``max(4, len - 2)`` букв, а короткое слово (≤ 4) — целиком. «управляющий» ловит
«управляющая», «Шеф» — «шеф», но «оператор» не ловит «операционный».
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, NamedTuple

import yaml
from sqlalchemy import select

from cod_doc.domain.entities import PersonaKind
from cod_doc.infra.models import UserStoryModel
from cod_doc.services.persona_lookup import all_for_project, fold

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sqlalchemy.orm import Session

DEFAULT_QUALIFIERS: Mapping[str, str] = {
    "РФ": "market:ru",
    "в РФ": "market:ru",
    "Таиланд": "market:th",
    "в Таиланде": "market:th",
    "TH": "market:th",
    "-юрлицо": "legal:entity",
    "-ИП на НПД/УСН": "legal:ip-npd-usn",
    "-самозанятый": "legal:self-employed",
    "-иностранец": "legal:foreigner",
}
DEFAULT_FLAGS: Mapping[str, str] = {"🇷🇺": "market:ru", "🇹🇭": "market:th"}
DEFAULT_BENEFICIARIES: Mapping[str, str] = {"монетизац": "platform-team", "пользовател": "user"}

FEATURE_TITLE = "нарратив — заголовок фичи"
NO_ADDRESSEE = "правило без адресата"
NO_ROLE = "роль не распознана"
_SYSTEM_WORD = "система"
_MIN_PREFIX = 4  # общий префикс слова не короче …
_MAX_ENDING = 2  # … и не короче слова без окончания

_SPLIT = re.compile(r"\s+/\s+")
_HEADER = re.compile(r"^\s*\[[^\]]*\]\s*")
_AS = re.compile(r"^\s*как\s+(.*)", re.IGNORECASE | re.DOTALL)
_FEATURE = re.compile(r"^\s*как\s+[^:,]+:", re.IGNORECASE)
_WANT = re.compile(r"я\s+хочу", re.IGNORECASE)
_SYSTEM_RULE = re.compile(
    r"^(\s*\[[^\]]*\]\s*)?как\s+(?:\*\*)?система(?:\*\*)?\s*,\s*я\s+хочу\s+", re.IGNORECASE
)
_MULTI = {"ж": "zh", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ю": "yu", "я": "ya"}
_TRANSLIT: dict[int, str | int | None] = {
    **str.maketrans("абвгдеёзийклмнопрстуфыэ", "abvgdeeziyklmnoprstufye", "ъь"),
    **{ord(c): latin for c, latin in _MULTI.items()},
}


class NormalizeError(ValueError):
    """Файл конфига не разобран: текст ошибки называет раздел."""


class StoryIn(NamedTuple):
    story_id: str
    persona: str
    narrative: str


@dataclass(frozen=True)
class CatalogEntry:
    key: str
    title: str
    kind: str = PersonaKind.HUMAN.value
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class NormalizeConfig:
    personas: tuple[CatalogEntry, ...] = ()
    qualifiers: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_QUALIFIERS))
    flags: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_FLAGS))
    beneficiaries: Mapping[str, str] = field(default_factory=lambda: dict(DEFAULT_BENEFICIARIES))


@dataclass(frozen=True)
class StoryPlan:
    """Итог для одной истории: значения строки с учётом ``stories_override``."""

    acted_by: tuple[str, ...] = ()
    concerns: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    rewrite: str | None = None
    unresolved: str | None = None
    review: bool = False


@dataclass(frozen=True)
class Draft:
    doc: dict[str, object]
    stories: dict[str, StoryPlan]
    summary: dict[str, int]


# --- конфиг -----------------------------------------------------------------


def _str_map(raw: object, section: str) -> dict[str, str]:
    if not isinstance(raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in raw.items()
    ):
        raise NormalizeError(f"{section}: ожидается словарь «строка: строка»")
    return dict(raw)


def _entry(raw: object) -> CatalogEntry:
    if not isinstance(raw, dict) or not isinstance(raw.get("key"), str):
        raise NormalizeError(f"personas: у записи нет key: {raw!r}")
    aliases = raw.get("aliases") or []
    if not isinstance(raw.get("title"), str) or not isinstance(aliases, list):
        raise NormalizeError(f"personas: {raw['key']}: нужны title (строка) и aliases (список)")
    kind = str(raw.get("kind") or PersonaKind.HUMAN.value)
    if kind not in {k.value for k in PersonaKind}:
        raise NormalizeError(f"personas: {raw['key']}: неизвестный kind {kind!r}")
    return CatalogEntry(raw["key"], raw["title"], kind, tuple(str(a) for a in aliases))


def load_config(text: str) -> NormalizeConfig:
    """Разделы ``personas``/``qualifiers``/``flags``/``beneficiaries`` файла сопоставления."""
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise NormalizeError(f"файл не разобран как YAML: {exc}") from None
    if not isinstance(data, dict):
        raise NormalizeError("файл сопоставления — словарь с разделами personas, qualifiers, …")
    base = NormalizeConfig()
    personas = data.get("personas") or []
    if not isinstance(personas, list):
        raise NormalizeError("personas: ожидается список")
    return NormalizeConfig(
        personas=tuple(_entry(p) for p in personas),
        qualifiers=_str_map(data.get("qualifiers", base.qualifiers), "qualifiers"),
        flags=_str_map(data.get("flags", base.flags), "flags"),
        beneficiaries=_str_map(data.get("beneficiaries", base.beneficiaries), "beneficiaries"),
    )


# --- эвристики ----------------------------------------------------------------


def _slug(text: str) -> str:
    out = text.casefold().translate(_TRANSLIT)
    return re.sub(r"[^a-z0-9]+", "-", out).strip("-")[:64].strip("-")


def _strip_qualifiers(part: str, qualifiers: Mapping[str, str]) -> tuple[str, list[str]]:
    """Снять квалификаторы (длинные первыми) в конце или отдельным словом → теги."""
    patterns = [
        (
            re.compile(
                (r"(?<!\w)" if q[0].isalnum() else "")
                + re.escape(q)
                + (r"(?!\w)" if q[-1].isalnum() else ""),
                re.IGNORECASE,
            ),
            tag,
        )
        for q, tag in sorted(qualifiers.items(), key=lambda kv: (-len(kv[0]), kv[0]))
        if q.strip()
    ]
    tags: list[str] = []
    found = True
    while found:
        found = False
        for pattern, tag in patterns:
            if m := pattern.search(part):
                part = part[: m.start()] + " " + part[m.end() :]
                tags.append(tag)
                found = True
                break
    return " ".join(part.split()).strip(" -"), tags


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def _word_ok(word: str, other: str) -> bool:
    need = min(len(word), max(_MIN_PREFIX, len(word) - _MAX_ENDING))
    return word[:need] == other[:need]


def _match_len(name: str, tail: Sequence[str]) -> int:
    """Сколько слов имени совпало с началом «Как …»; 0 — не совпало."""
    words = _words(name)
    if not words or len(words) > len(tail):
        return 0
    return len(words) if all(_word_ok(w, t) for w, t in zip(words, tail, strict=False)) else 0


def _unique(items: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(items))


class _Catalog:
    """Справочник для поиска по key/title/алиасу; недостающие роли предлагаются."""

    def __init__(self, entries: Sequence[CatalogEntry]) -> None:
        self.entries: dict[str, CatalogEntry] = {}
        self.proposed: set[str] = set()
        self.index: dict[str, CatalogEntry] = {}
        for entry in entries:
            self.entries[entry.key] = entry
        for entry in self.entries.values():
            for name in (entry.key, entry.title, *entry.aliases):
                self.index.setdefault(fold(name), entry)

    def lookup(self, part: str) -> CatalogEntry | None:
        if (hit := self.index.get(fold(part))) is not None:
            return hit
        system = fold(part) == _SYSTEM_WORD
        key = "system" if system else _slug(part)
        if not key:
            return None
        base, n = key, 2
        while key in self.entries:
            key, n = f"{base}-{n}", n + 1
        kind = PersonaKind.SYSTEM if system else PersonaKind.HUMAN
        entry = CatalogEntry(key, part[:1].upper() + part[1:], kind.value)
        self.entries[key] = entry
        self.index[fold(part)] = entry
        self.proposed.add(key)
        return entry


def _is_feature(text: str) -> bool:
    """«Как <роли>: <текст>» без «я хочу» — заголовок фичи, а не история."""
    body = _HEADER.sub("", text).replace("**", "")
    return bool(_FEATURE.match(body)) and not _WANT.search(body)


def _story(
    story: StoryIn,
    parts: Sequence[tuple[str, CatalogEntry]],
    row_tags: Sequence[str],
    catalog: _Catalog,
    cfg: NormalizeConfig,
) -> StoryPlan:
    header = m.group(0) if (m := _HEADER.match(story.narrative)) else ""
    body = story.narrative[len(header) :].replace("**", "")
    tags = _unique([t for flag, t in cfg.flags.items() if flag in header and t not in row_tags])
    if _is_feature(story.narrative):
        return StoryPlan(unresolved=FEATURE_TITLE)

    review = False
    best = 0
    if len(parts) > 1:
        tail = _words(m.group(1)) if (m := _AS.match(body)) else []
        scores = [max(_match_len(n, tail) for n in (t, e.title, *e.aliases)) for t, e in parts]
        best = max(scores)
    if best:
        actor = parts[scores.index(best)][1]
        acted, concerns = [actor.key], [e.key for _, e in parts if e.key != actor.key]
    else:
        review = len(parts) > 1
        acted, concerns = [e.key for _, e in parts], []

    rewrite = unresolved = None
    if any(catalog.entries[k].kind == PersonaKind.SYSTEM.value for k in acted):
        new = _SYSTEM_RULE.sub(lambda r: (r.group(1) or "") + "Система должна ", story.narrative)
        rewrite = new if new != story.narrative else None
        reason = story.narrative.casefold().partition("чтобы")[2]
        concerns += [k for mk, k in cfg.beneficiaries.items() if fold(mk) in reason]
        concerns = [k for k in concerns if k not in acted]
        unknown = [k for k in concerns if k not in catalog.entries]
        if not concerns:
            unresolved = NO_ADDRESSEE
        elif unknown:
            unresolved = f"адресата нет в справочнике: {', '.join(unknown)}"
    return StoryPlan(_unique(acted), _unique(concerns), tags, rewrite, unresolved, review=review)


def _row(
    persona: str, stories: Sequence[StoryIn], catalog: _Catalog, cfg: NormalizeConfig
) -> tuple[dict[str, object], dict[str, StoryPlan]]:
    ids = [s.story_id for s in stories]
    if _is_feature(persona) or all(_is_feature(s.narrative) for s in stories):
        return {"stories": ids, "unresolved": FEATURE_TITLE}, {
            s.story_id: StoryPlan(unresolved=FEATURE_TITLE) for s in stories
        }
    parts: list[tuple[str, CatalogEntry]] = []
    row_tags: list[str] = []
    for raw in _SPLIT.split(persona.strip()):
        name, found = _strip_qualifiers(raw, cfg.qualifiers)
        row_tags += found
        if name and (entry := catalog.lookup(name)) is not None:
            parts.append((name, entry))
    row_tags = sorted(set(row_tags))
    plans = {s.story_id: _story(s, parts, row_tags, catalog, cfg) for s in stories} if parts else {}
    voted = Counter((p.acted_by, p.concerns) for p in plans.values() if p.acted_by)
    if not voted:
        reason = next((p.unresolved for p in plans.values() if p.unresolved), NO_ROLE)
        return {"stories": ids, "unresolved": reason}, {
            sid: StoryPlan(unresolved=reason) for sid in ids
        }
    acted, concerns = voted.most_common(1)[0][0]
    review = any(p.review for p in plans.values()) or any(
        e.key in catalog.proposed for _, e in parts
    )
    row: dict[str, object] = {
        "stories": ids,
        "acted_by": list(acted),
        "concerns": list(concerns),
        "tags": row_tags,
        "review": review,
    }
    if rewrite := {sid: p.rewrite for sid, p in plans.items() if p.rewrite}:
        row["rewrite"] = rewrite
    overrides: dict[str, dict[str, object]] = {}
    for sid, p in plans.items():
        o: dict[str, object] = {}
        if p.acted_by and (p.acted_by, p.concerns) != (acted, concerns):
            o.update(acted_by=list(p.acted_by), concerns=list(p.concerns))
        if p.tags:
            o["tags"] = list(p.tags)
        if p.unresolved:
            o["unresolved"] = p.unresolved
        if o:
            overrides[sid] = o
    if overrides:
        row["stories_override"] = overrides
    return row, {sid: replace(p, tags=(*row_tags, *p.tags)) for sid, p in plans.items()}


# --- черновик -----------------------------------------------------------------


def plan(
    stories: Sequence[StoryIn], catalog: Sequence[CatalogEntry], cfg: NormalizeConfig
) -> Draft:
    """Черновик без IO; ``catalog`` — справочник БД, ``cfg.personas`` поверх него по key."""
    merged = {e.key: e for e in catalog} | {e.key: e for e in cfg.personas}
    book = _Catalog(list(merged.values()))
    groups: dict[str, list[StoryIn]] = {}
    for story in sorted(stories, key=lambda s: s.story_id):
        groups.setdefault(story.persona.strip(), []).append(story)
    rows: dict[str, object] = {}
    plans: dict[str, StoryPlan] = {}
    for persona, group in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        rows[persona], row_plans = _row(persona, group, book, cfg)
        plans |= row_plans
    doc: dict[str, object] = {
        "personas": [
            {"key": e.key, "title": e.title, "kind": e.kind, "aliases": list(e.aliases)}
            for e in book.entries.values()
        ],
        "qualifiers": dict(cfg.qualifiers),
        "flags": dict(cfg.flags),
        "beneficiaries": dict(cfg.beneficiaries),
        "rows": rows,
    }
    summary = {
        "rows": len(rows),
        "stories": len(plans),
        "review": sum(1 for r in rows.values() if isinstance(r, dict) and r.get("review")),
        "unresolved": sum(1 for p in plans.values() if p.unresolved),
    }
    return Draft(doc, plans, summary)


def draft(session: Session, project_id: int, config: NormalizeConfig | None = None) -> Draft:
    """Черновик по историям и справочнику проекта; БД не меняется."""
    stories = [
        StoryIn(*row)
        for row in session.execute(
            select(UserStoryModel.story_id, UserStoryModel.persona, UserStoryModel.narrative).where(
                UserStoryModel.project_id == project_id
            )
        )
    ]
    catalog = [
        CatalogEntry(p.key, p.title, p.kind, tuple(p.aliases))
        for p in sorted(all_for_project(session, project_id), key=lambda p: p.key)
    ]
    return plan(stories, catalog, config or NormalizeConfig())


def render(result: Draft) -> str:
    return yaml.safe_dump(
        result.doc, allow_unicode=True, sort_keys=False, default_flow_style=None, width=4096
    )
