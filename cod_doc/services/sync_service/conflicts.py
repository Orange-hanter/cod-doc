"""Конфликты слияния: открыть, перечислить, разрешить (RFC 29 §3.7, §10.6; CLO-017).

Конфликт — строка ``sync_conflict`` (local, не уезжает), а не маркеры в
тексте. Открывает его слияние (``merge``) в транзакции применения чужого
changeset'а: в БД остаётся «наше», «их» лежит в конфликте. Значения хранятся
каноническим JSON в форме changeset'а (§10.4): FK — uid конца, время — строка
§10.4, так что круг ``open → list → resolve`` не теряет типов.

**Разрешение — обычная запись** (§3.7, ADO-040), одной транзакцией:

1. значение (``ours``, ``theirs`` или свой текст) ложится в сущность через
   ORM — захват ``sync_capture`` пишет новую операцию с новым штампом HLC, и
   она уезжает следующим push'ем. Если значение уже в БД (обычно «наше»),
   ORM изменения не увидит, и операция пишется явно ``sync_capture.record``:
   штамп «нашей» правки мог проиграть LWW на других репликах, а свежий —
   больше любого увиденного;
2. ревизия сущности — если у таблицы есть ``EntityKind`` (адрес ревизии —
   пара ``(entity_kind, entity_id)``); у остальных authored-таблиц ревизий нет
   и сегодня, там только событие — как ``emit_for_write`` у прочих сервисов;
3. событие ``sync.conflict_resolved`` (§10.11): ``scope_kind`` — таблица
   сущности, ``payload = {conflict_uid, kind, take}``; свой текст в событие
   не кладётся, ``take = "custom"``;
4. отметка ``status = resolved``, ``resolved_by``, ``resolved_at``;
5. маркер разрешения (``markers.record``, CLO-045) — операция журнала с
   подписью конфликта: у реплик, где открыт конфликт той же подписи, он
   закрывается при pull (``resolved_by = sync:remote:<uid маркера>``).

**Коды** (§10.10). ``SYNC-302`` — конфликта нет в проекте или он уже
разрешён; ``SYNC-301`` — ``take`` не подходит к виду: свой текст — только у
``text``, у остальных видов — ``ours``/``theirs``. Проверки идут до первой
записи.

Конфликт на сущности, которую позже снёс чужой changeset (удаление
выигрывает, Q-008), разрешается без записи: значение класть некуда, событие
пишется, конфликт закрывается (CLO-027). Правка, о которой он был, — в снимке
``delete_edit`` той реплики, что сливала удаление со своим хвостом.

**Виды без поля** (``field`` пуст):

- ``delete_edit`` (CLO-022, ``tombstone``): ``theirs`` — снимок поддерева.
  ``--take theirs`` пересоздаёт его строки с исходными uid
  (``apply.restore_rows``) под захватом — каждая уезжает операцией, ревизия
  ложится на корень; строка снимка с пометкой ``partial`` (сущность родилась
  до журнала) — SYNC-301 до записи. ``--take ours`` оставляет удаление: писать
  нечего, только событие.
- ``key_merge`` (CLO-023, ``keys``): ``ours``/``theirs`` — ``{uid, fields}``
  обеих склеенных строк по разошедшимся телам; выбранные поля пишутся в
  выжившую строку.
- ``double_checkout`` (открывает цепочка ``status_merge``, CLO-020/044;
  разрешает CLO-031, Q-011): обе реплики взяли свободный замок. Держатель
  остаётся один. ``--take ours`` — замок, на котором стоит цепочка (он уже в
  БД на каждой реплике; операция пишется заново со свежим штампом),
  ``--take theirs`` — отвергнутый захват, операция ``theirs_op`` из журнала
  (оба поля, ``checked_out_by`` и ``checked_out_at``: в самом конфликте лежит
  только то поле, что его открыло). Реплика держателя — по операции,
  записавшей его ``checked_out_at``. Свой провизорный замок, если держатель
  не эта реплика, снимается, а аренда ``leases/checkout/<task_uid>`` после
  коммита переписывается на держателя (``checkout_lease.schedule_take_over``)
  — сеть вне транзакции.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, Literal, cast

from sqlalchemy import inspect, select

from cod_doc.domain.entities import EntityKind
from cod_doc.infra import sync_capture as cap
from cod_doc.infra import sync_registry as reg
from cod_doc.infra.hlc import Hlc, self_replica
from cod_doc.infra.models import ProjectModel, SyncConflictModel, SyncOpModel
from cod_doc.infra.models.sync import SYNC_CONFLICT_KINDS
from cod_doc.services import activity_service
from cod_doc.services.sync_service import (
    _conflict_rows,
    _local,
    apply,
    checkout_lease,
    markers,
    tombstone,
)
from cod_doc.services.sync_service._values import from_wire, to_wire
from cod_doc.services.sync_service.changeset import FieldValue, canonical_json, format_time
from cod_doc.services.sync_service.errors import (
    ConflictNotFoundError,
    ConflictResolveError,
)
from cod_doc.services.sync_service.merge import ConflictSpec

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy.orm import InstanceState, Session

    from cod_doc.domain.ids import ProjectId

__all__ = [
    "KINDS",
    "ConflictSpec",
    "list_conflicts",
    "open_conflict",
    "resolve_conflict",
]

KINDS: Final = frozenset(SYNC_CONFLICT_KINDS)
OPEN: Final = "open"
RESOLVED: Final = "resolved"
_STATUS_FILTERS: Final = frozenset({OPEN, RESOLVED, "all"})
_OURS: Final = "ours"
_THEIRS: Final = "theirs"
_CUSTOM: Final = "custom"
#: Виды, у которых разрешение — запись одного поля сущности.
FIELD_KINDS: Final = frozenset({"field", "text", "status"})
#: Виды, которые открывает проигрывание цепочки статуса (``status_merge``).
CHAIN_KINDS: Final = frozenset({"status", "double_checkout"})
#: Поля замка, которые переписывает разрешение ``double_checkout`` (CLO-031).
_LOCK_COLUMNS: Final = ("checked_out_by", "checked_out_at")
_ENTITY_KINDS: Final = {table: kind for kind, table in reg.ENTITY_KIND_TABLES.items()}
_UUID7: Final = 7
#: Сдвиг до 48 бит времени в начале uuid7: 128 − 48.
_UUID7_MS_SHIFT: Final = 80
_MS_PER_S: Final = 1000


def _encode(value: FieldValue) -> str:
    return canonical_json(value).decode("utf-8")


def _decode(raw: str | None) -> object:
    return None if raw is None else json.loads(raw)


#: Пространство имён uuid5 конфликтов склейки. Константа навсегда: от неё
#: зависит совпадение uid конфликта на репликах.
_KEY_MERGE_NS: Final = uuid.UUID("5b0c6f0e-5d8f-5a8e-9a43-1c2f0b7c9d21")


def _side_uid(value: FieldValue) -> str | None:
    uid = value.get("uid") if isinstance(value, dict) else None
    return uid if isinstance(uid, str) else None


def _conflict_uid(spec: ConflictSpec) -> str:
    """uid конфликта: uuid7, а у склейки ключа — uuid5 от (таблица, выживший, проигравший).

    Склейку одной пары может увидеть каждая реплика (строка уехала под обоими
    uid): uid конфликта у них совпадает, а повторное открытие на одной реплике
    не плодит строк.
    """
    if spec.kind == "key_merge":
        sides = {_side_uid(spec.ours), _side_uid(spec.theirs)} - {None, spec.entity_uid}
        if len(sides) == 1:
            (loser,) = sides
            name = f"{spec.entity_kind}\x00{spec.entity_uid}\x00{loser}"
            return str(uuid.uuid5(_KEY_MERGE_NS, name))
    return str(uuid.uuid7())


def _opened_hlc(session: Session, spec: ConflictSpec) -> str | None:
    """Старший штамп записей конфликта; без него у спеки — штамп чужой операции."""
    if spec.hlc is not None:
        return spec.hlc
    found = session.scalars(
        select(SyncOpModel.hlc).where(SyncOpModel.op_id == spec.theirs_op)
    ).first()
    return None if found is None else str(found)


def open_conflict(
    session: Session, project_id: ProjectId, spec: ConflictSpec, *, author: str
) -> str | None:
    """Записать открытый конфликт и событие ``sync.conflict_opened``; вернуть uid.

    ``None`` — подпись уже решена маркером разрешения новее записей конфликта
    (CLO-045): решение другой реплики пришло раньше, чем эта реплика сама
    свела те же записи.
    """
    signature = (spec.entity_kind, spec.entity_uid, spec.field, spec.kind)
    opened = _opened_hlc(session, spec)
    if markers.covered(session, project_id, signature, opened):
        return None
    if spec.kind in CHAIN_KINDS:
        # Конфликт цепочки статуса — один на подпись: проигрывание повторяется
        # при каждой чужой записи поля и описывает последний отказ (CLO-044).
        for row in _conflict_rows.open_rows(session, project_id, signature):
            row.ours, row.theirs = _encode(spec.ours), _encode(spec.theirs)
            row.base, row.theirs_op = _encode(spec.base), spec.theirs_op
            row.opened_hlc = max(filter(None, (row.opened_hlc, opened)), default=None)
            session.flush()
            return row.uid
    uid = _conflict_uid(spec)
    if session.get(SyncConflictModel, uid) is not None:
        return uid
    session.add(
        SyncConflictModel(
            uid=uid,
            project_id=project_id,
            entity_kind=spec.entity_kind,
            entity_uid=spec.entity_uid,
            field=spec.field,
            kind=spec.kind,
            ours=_encode(spec.ours),
            theirs=_encode(spec.theirs),
            base=_encode(spec.base),
            theirs_op=spec.theirs_op,
            status=OPEN,
            opened_hlc=opened,
        )
    )
    session.flush()
    activity_service.emit_for_write(
        session,
        project_id,
        "sync.conflict_opened",
        author,
        scope_kind=spec.entity_kind,
        scope_id=spec.entity_uid,
        payload={"conflict_uid": uid, "kind": spec.kind},
        summary=f"конфликт {spec.kind}: {spec.entity_kind} {spec.entity_uid} {spec.field or ''}",
    )
    return uid


def _created(uid: str) -> str | None:
    """Момент открытия из uid (uuid7 несёт миллисекунды Unix, RFC 9562).

    ``None`` — uid не uuid7 или его время не представимо (48 бит миллисекунд
    дотягиваются до 10889 года, ``datetime`` — до 9999): кривая строка не роняет
    ``list_conflicts``.
    """
    try:
        parsed = uuid.UUID(uid)
    except ValueError:
        return None
    if parsed.version != _UUID7:
        return None
    seconds = (parsed.int >> _UUID7_MS_SHIFT) / _MS_PER_S
    try:
        return datetime.fromtimestamp(seconds, UTC).isoformat()
    except ValueError, OverflowError, OSError:
        return None


def _as_dict(row: SyncConflictModel) -> dict[str, object]:
    return {
        "uid": row.uid,
        "created": _created(row.uid),
        "entity_kind": row.entity_kind,
        "entity_uid": row.entity_uid,
        "field": row.field,
        "kind": row.kind,
        "ours": _decode(row.ours),
        "theirs": _decode(row.theirs),
        "base": _decode(row.base),
        "theirs_op": row.theirs_op,
        "status": row.status,
        "resolved_by": row.resolved_by,
        "resolved_at": None if row.resolved_at is None else row.resolved_at.isoformat(),
    }


def list_conflicts(
    session: Session, project_id: ProjectId, *, status: str = OPEN
) -> list[dict[str, object]]:
    """Конфликты проекта по ``status`` (``open`` | ``resolved`` | ``all``), старые раньше.

    uid — uuid7, поэтому порядок по uid — порядок открытия.
    """
    if status not in _STATUS_FILTERS:
        msg = f"status {status!r} не из {sorted(_STATUS_FILTERS)}"
        raise ValueError(msg)
    stmt = select(SyncConflictModel).where(SyncConflictModel.project_id == project_id)
    if status != "all":
        stmt = stmt.where(SyncConflictModel.status == status)
    return [_as_dict(row) for row in session.scalars(stmt.order_by(SyncConflictModel.uid))]


def count_open(session: Session, project_id: ProjectId) -> int:
    """Число открытых конфликтов проекта (``sync status``)."""
    return len(
        session.scalars(
            select(SyncConflictModel.uid).where(
                SyncConflictModel.project_id == project_id, SyncConflictModel.status == OPEN
            )
        ).all()
    )


def _open_row(session: Session, project_id: ProjectId, conflict_uid: str) -> SyncConflictModel:
    row = session.get(SyncConflictModel, conflict_uid)
    if row is None or row.project_id != project_id:
        msg = f"конфликта {conflict_uid} в проекте нет"
        raise ConflictNotFoundError(msg)
    if row.status != OPEN:
        msg = f"конфликт {conflict_uid} уже разрешён ({row.resolved_by})"
        raise ConflictNotFoundError(msg)
    return row


def _chosen(row: SyncConflictModel, take: str) -> tuple[object, str]:
    """(значение, метка take) или SYNC-301 — до первой записи."""
    if take in (_OURS, _THEIRS):
        return _decode(row.ours if take == _OURS else row.theirs), take
    if row.kind != "text":
        msg = f"конфликт {row.kind}: take — ours или theirs, свой текст только у text"
        raise ConflictResolveError(msg)
    return take, _CUSTOM


def _project(session: Session, project_id: ProjectId) -> _local.ProjectRef:
    proj = session.get_one(ProjectModel, project_id)
    return _local.ProjectRef(row_id=proj.row_id, uid=str(proj.uid), slug=proj.slug)


def _target(
    session: Session, project: _local.ProjectRef, row: SyncConflictModel
) -> tuple[object, cap.TableInfo]:
    target = apply.entity_by_uid(session, project, row.entity_kind, row.entity_uid)
    if target is None:
        msg = f"конфликт {row.uid}: {row.entity_kind} {row.entity_uid} в проекте больше нет"
        raise ConflictNotFoundError(msg)
    return target


def _write_fields(
    session: Session,
    project: _local.ProjectRef,
    row: SyncConflictModel,
    values: Mapping[str, object],
    author: str,
) -> tuple[int, dict[str, object]]:
    """Записать поля сущности через ORM; вернуть (row_id, прежние значения)."""
    obj, info = _target(session, project, row)
    for column in values:
        if column not in info.shipped:
            msg = f"конфликт {row.uid}: колонка {row.entity_kind}.{column} не уезжает"
            raise ConflictResolveError(msg)
    previous = {column: getattr(obj, info.attr(column)) for column in values}
    orm = apply.orm_values(session, project, info, values, obj)
    unchanged: dict[str, object] = {}
    for column, value in orm.items():
        attr = info.attr(column)
        setattr(obj, attr, value)
        state = cast("InstanceState[object]", inspect(obj))
        if not state.attrs[attr].history.has_changes():
            unchanged[column] = values[column]
    session.flush()
    if unchanged:
        # Значение уже в БД: ORM операции не даст, а её штамп нужен свежий.
        wire = to_wire(row.entity_kind, unchanged)
        # uid живой строки, а не конфликта: тот мог стать алиасом склейки (CLO-023),
        # а алиас знает только эта реплика.
        live = getattr(obj, info.attr("uid"), None) if info.has_uid else None
        cap.record(
            session,
            project_id=project.row_id,
            table=row.entity_kind,
            entity_uid=str(live) if live is not None else row.entity_uid,
            kind="upsert",
            fields=wire,
            base=wire,
            author=author,
        )
    return int(getattr(obj, "row_id")), previous  # noqa: B009


def _resolve_delete_edit(
    session: Session, project: _local.ProjectRef, row: SyncConflictModel, take: str
) -> tuple[int | None, dict[str, object]]:
    """``theirs`` — восстановить поддерево из снимка с исходными uid; ``ours`` — удаление
    остаётся, писать нечего (CLO-022)."""
    if take == _OURS:
        return None, {"op": "sync.resolve", "take": take, "restored": 0}
    rows = tombstone.rows_of(_decode(row.theirs))
    partial = [f"{r['table']} {r.get('uid')}" for r in rows if r.get("partial")]
    if partial:
        msg = (
            f"конфликт {row.uid}: строки {partial} родились до журнала, снимок неполон — "
            "восстановить их нечем"
        )
        raise ConflictResolveError(msg)
    created = apply.restore_rows(session, project, rows)
    target = apply.entity_by_uid(session, project, row.entity_kind, row.entity_uid)
    entity_id = None if target is None else int(getattr(target[0], "row_id"))  # noqa: B009
    return entity_id, {"op": "sync.resolve", "take": take, "restored": len(created)}


def _resolve_key_merge(
    session: Session, project: _local.ProjectRef, row: SyncConflictModel, take: str, author: str
) -> tuple[int, dict[str, object]]:
    """Тела склеенной сущности (CLO-023): поля выбранной стороны — в выжившую строку."""
    side = _decode(row.ours if take == _OURS else row.theirs)
    fields = side.get("fields") if isinstance(side, dict) else None
    if not isinstance(fields, dict):
        msg = f"конфликт {row.uid}: у стороны {take} нет полей"
        raise ConflictResolveError(msg)
    entity_id, previous = _write_fields(session, project, row, fields, author)
    diff: dict[str, object] = {
        "op": "sync.resolve",
        "take": take,
        "fields": sorted(fields),
        "old": {k: _jsonable(v) for k, v in previous.items()},
        "new": fields,
    }
    return entity_id, diff


def _lock_ops(session: Session, table: str, entity_uid: str) -> list[SyncOpModel]:
    return list(
        session.scalars(
            select(SyncOpModel)
            .where(SyncOpModel.entity_kind == table, SyncOpModel.entity_uid == entity_uid)
            .order_by(SyncOpModel.hlc, SyncOpModel.op_id)
        )
    )


def _writer_replica(
    session: Session, project: _local.ProjectRef, row: SyncConflictModel, at: FieldValue
) -> str:
    """Реплика, чья операция записала замок с ``checked_out_at = at``; нет такой — своя.

    Своя — для замка, взятого до журнала: его операции нет нигде, а значит, и
    другой реплики, которая могла бы его держать.
    """
    for op_row in _lock_ops(session, row.entity_kind, row.entity_uid):
        if _local.op_of(op_row).fields.get("checked_out_at") == at and at is not None:
            return op_row.replica_uid
    return self_replica(session, project.row_id)


def _lock_wire(obj: object, info: cap.TableInfo) -> dict[str, FieldValue]:
    """Замок строки в форме changeset'а (§10.4): время — строка UTC, как у операций."""
    out: dict[str, FieldValue] = {}
    for column in _LOCK_COLUMNS:
        value = getattr(obj, info.attr(column))
        out[column] = format_time(value) if isinstance(value, datetime) else value
    return out


