"""Номера RFC в `proposals/` уникальны, а строки README указывают на свой файл.

Две ветки, взявшие один номер, git не видит конфликтом: имена файлов разные,
и дубликат молча доезжает до main (так было с двумя `38-…`). CI гоняет тесты
на merge-ref PR, поэтому второй PR с занятым номером падает здесь до мержа.
Номер брать скриптом `scripts/next_number.py proposals`.
"""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

PROPOSALS = Path(__file__).resolve().parents[1] / "proposals"
_FILE = re.compile(r"^(\d+)-.*\.md$")
_ROW = re.compile(r"^\|\s*(\d+)\s*\|\s*\[[^\]]*\]\(([^)]+)\)")


def test_each_number_has_one_file() -> None:
    by_number: defaultdict[int, list[str]] = defaultdict(list)
    for path in PROPOSALS.glob("*.md"):
        match = _FILE.match(path.name)
        if match is not None:
            by_number[int(match.group(1))].append(path.name)
    dups = {n: sorted(names) for n, names in by_number.items() if len(names) > 1}
    assert not dups, f"номер занят дважды: {dups}; новый — scripts/next_number.py proposals"


def test_readme_rows_link_to_their_own_file() -> None:
    bad = []
    for line in (PROPOSALS / "README.md").read_text(encoding="utf-8").splitlines():
        match = _ROW.match(line)
        if match is None:
            continue
        number = int(match.group(1))
        link = re.split(r"[#?]", match.group(2), maxsplit=1)[0]
        file_match = _FILE.match(link)
        if not (PROPOSALS / link).is_file() or file_match is None:
            bad.append(f"{number}: {link} — файла нет")
        elif int(file_match.group(1)) != number:
            bad.append(f"{number}: {link} — номер в строке и в имени файла разный")
    assert not bad, "\n".join(bad)
