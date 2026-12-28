"""MCP tools: ``project_repair`` — автопочинка состояния проекта (ADO-192).

Это фаза D команды ``cod-doc update`` и единственная её фаза, которую вообще
можно выставить на MCP: фазы A–C (своп рантайма, миграции, верификация)
подменяют тот самый процесс, который исполняет тул. Разбор — в
``docs/mcp-integration.md``, §«Почему на MCP выставлена только фаза D
``cod-doc update``».

Профили: ``standard`` / ``full``. ``agent`` и ``minimal`` — явные allowlist'ы
в ``cod_doc/mcp/profiles.py``, так что имя туда не протекает.

Activity events (ADO-040): сводное ``project.repaired`` эмитит сам
``repair_service.apply`` внутри транзакции мутации — обёртка второго события
не пишет.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from cod_doc.core.hash_calc import HashFinding
from cod_doc.infra.db import transactional
from cod_doc.mcp.tools._db import require_project_id, session_factory
from cod_doc.services import hash_service, repair_service, request_identity
from cod_doc.services.repair_service import RepairResultPayload

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP


class MasterHashPayload(TypedDict):
    target: str
    stale: list[HashFinding]
    updated: int
    warnings: list[str]
    dry_run: bool


def register(mcp: FastMCP) -> None:
    """Register repair tools on the given FastMCP instance."""

    @mcp.tool(name="project_repair")
    def project_repair(
        project: str,
        dry_run: bool = True,
        ttl_minutes: int = repair_service.DEFAULT_TTL_MINUTES,
    ) -> RepairResultPayload:
        """ADO-192 фаза D: починить состояние проекта по карточке куратора.

        Диагноз берётся у ``curator_next`` — второго диагноста в системе нет.
        Чинятся ровно пять классов находок: ``edited_in_place`` →
        ``doc import``; протухшие записи реестра хэшей ``MASTER.md`` →
        пересчёт; нерезолвящиеся derived-ссылки → resync секций; замки
        ``checked_out_at`` старше ``ttl_minutes`` → снятие; незаведённое
        дерево разделов → засев дефолтного (без раскладки). Всё остальное
        (``stale_export``, ``conflict``, ``missing``, hash ``BROKEN``, ``unplaced``,
        внешние findings) уходит счётчиками в ``reported_only`` и не
        трогается.

        Args:
            project: cod-doc project slug (обязателен — у HTTP-демона нет
                дефолтного проекта вовсе).
            dry_run: **по умолчанию ``True`` — и это осознанно.** Тул, который
                на спекулятивном вызове молча переписывает десяток документов
                и реестр ``MASTER.md`` на диске, — мина: у модели нет способа
                узнать заранее, во что обойдётся «просто посмотреть». При
                ``dry_run=True`` не выполняется ни одного действия — план
                возвращается с ``applied == 0``, транзакция откатывается, а
                ``MASTER.md`` остаётся байт-в-байт прежним. Чтобы починить
                по-настоящему, передай ``dry_run=false`` явно.
            ttl_minutes: возраст, после которого замок задачи считается
                протухшим.

        Returns:
            ``RepairResult.as_dict()``: ``{"project", "dry_run", "ok",
            "applied", "actions": [{"kind", "ref", "applied", "detail",
            "error"}], "reported_only", "errors"}``. Одна упавшая чинилка не
            обрывает остальные — её ошибка приходит в ``actions[].error`` и в
            ``errors``, а ``ok`` становится ``false``.
        """
        sf, entry = session_factory(project)
        root = Path(entry.path).expanduser().resolve()
        # commit=not dry_run — вторая линия к явному `dry_run` сервиса, а не
        # замена ему: незаведённый документом MASTER.md пересчёт пишет в
        # файл, и откатить это транзакция не может.
        with transactional(sf, commit=not dry_run) as session:
            project_id = require_project_id(session, project)
            result = repair_service.apply(
                session,
                project_id=project_id,
                root_path=root,
                master_path=root / "MASTER.md",
                slug=project,
                ttl_minutes=ttl_minutes,
                dry_run=dry_run,
                author=request_identity.own_author("mcp:project_repair"),
            )
        return result.as_dict()

    @mcp.tool(name="master_hash_update")
    def master_hash_update(
        project: str,
        author: str = "mcp",
        dry_run: bool = True,
    ) -> MasterHashPayload:
        """DEBT-009: пересчитать реестр хэшей ``MASTER.md`` (зеркало ``cod-doc hash update``).

        Если ``MASTER.md`` — документ проекта, пересчёт пишет в БД (секции —
        с ревизиями) и файл не трогает; ``doc import MASTER.md`` после него
        не нужен и вреден. Если не заведён — переписывается файл, как раньше.
        Касается только ссылок с ``🔑 sha:``; ссылка без хэша не меняется.

        ``dry_run=True`` по умолчанию — возвращает находки ``STALE``/``BROKEN``,
        которые пересчёт бы исправил, ничего не записывая.

        Returns: ``{"target": "db"|"file", "stale": [...], "updated": n,
        "warnings": [...], "dry_run": bool}``.
        """
        sf, entry = session_factory(project)
        # Путь реестра — из записи проекта (`master_md`), а не жёстко
        # `<root>/MASTER.md`: проект вправе держать его глубже.
        root = entry.root
        master = entry.master_path
        with transactional(sf, commit=not dry_run) as session:
            project_id = require_project_id(session, project)
            in_db = hash_service.registry_in_db(session, project_id, master, root)
            stale = hash_service.stale_refs(session, project_id, master, root)
            updated = 0
            warnings: list[str] = []
            if not in_db and not master.exists():
                warnings.append(f"реестра нет: {master} не заведён и не существует")
            elif not dry_run:
                updated, warnings = hash_service.update_master_hashes(
                    session, project_id, master, author=author, root_path=root
                )
        return {
            "target": "db" if in_db else "file",
            "stale": stale,
            "updated": updated,
            "warnings": warnings,
            "dry_run": dry_run,
        }