def _theirs_lock(
    session: Session, row: SyncConflictModel, ours: Mapping[str, FieldValue]
) -> tuple[dict[str, FieldValue], str]:
    """Отвергнутый захват из операции ``theirs_op`` журнала → (поля на проводе, реплика)."""
    found = _local.journal_ops(session, [row.theirs_op]).get(row.theirs_op)
    if found is None:
        msg = f"конфликт {row.uid}: операции {row.theirs_op} в журнале нет — чужой замок не взять"
        raise ConflictResolveError(msg)
    op, _changeset = found
    lock = {column: op.fields.get(column, ours[column]) for column in _LOCK_COLUMNS}
    return lock, Hlc.parse(op.hlc).replica_uid


def _resolve_double_checkout(
    session: Session, project: _local.ProjectRef, row: SyncConflictModel, take: str, author: str
) -> tuple[int, dict[str, object]]:
    """Двойной захват (Q-011): держатель один — цепочки или отвергнутый; аренда — на него."""
    obj, info = _target(session, project, row)
    ours = _lock_wire(obj, info)
    if take == _OURS:
        values = ours
        replica = _writer_replica(session, project, row, ours["checked_out_at"])
    else:
        values, replica = _theirs_lock(session, row, ours)
    entity_id, previous = _write_fields(session, project, row, values, author)
    task_uid = str(getattr(obj, info.attr("uid")))
    agent = values["checked_out_by"]
    acquired = from_wire(row.entity_kind, "checked_out_at", values["checked_out_at"])
    if replica != self_replica(session, project.row_id):
        checkout_lease.unmark(session, project.row_id, task_uid)
    if isinstance(agent, str) and isinstance(acquired, datetime):
        holder = checkout_lease.Holder(
            task_id=str(getattr(obj, "task_id")),  # noqa: B009
            agent=agent,
            replica=replica,
            acquired_at=acquired,
        )
        checkout_lease.schedule_take_over(session, project.row_id, task_uid, holder)
    else:  # замка к разрешению уже нет — своей аренды тоже быть не должно
        checkout_lease.schedule_release(session, project.row_id, task_uid, agent=None)
    diff: dict[str, object] = {
        "op": "sync.resolve",
        "take": take,
        "fields": list(_LOCK_COLUMNS),
        "old": {k: _jsonable(v) for k, v in previous.items()},
        "new": dict(values),
        "replica": replica,
    }
    return entity_id, diff


