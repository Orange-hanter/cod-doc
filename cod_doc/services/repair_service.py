"""ADO-192: исполнитель автопочинки состояния проекта (фаза D команды ``update``).

Диагноз целиком делегирован :func:`cod_doc.services.curator_service.next` —
второй диагност завести нельзя, он обязан разъехаться с первым. Новое здесь
только исполнение: куратор кладёт на каждый пункт очереди готовую команду в
``suggested_action``, но сам ничего не делает.

Чинятся ровно пять классов находок:

===================  =========================================================
``edited_in_place``  файл правлен на диске, БД отстала → ``import_document``
hash ``STALE``       реестр ``MASTER.md`` разошёлся с файлами → ``hash_service``
битые ссылки         derived-таблица ``link`` протухла → sync + resolve секций
протухшие замки      ``checked_out_at`` старше TTL → ``release_stale``
дерева нет           проект старше ADO-116, ``doc_node`` пуст → ``init_tree``
===================  =========================================================

Правленый файл не импортируется, если в нём есть прежний текст документа
(``stale_file``): так выглядит копия репозитория, отставшая от БД, и импорт
вернул бы старое поверх нового (DEBT-045).

Не чинятся никогда: ``stale_export`` (в files-are-source режиме это норма),
``conflict`` (правки с обеих сторон — выбор источника за человеком, ACU-001),
``missing`` (вслепую не пересоздаём), hash ``BROKEN`` (пересчёт только
предупредит, файла всё равно нет), ``unplaced`` и внешние findings.
Засев дерева (ADO-224) — не раскладка: разделы появляются, документы
остаются в Инбоксе, потому что ``classify --apply`` — решение человека со
своим dry-run. Все они
уходят в ``RepairResult.reported_only`` счётчиками. ``doc export`` не зовётся
вовсе — он под guard'ом до byte-identical round-trip.

Любой из пяти видов вызывающий может выключить через ``skip_kinds``
(``--skip-links`` и родня). Выключенное действие остаётся в плане и в отчёте
с ``skipped=True``: находка никуда не делась, её просто не чинят в этом
прогоне.

У ``KIND_LINK_BACKFILL`` выключение глубже: вместе с чинилкой снимается и
сбор link-карточки в диагносте (``curator_service.next(skip_links=True)``),
потому что сбор обходит каждую секцию корпуса и на больших проектах и есть
та самая стоимость, ради которой флаг заведён. Действия тогда нет вовсе —
находки неизвестны, — а факт отказа смотреть виден в
``RepairPlan.not_collected``.

Порядок исполнения задан протоколом ``plugins/cod-doc/commands/drift.md`` и
менять его нельзя: сначала импорт правленых файлов (и самого ``MASTER.md``,
если его правили руками), потом пересчёт реестра. С DEBT-009 пересчёт пишет
документ ``MASTER.md`` прямо в БД, и импорт файла после него вернул бы туда
старые хэши — поэтому третьего шага «``doc import MASTER.md``» больше нет.

.. warning::

   ``dry_run`` **не** покрывается одним ``commit=False``.
   ``MASTER.md``, не заведённый документом, ``hash_service`` переписывает в
   файле — это транзакция не откатит. Поэтому :func:`apply` принимает
   ``dry_run`` явно и при нём не зовёт пересчёт вовсе: план строится из
   ``hash_service.stale_refs``, который уже возвращает
   ``path/expected/actual`` — это и есть diff.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, TypedDict

from sqlalchemy import select

from cod_doc.core.hash_calc import LINK_PATTERN
from cod_doc.infra import ordering
from cod_doc.infra.models import DocumentModel, SectionModel, TaskModel
from cod_doc.services import (
    activity_service,
    checkout_service,
    curator_service,
    doc_tree_service,
    hash_service,
)
from cod_doc.services import link_service as link_svc
from cod_doc.services.projection_service import DriftStatus, import_document
from cod_doc.services.stale_file import outdated_parts

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from sqlalchemy.orm import Session

    from cod_doc.core.hash_calc import HashFinding
    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.curator_payloads import DocCard

__all__ = [
    "DEFAULT_TTL_MINUTES",
    "RepairAction",
    "RepairPlan",
    "RepairResult",
    "apply",
    "backfill_project_links",
    "diagnose",
]

log = logging.getLogger("cod_doc.services.repair_service")

#: TTL замка по умолчанию — тот же, что у ``checkout_service.release_stale``.
DEFAULT_TTL_MINUTES = 30

#: Виды действий. Строки попадают в отчёт и в JSON, поэтому это контракт.
KIND_DOC_IMPORT = "doc_import"
KIND_HASH_UPDATE = "hash_update"
KIND_LINK_BACKFILL = "link_backfill"
KIND_RELEASE_STALE = "release_stale"
KIND_TREE_SEED = "tree_seed"

#: Все пять видов присутствуют в ``curable`` всегда, даже нулями: форма
#: отчёта не должна зависеть от того, что нашлось в конкретном прогоне.
_KINDS: tuple[str, ...] = (
    KIND_DOC_IMPORT,
    KIND_HASH_UPDATE,
    KIND_LINK_BACKFILL,
    KIND_RELEASE_STALE,
    KIND_TREE_SEED,
)

#: Статусы реестра хэшей из ``hash_calc.check_stale_refs``.
_MASTER_STALE = "STALE"
_MASTER_BROKEN = "BROKEN"

#: Сводное событие write-пути (ADO-040). Точечные ``doc.imported`` /
#: ``task.released`` эмитят вызываемые сервисы сами.
_ACTIVITY_KIND = "project.repaired"

#: ``curator_service.next`` режет ``limit``-ом только очередь ``priority``;
#: план починки строится по полной карточке, поэтому очередь не нужна вовсе.
_QUEUE_NOT_NEEDED = 0


@dataclass(slots=True)
class RepairAction:
    """Одно действие починки: что сделали (или сделали бы) и с чем."""

    kind: str
    ref: str
    applied: bool = False
    detail: str | None = None
    error: str | None = None
    #: Вид отключён вызывающим (``skip_kinds``) либо файл отстал от БД
    #: (DEBT-045); причина — в ``detail``. Отдельное поле, а не
    #: отсутствие действия в списке: выключенная чинилка обязана остаться
    #: видимой в отчёте, иначе флаг ``--skip-*`` молча съедает находку.
    skipped: bool = False


class RepairActionPayload(TypedDict):
    kind: str
    ref: str
    applied: bool
    detail: str | None
    error: str | None
    skipped: bool


class RepairPlanPayload(TypedDict):
    project: str
    curable: dict[str, int]
    skipped: int
    not_collected: list[str]
    reported_only: dict[str, int]
    actions: list[RepairActionPayload]


class RepairResultPayload(TypedDict):
    project: str
    dry_run: bool
    ok: bool
    applied: int
    skipped: int
    not_collected: list[str]
    actions: list[RepairActionPayload]
    reported_only: dict[str, int]
    errors: list[str]
    deferred: str | None


def _action_payload(action: RepairAction) -> RepairActionPayload:
    return {
        "kind": action.kind,
        "ref": action.ref,
        "applied": action.applied,
        "detail": action.detail,
        "error": action.error,
        "skipped": action.skipped,
    }


@dataclass(slots=True)
class RepairPlan:
    """Что чинится и что только докладывается — до всякой записи.

    ``curable`` считает только действия, которые действительно будут
    исполнены: отключённые через ``skip_kinds`` остаются в ``actions`` с
    ``skipped=True``, но план не обещает того, чего не сделает.

    ``not_collected`` — разделы диагноза, которые вовсе не собирались
    (``["links"]`` при выключенном ``KIND_LINK_BACKFILL``). Это не то же
    самое, что действие с ``skipped=True``: там находка известна и её
    отказались чинить, здесь смотреть не стали, и находок может не быть, а
    может быть сколько угодно.
    """

    project: str
    curable: dict[str, int] = field(default_factory=dict)
    reported_only: dict[str, int] = field(default_factory=dict)
    actions: list[RepairAction] = field(default_factory=list)
    not_collected: list[str] = field(default_factory=list)

    @property
    def skipped(self) -> int:
        """Сколько действий выключено вызывающим."""
        return sum(1 for action in self.actions if action.skipped)

    def as_dict(self) -> RepairPlanPayload:
        """Плоский JSON-safe снимок — симметрично :meth:`RepairResult.as_dict`.

        ``update_service`` сериализует план дважды — в ``--json`` и в
        resume-payload для дочернего процесса. Два ручных
        ``dataclasses.asdict`` в разных местах разъедутся, поэтому форма
        живёт здесь, рядом с полями.
        """
        return {
            "project": self.project,
            "curable": dict(self.curable),
            "skipped": self.skipped,
            "not_collected": list(self.not_collected),
            "reported_only": dict(self.reported_only),
            "actions": [_action_payload(action) for action in self.actions],
        }


@dataclass(slots=True)
class RepairResult:
    """Итог починки одного проекта."""

    project: str
    dry_run: bool
    actions: list[RepairAction] = field(default_factory=list)
    reported_only: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    #: Разделы диагноза, которые не собирались, — см. :class:`RepairPlan`.
    not_collected: list[str] = field(default_factory=list)
    #: CLO-053: починка отложена до pull — эпоха головы реплики, которую
    #: перескок на снапшот новой эпохи ещё впереди. ``None`` — не откладывалась.
    deferred: str | None = None

    @property
    def ok(self) -> bool:
        """Ни одной ошибки — ни на уровне проекта, ни в отдельном действии."""
        return not self.errors and all(action.error is None for action in self.actions)

    @property
    def applied(self) -> int:
        """Сколько действий реально применено."""
        return sum(1 for action in self.actions if action.applied)

    @property
    def skipped(self) -> int:
        """Сколько действий выключено вызывающим (``skip_kinds``)."""
        return sum(1 for action in self.actions if action.skipped)

    def as_dict(self) -> RepairResultPayload:
        """Плоский JSON-safe снимок: ни Path, ни datetime наружу не уходят."""
        return {
            "project": self.project,
            "dry_run": self.dry_run,
            "ok": self.ok,
            "applied": self.applied,
            "skipped": self.skipped,
            "not_collected": list(self.not_collected),
            "actions": [_action_payload(action) for action in self.actions],
            "reported_only": dict(self.reported_only),
            "errors": list(self.errors),
            "deferred": self.deferred,
        }


@dataclass(slots=True)
class _Context:
    """Разрешённые координаты проекта плюс состояние одного прогона.

    ``released`` — мемо на весь прогон: ``checkout_service.release_stale``
    снимает все протухшие замки проекта одним вызовом, а действий в плане
    столько, сколько замков. Мемо нужно и после проектного фильтра
    (ADO-192): фильтр сузил чистку до проекта, но не сделал её поштучной —
    без мемо второе действие звало бы уже пустую чистку и докладывало «не
    снят» о том, что снято первым.
    """

    project_id: ProjectId
    root_path: Path
    master_path: Path
    master_rel: str
    slug: str
    ttl_minutes: int
    author: str
    skip_kinds: frozenset[str] = frozenset()
    released: set[str] | None = None


# --------------------------------------------------------------------- #
# Диагноз                                                                #
# --------------------------------------------------------------------- #


def _relative(path: Path, root: Path) -> str:
    """Путь относительно корня проекта; вне корня — как есть.

    Тот же приём, что у ``curator_service.next``: сравнивать с ``Document.path``
    можно только repo-relative строку.
    """
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def _registry_paths(session: Session, ctx: _Context) -> set[str]:
    """Пути из реестра гибридных ссылок ``MASTER.md``.

    Принадлежность реестру решает, нужен ли после импорта пересчёт:
    правка файла на диске меняет его sha, а реестр об этом не знает. Ссылка
    без хэша (DEBT-001) реестру хэшей не принадлежит: пересчитывать в ней
    нечего.
    """
    content = hash_service.registry_text(session, ctx.project_id, ctx.master_path, ctx.root_path)
    return {
        m.group("path").lstrip("/")
        for m in LINK_PATTERN.finditer(content)
        if m.group("hash") is not None
    }


def _stale_locks(session: Session, project_id: ProjectId, ttl_minutes: int) -> list[str]:
    """``task_id`` замков этого проекта старше TTL — поимённо, для плана.

    Тот же предикат, что у ``checkout_service.release_stale`` с
    ``project_id``: план обязан перечислять ровно то, что снимет исполнение,
    иначе он врёт о последствиях.
    """
    cutoff = datetime.now(UTC) - timedelta(minutes=ttl_minutes)
    rows = session.execute(
        select(TaskModel.task_id)
        .where(
            TaskModel.project_id == project_id,
            TaskModel.checked_out_at.is_not(None),
            TaskModel.checked_out_at < cutoff,
        )
        .order_by(TaskModel.task_id)
    ).scalars()
    return [str(task_id) for task_id in rows]


def _stale_hash_detail(entries: Sequence[HashFinding]) -> str:
    """Diff реестра без записи на диск — ровно то, что вернул ``check_stale_refs``."""
    if not entries:
        return "файл реестра правился на диске — пересчитать записи"
    return ", ".join(
        f"{entry['path']}: {entry['expected']}→{entry.get('actual', '?')}" for entry in entries
    )


def _outdated_files(session: Session, card: DocCard, ctx: _Context) -> dict[str, list[str]]:
    """Правленые файлы с прежним текстом документа: путь → места в файле (DEBT-045)."""
    out: dict[str, list[str]] = {}
    for issue in card["drift"]["issues"]:
        if issue["status"] != DriftStatus.EDITED_IN_PLACE.value:
            continue
        path = str(issue["path"])
        # По ``doc_key``, а не по пути: уникален в схеме только он.
        document_id = session.execute(
            select(DocumentModel.row_id).where(
                DocumentModel.project_id == ctx.project_id,
                DocumentModel.doc_key == issue["doc_key"],
            )
        ).scalar_one_or_none()
        try:
            file_text = (ctx.root_path / path).read_text(encoding="utf-8")
        except OSError, UnicodeDecodeError:
            file_text = None
        if document_id is None or file_text is None:
            continue  # исчез после сбора карточки: ошибку назовёт сам импорт
        parts = outdated_parts(
            session, project_id=ctx.project_id, document_id=document_id, file_text=file_text
        )
        if parts:
            out[path] = parts
    return out


def _build_actions(
    session: Session,
    card: DocCard,
    ctx: _Context,
    outdated: dict[str, list[str]],
) -> list[RepairAction]:
    """Действия в порядке исполнения — он же порядок протокола ``drift.md``."""
    issues = card["drift"]["issues"]
    edited = [
        i
        for i in issues
        if i["status"] == DriftStatus.EDITED_IN_PLACE.value and i["path"] not in outdated
    ]
    stale_refs = [e for e in card["master"] if e["status"] == _MASTER_STALE]
    registry = _registry_paths(session, ctx)

    # Шаг 1: правленые на диске файлы — в БД. Сюда входит и сам MASTER.md,
    # если его правили руками: импорт обязан пройти ДО пересчёта, потому что
    # пересчёт (DEBT-009) пишет реестр в БД, а импорт файла после него вернул
    # бы туда старые хэши.
    master_edited = any(i["path"] == ctx.master_rel for i in edited)
    actions = [
        RepairAction(
            kind=KIND_DOC_IMPORT,
            ref=str(issue["path"]),
            detail=f"doc_key={issue['doc_key']}",
        )
        for issue in edited
        if issue["path"] != ctx.master_rel
    ]
    master_in_db = hash_service.registry_in_db(
        session, ctx.project_id, ctx.master_path, ctx.root_path
    )
    if master_edited and master_in_db:
        actions.append(
            RepairAction(
                kind=KIND_DOC_IMPORT,
                ref=ctx.master_rel,
                detail="MASTER.md правлен на диске — импорт до пересчёта реестра",
            )
        )

    # Шаг 2: реестр пересчитывается ПОСЛЕ импорта правленых файлов — их sha
    # поменялся. Документ MASTER.md пересчёт пишет прямо в БД, импортировать
    # после него нечего.
    # Импортированный MASTER.md мог принести новые или протухшие записи,
    # которых в реестре БД ещё нет: план строился до импорта, так что
    # пересчёт после него нужен безусловно.
    touches_registry = (
        bool(stale_refs)
        or any(i["path"] in registry for i in edited)
        or (master_edited and master_in_db)
    )
    if touches_registry:
        actions.append(
            RepairAction(
                kind=KIND_HASH_UPDATE,
                ref=ctx.master_rel,
                detail=_stale_hash_detail(stale_refs),
            )
        )

    if card["links"]:
        actions.append(
            RepairAction(
                kind=KIND_LINK_BACKFILL,
                ref=ctx.slug,
                detail=f"нерезолвящихся ссылок: {len(card['links'])}",
            )
        )

    actions.extend(
        RepairAction(
            kind=KIND_RELEASE_STALE,
            ref=task_id,
            detail=f"замок старше {ctx.ttl_minutes} мин",
        )
        for task_id in _stale_locks(session, ctx.project_id, ctx.ttl_minutes)
    )

    # ADO-224: дерево засевает только `project init`, а миграция 0035 создала
    # `doc_node` пустой — у проекта старше ADO-116 без этой чинилки дерево
    # не появится никогда.
    if not card["unplaced"]["tree_seeded"]:
        actions.append(
            RepairAction(
                kind=KIND_TREE_SEED,
                ref=ctx.slug,
                detail="дерево разделов не заведено — засеять дефолтное",
            )
        )
    actions.extend(
        RepairAction(
            kind=KIND_DOC_IMPORT,
            ref=path,
            detail=f"не импортирован: в файле прежний текст документа ({', '.join(parts)}) — "
            "копия отстала от БД. Обновите её; если текст вернули намеренно — doc import",
            skipped=True,
        )
        for path, parts in outdated.items()
    )
    return _mark_skipped(actions, ctx.skip_kinds)


def _mark_skipped(actions: list[RepairAction], skip_kinds: frozenset[str]) -> list[RepairAction]:
    """Пометить выключенные виды, не выбрасывая их из плана.

    Находка никуда не делась — её просто не чинят в этом прогоне, и человек
    обязан увидеть это в отчёте. Иначе ``--skip-links`` неотличим от «ссылки
    в порядке».
    """
    for action in actions:
        if action.kind in skip_kinds:
            action.skipped = True
            action.detail = f"{action.detail}; пропущено: вид отключён вызывающим"
    return actions


def _counts_by_kind(actions: Sequence[RepairAction], *, skipped: bool = False) -> dict[str, int]:
    """Счётчик действий по видам — отдельно исполняемых и отдельно выключенных."""
    counts = dict.fromkeys(_KINDS, 0)
    for action in actions:
        if action.skipped is skipped:
            counts[action.kind] += 1
    return counts


def _reported_only(card: DocCard, outdated: dict[str, list[str]]) -> dict[str, int]:
    """Счётчики того, что не чинится никогда — но и молчать о чём нельзя."""
    issues = card["drift"]["issues"]
    return {
        DriftStatus.STALE_EXPORT.value: sum(
            1 for i in issues if i["status"] == DriftStatus.STALE_EXPORT.value
        ),
        DriftStatus.MISSING.value: sum(
            1 for i in issues if i["status"] == DriftStatus.MISSING.value
        ),
        # ACU-001: до появления статуса такие документы считались здесь же как
        # stale_export — без отдельного счётчика `update` о них бы замолчал.
        DriftStatus.CONFLICT.value: sum(
            1 for i in issues if i["status"] == DriftStatus.CONFLICT.value
        ),
        "stale_file": len(outdated),
        "hash_broken": sum(1 for e in card["master"] if e["status"] == _MASTER_BROKEN),
        "unplaced": int(card["unplaced"]["count"]),
        "findings": len(card["findings"]),
    }


def _make_context(
    *,
    project_id: ProjectId,
    root_path: Path,
    master_path: Path,
    slug: str,
    ttl_minutes: int,
    author: str,
    skip_kinds: frozenset[str] = frozenset(),
) -> _Context:
    unknown = skip_kinds - set(_KINDS)
    if unknown:
        # Опечатка в виде чинилки — ровно тот же класс дефекта, что и
        # инертный флаг: вызывающий думает, что выключил, а не выключил.
        raise ValueError(f"неизвестные виды починки в skip_kinds: {sorted(unknown)}")
    return _Context(
        project_id=project_id,
        root_path=root_path,
        master_path=master_path,
        master_rel=_relative(master_path, root_path),
        slug=slug,
        ttl_minutes=ttl_minutes,
        author=author,
        skip_kinds=skip_kinds,
    )


def _diagnose_with_context(session: Session, ctx: _Context) -> RepairPlan:
    payload = curator_service.next(
        session,
        project_id=ctx.project_id,
        root_path=ctx.root_path,
        master_path=ctx.master_path,
        limit=_QUEUE_NOT_NEEDED,
        project_slug=ctx.slug,
        # Выключенный link backfill снимает и сбор link-карточки: она обходит
        # каждую секцию корпуса, и без неё флаг экономил бы только повторный
        # парсинг, а обход оставался бы.
        skip_links=KIND_LINK_BACKFILL in ctx.skip_kinds,
    )
    card = payload["card"]
    outdated = _outdated_files(session, card, ctx)
    actions = _build_actions(session, card, ctx, outdated)
    return RepairPlan(
        project=ctx.slug,
        curable=_counts_by_kind(actions),
        reported_only=_reported_only(card, outdated),
        actions=actions,
        # Читается у диагноста, а не вычисляется здесь заново: разъехаться
        # «что не собрали» и «что не смотрели» не должны в принципе. Ключа
        # нет вовсе, когда собрано всё, — форма полной карточки не меняется.
        not_collected=list(payload["meta"].get("not_collected", [])),
    )


def diagnose(
    session: Session,
    *,
    project_id: ProjectId,
    root_path: Path,
    master_path: Path,
    slug: str,
    ttl_minutes: int = DEFAULT_TTL_MINUTES,
    skip_kinds: frozenset[str] = frozenset(),
) -> RepairPlan:
    """Собрать план починки. Read-only: звать под ``transactional(sf, commit=False)``.

    Источник находок — ``curator_service.next``; отбор — whitelist из
    докстринга модуля.

    ``skip_kinds`` — виды из ``KIND_*``, которые вызывающий выключил
    (``--skip-links`` и родня). Фильтр применяется здесь, а не в
    :func:`apply`, чтобы план и исполнение не разъехались: ``apply`` строит
    план тем же кодом и просто не исполняет помеченное. Неизвестный вид —
    ``ValueError``: молча проигнорированный ``skip`` не лучше инертного флага.

    ``KIND_LINK_BACKFILL`` в ``skip_kinds`` доезжает до самого диагноста
    (``curator_service.next(skip_links=True)``) — раздел ссылок не
    собирается, и это видно в ``RepairPlan.not_collected``.
    """
    ctx = _make_context(
        project_id=project_id,
        root_path=root_path,
        master_path=master_path,
        slug=slug,
        ttl_minutes=ttl_minutes,
        author="system:diagnose",
        skip_kinds=skip_kinds,
    )
    return _diagnose_with_context(session, ctx)


# --------------------------------------------------------------------- #
# Исполнение                                                             #
# --------------------------------------------------------------------- #


def _run_doc_import(session: Session, action: RepairAction, ctx: _Context) -> None:
    report = import_document(
        session,
        ctx.project_id,
        ctx.root_path / action.ref,
        author=ctx.author,
        root_path=ctx.root_path,
    )
    if report is None:
        raise LookupError(f"{action.ref}: файл не зарегистрирован документом проекта")
    action.applied = True
    if report.warnings:
        action.detail = f"{action.detail}; предупреждений: {len(report.warnings)}"


def _run_hash_update(session: Session, action: RepairAction, ctx: _Context) -> None:
    # Реестр живёт на диске, но запись в него — мутация проекта: событие
    # `master.hashes_updated` пишет сервис (ACU-002).
    updated, warnings = hash_service.update_master_hashes(
        session, ctx.project_id, ctx.master_path, author=ctx.author, root_path=ctx.root_path
    )
    action.applied = True
    action.detail = f"{action.detail}; переписано записей: {updated}"
    if warnings:
        action.detail = f"{action.detail}; {'; '.join(warnings)}"


def _run_link_backfill(session: Session, action: RepairAction, ctx: _Context) -> None:
    sections, links, docs = backfill_project_links(session, ctx.project_id)
    action.applied = True
    action.detail = f"секций {sections}, ссылок {links}, документов {docs}"


def _run_release_stale(session: Session, action: RepairAction, ctx: _Context) -> None:
    if ctx.released is None:
        ctx.released = set(
            checkout_service.release_stale(
                session,
                ttl_minutes=ctx.ttl_minutes,
                project_id=ctx.project_id,
                author=ctx.author,
            )
        )
    action.applied = action.ref in ctx.released
    if not action.applied:
        action.detail = "замок снят до чистки — TTL уже не истёк"


def _run_tree_seed(session: Session, action: RepairAction, ctx: _Context) -> None:
    created = doc_tree_service.init_tree(
        session,
        project_id=ctx.project_id,
        author=ctx.author,
        reason="project_repair: дерево не заведено (ADO-224)",
    )
    action.applied = bool(created)
    action.detail = f"разделов создано: {len(created)}"


_RUNNERS: dict[str, Callable[[Session, RepairAction, _Context], None]] = {
    KIND_DOC_IMPORT: _run_doc_import,
    KIND_HASH_UPDATE: _run_hash_update,
    KIND_LINK_BACKFILL: _run_link_backfill,
    KIND_RELEASE_STALE: _run_release_stale,
    KIND_TREE_SEED: _run_tree_seed,
}


def _execute(session: Session, action: RepairAction, ctx: _Context) -> None:
    runner = _RUNNERS.get(action.kind)
    if runner is None:
        raise ValueError(f"неизвестный вид починки: {action.kind}")
    runner(session, action, ctx)


def _emit_summary(session: Session, ctx: _Context, result: RepairResult) -> None:
    """ADO-040: одно сводное событие на прогон, в той же транзакции."""
    activity_service.emit_for_write(
        session,
        ctx.project_id,
        _ACTIVITY_KIND,
        ctx.author,
        scope_kind="project",
        scope_id=ctx.slug,
        payload={
            "applied": result.applied,
            "curable": _counts_by_kind(result.actions),
            "skipped": _counts_by_kind(result.actions, skipped=True),
            "not_collected": list(result.not_collected),
            "reported_only": dict(result.reported_only),
            "errors": list(result.errors),
        },
        summary=(
            f"Repair {ctx.slug}: применено {result.applied} из {len(result.actions)}, "
            f"пропущено {result.skipped}, ошибок {len(result.errors)}"
        ),
    )


def apply(
    session: Session,
    *,
    project_id: ProjectId,
    root_path: Path,
    master_path: Path,
    slug: str,
    ttl_minutes: int = DEFAULT_TTL_MINUTES,
    dry_run: bool = False,
    author: str = "cli:update",
    skip_kinds: frozenset[str] = frozenset(),
) -> RepairResult:
    """Применить починку. Одна упавшая чинилка не обрывает остальные.

    Семантика та же, что у ``project_service.migrate_registered_projects``:
    ошибка попадает в отчёт, а не наверх.

    ``skip_kinds`` — виды из ``KIND_*``, выключенные вызывающим. Действие
    остаётся в отчёте с ``skipped=True`` и не исполняется; счётчик
    ``RepairPlan.curable`` его уже не считает. Исключение —
    ``KIND_LINK_BACKFILL``: он снимает и сбор link-карточки в диагносте, так
    что действия нет вовсе, а отказ смотреть виден в
    ``RepairResult.not_collected``. Выключать имеет смысл прежде всего
    именно его: обход всех секций проекта на большом корпусе доминирует по
    времени во всей команде.

    ADO-040: при ``not dry_run`` эмитит одно сводное событие
    ``project.repaired`` в той же транзакции. Точечные ``doc.imported`` /
    ``task.released`` эмитят вызываемые сервисы сами.
    """
    ctx = _make_context(
        project_id=project_id,
        root_path=root_path,
        master_path=master_path,
        slug=slug,
        ttl_minutes=ttl_minutes,
        author=author,
        skip_kinds=skip_kinds,
    )
    plan = _diagnose_with_context(session, ctx)
    result = RepairResult(
        project=slug,
        dry_run=dry_run,
        actions=plan.actions,
        reported_only=plan.reported_only,
        not_collected=plan.not_collected,
    )
    if dry_run:
        # Ни одного вызова чинилок: незаведённый MASTER.md пересчёт пишет в
        # файл, и откатить это `commit=False` не может.
        return result

    for action in plan.actions:
        if action.skipped:
            continue
        try:
            _execute(session, action, ctx)
        except Exception as exc:
            action.error = str(exc)
            result.errors.append(f"{action.kind} {action.ref}: {exc}")
            log.warning("repair %s: %s %s failed: %s", slug, action.kind, action.ref, exc)

    _emit_summary(session, ctx, result)
    return result


# --------------------------------------------------------------------- #
# Ссылки                                                                 #
# --------------------------------------------------------------------- #


def backfill_project_links(session: Session, project_id: ProjectId) -> tuple[int, int, int]:
    """Пересобрать derived-таблицу ``link`` по всем секциям проекта.

    Возвращает ``(секций, ссылок, документов)``. Логика переехала сюда из
    ``cli/link.py::link_backfill`` (COD-079), которая ходила в БД прямым
    ``select(SectionModel…)`` из presentation — против правила «прямых
    SQL-запросов из presentation нет». CLI теперь зовёт эту функцию.
    """
    rows = session.execute(
        select(SectionModel.row_id, DocumentModel.doc_key)
        .join(DocumentModel, DocumentModel.row_id == SectionModel.document_id)
        .where(DocumentModel.project_id == project_id)
        .order_by(DocumentModel.doc_key, *ordering.order_by(SectionModel))
    ).all()

    sections_done = 0
    links_total = 0
    docs_seen: set[str] = set()
    for sec_id, doc_key in rows:
        try:
            link_svc.sync_section(session, int(sec_id))
            links = link_svc.resolve_section(session, int(sec_id))
        except Exception as exc:
            log.warning("backfill skipped %s: %s", doc_key, exc)
            continue
        sections_done += 1
        links_total += len(links)
        docs_seen.add(doc_key)
    return sections_done, links_total, len(docs_seen)
