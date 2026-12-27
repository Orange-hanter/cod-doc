"""Релизы проекта: что и когда выкатили (RFC 43 §8.5, COR-054).

Релиз — факт выкатки, а не план: даты в будущем и планового срока у него нет.
Адрес — ``release:<version>``; состав — рёбра ``ships`` к историям и задачам в
общем графе (``relation_service``), поэтому он виден и со стороны задачи.

Данные приходят извне (``release_record``): на сервере, где живёт БД, нет
репозитория, и сам он теги не читает. Повторная запись той же версии обновляет
её — выкатку можно записывать из скрипта сколько угодно раз.

Caller owns the transaction. Подтверждение доставки историй — COR-039.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, TypedDict
from urllib.parse import urlsplit

from sqlalchemy import select

from cod_doc.domain.entities import EntityKind
from cod_doc.domain.relations import EntityRef, RefKind, RefSyntaxError, parse_ref
from cod_doc.infra.models import RelationModel, ReleaseModel
from cod_doc.services import activity_service, entity_events, relation_service
from cod_doc.services.entity_ref import describe, resolve_many

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

__all__ = [
    "ReleaseError",
    "ReleaseNotFoundError",
    "ReleasePayload",
    "delete",
    "list_for_project",
    "record",
]

_SHIPS: Final = "ships"
_SCOPE: Final = RefKind.RELEASE.value
_VERSION: Final = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}")
_URL: Final = re.compile(r"https?://\S+")
_CONTENT_KINDS: Final = (RefKind.TASK, RefKind.STORY)
#: Часы машины, что записывает релиз, могут спешить.
_CLOCK_SKEW: Final = timedelta(minutes=5)


def _is_url(value: str) -> bool:
    if not _URL.fullmatch(value):
        return False
    try:
        return bool(urlsplit(value).hostname)
    except ValueError:  # `http://[` — страница потом не разберёт
        return False


class ReleaseError(ValueError):
    """Запись релиза отвергнута: версия, дата, адрес или состав."""


class ReleaseNotFoundError(LookupError):
    pass


class ReleasePayload(TypedDict):
    version: str
    released_at: str
    summary: str | None
    url: str | None
    #: Состав: ``story:US-001``, ``task:COR-013``.
    ships: list[str]


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _find(session: Session, project_id: ProjectId, version: str) -> ReleaseModel | None:
    """``1.12.0`` и ``v1.12.0`` — один релиз: тег пишут и так, и так."""
    bare = version[1:] if re.match(r"[vV]\d", version) else version
    return session.scalars(
        select(ReleaseModel).where(
            ReleaseModel.project_id == project_id,
            ReleaseModel.version.in_([bare, f"v{bare}", f"V{bare}"]),
        )
    ).first()


def _contents(
    session: Session, project_id: ProjectId, raws: Iterable[str]
) -> dict[EntityRef, None]:
    """Состав в порядке ввода; ``COR-013`` без вида ищется среди задач и историй."""
    wanted: dict[str, list[EntityRef]] = {}
    problems: list[str] = []
    for raw in raws:
        if ":" not in raw:
            wanted[raw] = [EntityRef(kind, raw) for kind in _CONTENT_KINDS]
            continue
        try:
            ref = parse_ref(raw)
        except RefSyntaxError as exc:
            problems.append(str(exc))
            continue
        if ref.kind in _CONTENT_KINDS:
            wanted[raw] = [ref]
        else:
            problems.append(f"{raw}: в релиз входят истории и задачи")
    hits = resolve_many(session, project_id, [ref for refs in wanted.values() for ref in refs])
    out: dict[EntityRef, None] = {}
    for raw, refs in wanted.items():
        found = [ref for ref in refs if ref in hits]
        if found:
            out.update(dict.fromkeys(found))
        else:
            problems.append(f"{raw}: такой истории или задачи нет")
    if problems:
        raise ReleaseError("состав релиза: " + "; ".join(problems))
    return out


def _ships(
    session: Session, project_id: ProjectId, uids: Sequence[str]
) -> dict[str, list[EntityRef]]:
    """uid релиза → его состав по ключу."""
    rows = session.execute(
        select(RelationModel.from_uid, RelationModel.to_kind, RelationModel.to_uid).where(
            RelationModel.project_id == project_id,
            RelationModel.type == _SHIPS,
            RelationModel.from_uid.in_(uids),
            RelationModel.to_uid.is_not(None),
        )
    ).all()
    ends = {(RefKind(kind), uid) for _from, kind, uid in rows if uid is not None}
    known = describe(session, project_id, ends)
    out: dict[str, list[EntityRef]] = {}
    for from_uid, _kind, uid in rows:
        hit = known.get(uid) if uid is not None else None
        if hit is not None:
            out.setdefault(from_uid, []).append(EntityRef(hit.kind, hit.key))
    for refs in out.values():
        refs.sort(key=lambda ref: (ref.kind.value, ref.key))
    return out


def _payload(release: ReleaseModel, ships: Iterable[EntityRef]) -> ReleasePayload:
    return {
        "version": release.version,
        "released_at": _utc(release.released_at).isoformat(),
        "summary": release.summary,
        "url": release.url,
        "ships": [str(ref) for ref in ships],
    }


def _log(
    session: Session, release: ReleaseModel, op: str, author: str, changes: Mapping[str, object]
) -> None:
    payload = {"version": release.version, **changes}
    activity_service.write_revision_and_emit_event(
        session,
        project_id=release.project_id,
        entity_kind=EntityKind.RELEASE,
        entity_id=release.row_id,
        author=author,
        diff=json.dumps({"op": op, **payload}, ensure_ascii=False),
        reason=f"release.{op}",
        activity_kind=f"release.{op}",
        activity_scope_kind=_SCOPE,
        activity_scope_id=release.version,
        activity_payload=payload,
        activity_summary=f"Release {release.version} {op}",
    )


def list_for_project(
    session: Session, project_id: ProjectId, *, limit: int | None = None
) -> list[ReleasePayload]:
    """Релизы от последнего к первому, с составом."""
    releases = session.scalars(
        select(ReleaseModel)
        .where(ReleaseModel.project_id == project_id)
        .order_by(ReleaseModel.released_at.desc(), ReleaseModel.row_id.desc())
        .limit(limit)
    ).all()
    ships = _ships(session, project_id, [r.uid for r in releases if r.uid])
    return [_payload(r, ships.get(r.uid or "", [])) for r in releases]


def record(
    session: Session,
    *,
    project_id: ProjectId,
    version: str,
    released_at: datetime,
    summary: str | None = None,
    url: str | None = None,
    ships: Iterable[str] | None = None,
    author: str,
    now: datetime | None = None,
) -> ReleasePayload:
    """Записать выкатку версии; та же версия — обновить.

    ``None`` у ``summary``, ``url`` и ``ships`` — не трогать, пустая строка и
    пустой список — стереть. ``ships`` задаёт состав целиком. Запись без
    изменений не оставляет ни ревизии, ни события.
    """
    if not _VERSION.fullmatch(version):
        raise ReleaseError(f"версия {version!r}: 1–64 символа [A-Za-z0-9.+_-], например v1.12.0")
    at = _utc(released_at)
    if at > (now or datetime.now(UTC)) + _CLOCK_SKEW:
        raise ReleaseError(f"дата выкатки {at.isoformat()} в будущем: релиз — то, что уже выкатили")
    if url and not _is_url(url):
        raise ReleaseError(f"url {url!r}: нужен http(s)://… без пробелов")
    wanted = None if ships is None else _contents(session, project_id, ships)

    fields: dict[str, object] = {"released_at": at}
    fields |= {
        name: value.strip() or None
        for name, value in (("summary", summary), ("url", url))
        if value is not None
    }
    release = _find(session, project_id, version)
    if release is None:
        release = ReleaseModel(project_id=project_id, version=version, **fields)
        session.add(release)
        session.flush()
        _log(session, release, "recorded", author, _json(fields))
    else:
        current = {"summary": release.summary, "url": release.url}
        changes = {k: v for k, v in fields.items() if k != "released_at" and current[k] != v}
        if _utc(release.released_at) != at:
            changes["released_at"] = at
        if changes:
            for name, value in changes.items():
                setattr(release, name, value)
            release.last_updated = datetime.now(UTC)
            session.flush()
            _log(session, release, "updated", author, _json(changes))
    assert release.uid is not None
    have = _ships(session, project_id, [release.uid]).get(release.uid, [])
    if wanted is not None:
        _set_ships(session, release, have, wanted, author)
        have = sorted(wanted, key=lambda ref: (ref.kind.value, ref.key))
    return _payload(release, have)


def _json(fields: Mapping[str, object]) -> dict[str, object]:
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in fields.items()}


def _set_ships(
    session: Session,
    release: ReleaseModel,
    have: Iterable[EntityRef],
    wanted: Mapping[EntityRef, None],
    author: str,
) -> None:
    """Каждое ребро пишет ревизию релиза и событие — это делает ``relation_service``."""
    me = f"{_SCOPE}:{release.version}"
    old = set(have)
    for ref in old - wanted.keys():
        relation_service.unrelate(
            session,
            project_id=release.project_id,
            from_ref=me,
            type=_SHIPS,
            to_ref=str(ref),
            author=author,
        )
    for ref in wanted:
        if ref not in old:
            relation_service.relate(
                session,
                project_id=release.project_id,
                from_ref=me,
                type=_SHIPS,
                to_ref=str(ref),
                author=author,
            )


def delete(session: Session, *, project_id: ProjectId, version: str, author: str) -> None:
    """Удалить ошибочную запись вместе с её составом; истории и задачи остаются."""
    release = _find(session, project_id, version)
    if release is None:
        raise ReleaseNotFoundError(f"релиз {version!r} не найден")
    entity_events.publish_deleted(
        session, project_id, RefKind.RELEASE, release.uid, key=release.version, author=author
    )
    _log(
        session, release, "deleted", author, {"released_at": _utc(release.released_at).isoformat()}
    )
    session.delete(release)
    session.flush()