def _journal_knows(session: Session, project_id: ProjectId, table: str, uid: str) -> bool:
    found = session.scalars(
        select(SyncOpModel.op_id).where(
            SyncOpModel.project_id == project_id,
            SyncOpModel.entity_kind == table,
            SyncOpModel.entity_uid == uid,
        )
    ).first()
    return found is not None


def _share(
    session: Session, project: _local.ProjectRef, row: SyncConflictModel, author: str
) -> str | None:
    """Маркер разрешения в хвост (CLO-045); ``None`` — подпись выпускать нельзя.

    Маркер несёт только подпись, но и её не выпускает реплика, у которой
    сущность local (restricted и т. п.) или поле придержано; удалённую
    сущность — только если её uid уже ходил в журнале.
    """
    target = apply.entity_by_uid(session, project, row.entity_kind, row.entity_uid)
    if target is not None:
        obj, info = target
        try:
            allowed = cap.shipped_fields(session, row.entity_kind, apply._row_of(info, obj))
        except cap.SyncCaptureError:
            return None
        if allowed is None or (row.field is not None and row.field not in allowed):
            return None
    elif not _journal_knows(session, project.row_id, row.entity_kind, row.entity_uid):
        return None
    return markers.record(session, project.row_id, _conflict_rows.signature_of(row), author=author)


