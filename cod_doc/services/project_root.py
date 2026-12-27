"""Корень рабочей копии проекта на этой машине.

``project.root_path`` пишется один раз, при заведении проекта, и на другой
машине указывает в никуда: после переезда на сервер там остался путь Mac, и
сверка с диском объявляла пропавшим каждый документ. Реестр
(``config.yaml``) у каждой машины свой, по нему же ходят CLI, MCP и
``curator_sweep``, поэтому он первый; ``root_path`` — запасной.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from cod_doc.config import Config
from cod_doc.infra.models import ProjectModel

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def _registry_root(project: ProjectModel) -> Path | None:
    entry = Config.load().get_project(project.slug)
    return entry.root if entry is not None and entry.root.is_dir() else None


def resolve(project: ProjectModel) -> Path:
    """Каталог из реестра, если он есть на диске, иначе ``project.root_path``."""
    return _registry_root(project) or Path(project.root_path).expanduser().resolve()


def of(session: Session, project_id: ProjectId) -> Path | None:
    """``resolve`` по id; ``None`` — проекта нет или корень не задан нигде."""
    project = session.get(ProjectModel, project_id)
    if project is None:
        return None
    return resolve(project) if project.root_path else _registry_root(project)


def has_checkout(root: Path) -> bool:
    """Лежит ли под корнем проекта рабочая копия исходников.

    Ссылки на код, каталоги, картинки и макеты проверяются по диску. На узле, где у
    проекта только снапшот документации (сервер Гермеса: ``projects/<slug>``
    без ``.git``), такой файл отсутствует не потому, что ссылка битая, а
    потому, что исходников там нет: каждая ссылка на код шла в находки. Признак
    рабочей копии — ``.git`` (каталог или файл worktree'а).
    """
    return (root / ".git").exists()


def is_service_file(rel: Path) -> bool:
    """Не исходник: внутренности git и cod-doc, файлы окружения с секретами (не образцы)."""
    parts = [p.casefold() for p in rel.parts]
    return any(p in {".git", ".cod-doc"} for p in parts) or any(
        p.startswith(".env") and not p.endswith((".example", ".sample", ".template")) for p in parts
    )


def file_state(project: ProjectModel, rel_path: str) -> bool | None:
    """Есть ли файл в проекте; ``None`` — его не видно, но и рабочей копии нет (COR-013).

    Путь за корнем (``..``, симлинк наружу) — ``False`` без обращения к файлу: строка
    могла прийти синхронизацией, минуя проверки ``relate``.
    """
    root = resolve(project).resolve()
    target = (root / rel_path).resolve()
    if not target.is_relative_to(root):
        return False
    if target.is_file():
        return True
    return False if has_checkout(root) else None
