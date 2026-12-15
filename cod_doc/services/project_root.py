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

if TYPE_CHECKING:
    from cod_doc.infra.models import ProjectModel


def resolve(project: ProjectModel) -> Path:
    """Каталог из реестра, если он есть на диске, иначе ``project.root_path``."""
    entry = Config.load().get_project(project.slug)
    if entry is not None and entry.root.is_dir():
        return entry.root
    return Path(project.root_path).expanduser().resolve()