def resolve_conflict(
    session: Session,
    project_id: ProjectId,
    conflict_uid: str,
    *,
    take: Literal["ours", "theirs"] | str,
    author: str,
    reason: str | None = None,
) -> dict[str, object]:
    """Разрешить открытый конфликт: значение, операция, ревизия, событие — одна транзакция.

    Возвращает конфликт после разрешения, ``revision_id`` записанной ревизии
    (``None`` у таблиц без ``EntityKind``) и ``marker`` — uid маркера
    разрешения, который уедет следующим push'ем и закроет конфликт той же
    подписи на других репликах (CLO-045; ``None`` — подпись local) — ответ
    ``sync_resolve`` (§10.7).
    """
    row = _open_row(session, project_id, conflict_uid)
    value, label = _chosen(row, take)
    project = _project(session, project_id)
    cap.set_author(session, author)
    entity_id: int | None
    diff: dict[str, object]
    if (
        row.kind != "delete_edit"
        and apply.entity_by_uid(session, project, row.entity_kind, row.entity_uid) is None
    ):
        # Сущность снёс более поздний changeset (удаление выигрывает, Q-008):
        # писать некуда, но конфликт закрывается — иначе он висел бы вечно.
        entity_id = None
        diff = {"op": "sync.resolve", "take": label, "entity": "deleted"}
        summary = f"конфликт {row.kind} {row.entity_kind} {row.entity_uid}: сущности нет"
    elif row.kind == "delete_edit":
        entity_id, diff = _resolve_delete_edit(session, project, row, label)
        summary = f"конфликт {row.kind} {row.entity_kind} {row.entity_uid}: {label}"
    elif row.kind == "key_merge":
        entity_id, diff = _resolve_key_merge(session, project, row, label, author)
        summary = f"конфликт {row.kind} {row.entity_kind} {row.entity_uid}: {label}"
    elif row.kind == "double_checkout":
        entity_id, diff = _resolve_double_checkout(session, project, row, label, author)
        summary = f"конфликт {row.kind} {row.entity_kind} {row.entity_uid}: {label}"
    else:
        column = cast("str", row.field)
        entity_id, previous = _write_fields(session, project, row, {column: value}, author)
        diff = {
            "op": "sync.resolve",
            "field": row.field,
            "take": label,
            "old": _jsonable(previous[column]),
            "new": _jsonable(value),
        }
        summary = f"конфликт {row.kind} {row.entity_kind}.{row.field}: {label}"
    payload: dict[str, object] = {"conflict_uid": row.uid, "kind": row.kind, "take": label}
    entity_kind = _ENTITY_KINDS.get(row.entity_kind)
    revision_id: str | None = None
    if entity_kind is not None and entity_id is not None:
        revision, _event = activity_service.write_revision_and_emit_event(
            session,
            project_id=project_id,
            entity_kind=EntityKind(entity_kind),
            entity_id=entity_id,
            author=author,
            diff=json.dumps(diff, ensure_ascii=False, default=str),
            reason=reason or f"sync resolve --take {label}",
            activity_kind="sync.conflict_resolved",
            activity_scope_kind=row.entity_kind,
            activity_scope_id=row.entity_uid,
            activity_payload=payload,
            activity_summary=summary,
        )
        revision_id = revision.revision_id
    else:
        activity_service.emit_for_write(
            session,
            project_id,
            "sync.conflict_resolved",
            author,
            scope_kind=row.entity_kind,
            scope_id=row.entity_uid,
            payload=payload,
            summary=summary,
        )
    row.status = RESOLVED
    row.resolved_by = author
    row.resolved_at = datetime.now(UTC)
    session.flush()
    marker = _share(session, project, row, author)
    return {**_as_dict(row), "revision_id": revision_id, "marker": marker}


def _jsonable(value: object) -> object:
    return value.value if hasattr(value, "value") and not isinstance(value, str) else value
