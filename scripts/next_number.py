#!/usr/bin/env python3
"""Следующий свободный номер для нумерованных документов (`proposals/NN-slug.md`).

Зачем. Номер RFC брали как «максимум в своей папке + 1». Две ветки, которые
пишут RFC параллельно, видят одну и ту же папку и берут один номер: так
`38-diagram-renderer-pele.md` (незакоммиченный файл в основной копии) и
`38-delivery-cycles.md` (влит в main) получили 38 оба. Git такие файлы не
считает конфликтом — у них разные имена, — и дубликат молча доезжает до main.

Где ищем занятые номера — всё, что видно с этой машины:

* рабочие деревья **всех** worktree репозитория, включая неотслеженные файлы;
* все локальные ветки и все ветки remote (`refs/heads`, `refs/remotes`) —
  открытые PR видны по своим веткам; перед этим `git fetch --prune`;
* строки таблицы `README.md` папки (`| NN | [..](..) |`) в тех же местах:
  номер не переиспользуется, даже если файл отклонённого RFC удалён.

Не видно только неотправленную работу на других машинах. Её ловит CI:
`tests/test_proposals_numbering.py` роняет PR с дублирующимся номером.

ADR, вопросы, истории и задачи файлов не имеют: их номера выдаёт БД
(`ADR-NNN`, `Q-NNN`, …), а при настроенном remote — аренда блоков
(`services/sync_service/leases.py`, CLO-030).

Использование:
    scripts/next_number.py proposals                      # печатает номер
    scripts/next_number.py proposals --new my-slug --title "Заголовок"
    scripts/next_number.py proposals --no-fetch           # без сети

Только stdlib: скрипт зовут до того, как поставлено окружение.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

NUMBERED = re.compile(r"^(\d+)-[^/]*\.md$")
README_ROW = re.compile(r"^\|\s*(\d+)\s*\|")
WIDTH = 2

RFC_TEMPLATE = """---
type: rfc
---

# {number} — {title}

> Категория: 🟡 Адаптация · Риск: средний · Зависимости: нет

## 1. Контекст

## 2. Текущее состояние (проверено по коду {{дата}})

| Факт | Где | Следствие |
|---|---|---|

## 3. Предложение

## 4. Миграция и обратная совместимость

## 5. Риски и что не делаем

## 6. Оценка
"""

PLAIN_TEMPLATE = "# {number} — {title}\n"


@dataclass(frozen=True)
class Taken:
    number: int
    where: str


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def _numbers_in_names(names: list[str], where: str) -> list[Taken]:
    out = []
    for name in names:
        match = NUMBERED.match(name.rsplit("/", 1)[-1])
        if match is not None:
            out.append(Taken(int(match.group(1)), f"{where}{name.rsplit('/', 1)[-1]}"))
    return out


def _numbers_in_readme(text: str, where: str) -> list[Taken]:
    out = []
    for line in text.splitlines():
        match = README_ROW.match(line)
        if match is not None:
            out.append(Taken(int(match.group(1)), f"{where}README.md"))
    return out


def _worktrees(repo: Path) -> list[Path]:
    lines = _git("worktree", "list", "--porcelain", cwd=repo).splitlines()
    return [Path(ln.removeprefix("worktree ")) for ln in lines if ln.startswith("worktree ")]


def _refs(repo: Path) -> list[str]:
    refs = _git(
        "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes", cwd=repo
    ).splitlines()
    return [ref for ref in refs if not ref.endswith("/HEAD")]


def taken_numbers(repo: Path, folder: str) -> list[Taken]:
    """Все номера, занятые в ``folder``: деревья worktree, ветки, строки README."""
    found: list[Taken] = []
    for tree in _worktrees(repo):
        directory = tree / folder
        if not directory.is_dir():
            continue
        where = f"{tree}:{folder}/"
        found += _numbers_in_names([p.name for p in directory.iterdir()], where)
        readme = directory / "README.md"
        if readme.is_file():
            found += _numbers_in_readme(readme.read_text(encoding="utf-8"), where)
    for ref in _refs(repo):
        short = ref.removeprefix("refs/heads/").removeprefix("refs/remotes/")
        names = _git("ls-tree", "--name-only", ref, f"{folder}/", cwd=repo).splitlines()
        found += _numbers_in_names(names, f"{short}:{folder}/")
        if f"{folder}/README.md" in names:
            text = _git("show", f"{ref}:{folder}/README.md", cwd=repo)
            found += _numbers_in_readme(text, f"{short}:{folder}/")
    return found


def next_number(repo: Path, folder: str) -> tuple[int, Taken | None]:
    found = taken_numbers(repo, folder)
    top = max(found, key=lambda t: t.number, default=None)
    return (top.number + 1 if top else 1), top


def _fetch(repo: Path) -> None:
    result = subprocess.run(
        ["git", "fetch", "--quiet", "--prune"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        print(
            f"предупреждение: git fetch не прошёл, ветки remote могут быть старыми: "
            f"{result.stderr.strip()}",
            file=sys.stderr,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("folder", help="папка с файлами NN-slug.md, например proposals")
    parser.add_argument("--new", metavar="SLUG", help="создать файл NN-SLUG.md с шаблоном")
    parser.add_argument("--title", default="Заголовок", help="заголовок для --new")
    parser.add_argument("--no-fetch", action="store_true", help="не звать git fetch")
    args = parser.parse_args(argv)

    repo = Path(_git("rev-parse", "--show-toplevel", cwd=Path.cwd()).strip())
    folder = args.folder.strip("/")
    if not (repo / folder).resolve().is_relative_to(repo.resolve()) or not folder:
        print(f"папка {args.folder!r} вне репозитория {repo}", file=sys.stderr)
        return 2
    if not args.no_fetch:
        _fetch(repo)
    number, top = next_number(repo, folder)
    if top is not None:
        print(f"занят максимум {top.number}: {top.where}", file=sys.stderr)

    label = f"{number:0{WIDTH}d}"
    if args.new is None:
        print(label)
        return 0

    slug = args.new.strip().lower()
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
        print(f"slug {slug!r}: только a-z, 0-9 и дефисы", file=sys.stderr)
        return 2
    target = repo / folder / f"{label}-{slug}.md"
    template = RFC_TEMPLATE if Path(folder).name == "proposals" else PLAIN_TEMPLATE
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with target.open("x", encoding="utf-8") as fh:
            fh.write(template.format(number=label, title=args.title))
    except FileExistsError:
        print(f"{target.relative_to(repo)} уже есть — запусти скрипт ещё раз", file=sys.stderr)
        return 1
    print(target.relative_to(repo))
    return 0


if __name__ == "__main__":
    sys.exit(main())
