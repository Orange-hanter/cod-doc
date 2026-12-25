"""SHA-256 хэширование файлов для COD-DOC."""

from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, TypedDict

if TYPE_CHECKING:
    from collections.abc import Sequence

#: Сколько ждать `git check-ignore`. Он локальный и мгновенный; секунда — это
#: защита от подвисшего git, а не рабочий бюджет.
_GIT_TIMEOUT_S = 1.0


class HashFinding(TypedDict):
    """Находка реестра хэшей; ``actual`` есть только у ``STALE``."""

    path: str
    status: str
    expected: str
    actual: NotRequired[str]


def is_ignored_by_git(rel: str, repo_root: Path) -> bool:
    """Игнорируется ли путь git-ом.

    Отличает «документ удалили» от «файла нет в этом чекауте намеренно».
    Второе — штатное состояние проекций: `/models/` стоит в `.gitignore`, а
    git не переносит игнорируемые файлы в новый worktree, поэтому
    `models/domain.md` есть в основном чекауте и отсутствует в любом
    worktree. Реестр при этом верен — его хэш совпадает с файлом там, где
    файл лежит.

    Без git (Docker, распакованный sdist) отвечаем «не игнорируется»:
    поведение остаётся прежним, а не притворяется знающим.
    """
    try:
        done = subprocess.run(
            ["git", "-C", str(repo_root), "check-ignore", "-q", "--", rel],
            capture_output=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except OSError, subprocess.SubprocessError:
        return False
    # 0 — игнорируется, 1 — нет, 128 — git не смог ответить (не репозиторий).
    return done.returncode == 0


#: Гибридная ссылка ``📁 /path | 🗃️ doc:key [| 🔑 sha:12hex]``.
#:
#: DEBT-001: хвост с хэшем необязателен. Хранимый хэш дублирует дрейф БД
#: (``Document.projection_hash``) для любого документа, что живёт в БД, а
#: каждая правка такого документа требовала переписать ``MASTER.md`` —
#: 40 из 78 коммитов в нём с июня меняли только хэши. Ссылка без хэша
#: проверяется на существование файла, устаревание ловит ``doc drift``.
#: Ссылки с хэшем работают как раньше.
#:
#: ``vec_id`` не захватывает бэктик и кавычку: ссылка стоит в инлайн-коде или
#: в JSON-строке, и без хэша ``\S+`` съел бы закрывающий символ.
#:
#: Хвост ``| 🔑`` с невалидным хэшем — не «ссылка без хэша», а не ссылка:
#: lookahead отвергает примеры формата вроде ``🔑 sha:{12hex}``, которые
#: раньше не матчились и должны не матчиться дальше. Квантификатор у
#: ``vec_id`` possessive: без него движок укорачивает ключ на символ и
#: проходит lookahead с середины слова.
LINK_PATTERN = re.compile(
    r"📁\s+(?P<path>\S+)\s+\|\s+🗃️\s+(?P<vec_id>[^\s`|\"]++)"
    r"(?:\s+\|\s+🔑\s+sha:(?P<hash>[0-9a-f]{12})|(?!\s+\|\s+🔑))"
)

#: Строка сводной таблицы реестра:
#: ``| 12 | MCP-интеграция | `doc:docs_mcp-integration_md` | `689bb19233e9` | … |``
#:
#: ADO-180: у документа два представления — блок со ссылкой и строка таблицы,
#: но `update_hashes` обновлял только первое. У 7 записей из 16 они разошлись,
#: и ВО ВСЕХ семи правдой была ссылка: таблица велась руками и отставала.
#: Поэтому колонка хэша в таблице становится производной. Колонки статуса и
#: даты остаются ручными — они несут смысл, которого нет в блоке.
#: Все группы именованные намеренно: нумерованные `m.group(3)` здесь считают и
#: именованные тоже, из-за чего «закрывающий бэктик» оказывался хэшем, и замена
#: удваивала его, съедая бэктик. Поймано тестом согласованности из этой же
#: задачи.
TABLE_ROW_PATTERN = re.compile(
    r"(?P<prefix>\|[^|\n]*\|[^|\n]*\|\s*`(?P<vec_id>doc:[\w-]+)`\s*\|\s*`)"
    r"(?P<hash>[0-9a-f]{12})"
    r"(?P<suffix>`)"
)


def calc_hash(file_path: str | Path) -> str:
    """Первые 12 символов SHA-256 содержимого файла."""
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Файл не найден: {file_path}")
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def check_hash(file_path: str | Path, expected: str) -> bool:
    return calc_hash(file_path) == expected.removeprefix("sha:")


def check_stale_refs(
    master_path: str | Path, *, repo_root: Path | None = None
) -> list[HashFinding]:
    """Пройти реестр гибридных ссылок файла ``MASTER.md`` и вернуть находки.

    Файловая обёртка над :func:`stale_refs_in`. Для проекта, где ``MASTER.md``
    — документ БД, реестр читают из БД (``hash_service.stale_refs``): после
    DEBT-009 пересчёт пишет туда, и файл-проекция законно отстаёт.
    """
    master = Path(master_path)
    root = repo_root if repo_root is not None else master.parent
    content = master.read_text(encoding="utf-8") if master.exists() else ""
    return stale_refs_in(content, root)


def stale_refs_in(content: str, root: Path) -> list[HashFinding]:
    """Находки реестра в тексте ``content``; пути ссылок — от ``root``.

    ``BROKEN`` — файла по пути из ссылки нет на диске. ``STALE`` — файл есть,
    но его sha256[:12] разошёлся с записанным в реестре; ``actual`` несёт
    фактический хэш. Записи, где хэш совпал, не возвращаются. Ссылка без
    хэша бывает только ``BROKEN``: сверять её не с чем, ``expected`` пуст.

    CUR-016: логика жила приватной ``routine_service._check_stale_refs`` и у
    второго потребителя (doc card куратора) не было способа её позвать, кроме
    импорта приватного имени через слой. DEBT-009: на вход — текст, а не
    файл, чтобы реестр можно было сверять и по телу документа в БД.
    """
    findings: list[HashFinding] = []
    for m in LINK_PATTERN.finditer(content):
        rel = m.group("path").lstrip("/")
        expected = m.group("hash") or ""
        target = root / rel
        if not target.exists():
            if is_ignored_by_git(rel, root):
                # Не находка: проекция под `.gitignore` отсутствует в этом
                # чекауте намеренно. Иначе куратор, запущенный из worktree,
                # видел бы BROKEN рангом выше настоящей работы, а из основного
                # чекаута — ничего. Диагноз не должен зависеть от места запуска.
                continue
            findings.append({"path": rel, "status": "BROKEN", "expected": expected})
        elif expected and not check_hash(target, expected):
            findings.append(
                {
                    "path": rel,
                    "status": "STALE",
                    "expected": expected,
                    "actual": calc_hash(target),
                }
            )
    return findings


def make_ref(file_path: Path, repo_root: Path, *, with_hash: bool = True) -> str:
    """Сгенерировать гибридную ссылку для файла.

    ``with_hash=False`` — ссылка без хэша, для документа, чьё устаревание
    ловит дрейф БД (DEBT-001).
    """
    rel = file_path.relative_to(repo_root)
    sanitized = str(rel).replace("/", "_").replace("\\", "_").replace(".", "_")
    ref = f"📁 /{rel} | 🗃️ doc:{sanitized}"
    if not with_hash:
        return ref
    return f"{ref} | 🔑 sha:{calc_hash(file_path)}"


def update_hashes(master_path: Path) -> tuple[int, list[str]]:
    """Пересчитать хэши в файле MASTER.md — и в блоках со ссылкой, и в таблице реестра.

    Возвращает (кол-во обновлённых, предупреждения). Файловая обёртка над
    :func:`recompute_hashes` — для ``MASTER.md`` вне БД. Документ БД
    пересчитывает ``hash_service.update_master_hashes`` (DEBT-009).

    DEBT-001: файл перезаписывается, только если что-то поменялось:
    безусловная запись двигала mtime впустую.
    """
    master = Path(master_path)
    original = master.read_text(encoding="utf-8")
    (content,), updated, warnings = recompute_hashes([original], master.parent)
    if content != original:
        master.write_text(content, encoding="utf-8")
    return updated, warnings


def recompute_hashes(texts: Sequence[str], repo_root: Path) -> tuple[list[str], int, list[str]]:
    """Пересчитать реестр в наборе текстов: блоки со ссылкой, затем таблица.

    Возвращает (новые тексты в том же порядке, кол-во обновлённых,
    предупреждения). Ничего не пишет — запись за вызывающим.

    Тексты — части одного реестра: тело файла целиком либо преамбула и
    секции документа из БД. Сначала по всем частям проходят блоки и наполняют
    ``fresh``, потом по всем — таблица: строка таблицы может стоять в другой
    секции, чем блок её документа.

    ADO-180: колонка хэша в таблице производная — берётся из блока того же
    документа; строки без блока (RFC 23, RFC 24) остаются нетронутыми.
    DEBT-001: ссылка без хэша не трогается и хэш не получает.
    """
    updated = 0
    warnings: list[str] = []

    #: doc-key -> актуальный хэш, собранный при обходе блоков.
    fresh: dict[str, str] = {}

    def replace_link_hash(m: re.Match[str]) -> str:
        nonlocal updated
        rel = m.group("path").lstrip("/")
        if m.group("hash") is None:
            return m.group(0)
        target = repo_root / rel
        prefix = m.string[m.start() : m.start("hash")]
        if not target.exists():
            # Хэш отсутствующего файла сохраняем как есть — пересчитать его не
            # из чего, а обнулять запись нельзя.
            fresh[m.group("vec_id")] = m.group("hash")
            if not is_ignored_by_git(rel, repo_root):
                warnings.append(f"🔴 BROKEN: {rel}")
            # Игнорируемый путь молчит: файла нет намеренно, реестр цел, и
            # тревожить тут нечем. Иначе `cod-doc hash update` из worktree
            # ругался бы вечно, а из основного чекаута — нет.
            return m.group(0)
        new_hash = calc_hash(target)
        if new_hash != m.group("hash"):
            updated += 1
        fresh[m.group("vec_id")] = new_hash
        return prefix + new_hash

    def replace_table_hash(m: re.Match[str]) -> str:
        nonlocal updated
        new_hash = fresh.get(m.group("vec_id"))
        if new_hash is None:
            # Строка таблицы без блока со ссылкой — трогать нечем.
            return m.group(0)
        if new_hash != m.group("hash"):
            updated += 1
        return m.group("prefix") + new_hash + m.group("suffix")

    # Порядок важен: сначала блоки наполняют `fresh`, затем таблица его читает.
    linked = [LINK_PATTERN.sub(replace_link_hash, text) for text in texts]
    return [TABLE_ROW_PATTERN.sub(replace_table_hash, text) for text in linked], updated, warnings
