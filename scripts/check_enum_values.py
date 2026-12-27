"""Значения enum-колонок, которых нет в доменном перечислении (DEBT-081). Только чтение.

    python scripts/check_enum_values.py <state.db | каталог>...
    python scripts/check_enum_values.py --emit | ssh <узел> 'python3 -I - /root/cod-doc/projects'

``--emit`` печатает самодостаточный скрипт: список колонок берётся из моделей этой
ветки, поэтому базы узла проверяются до выкатки, пока там стоит прежний код.
Код возврата — 1, если найдены чужие значения или ни одной базы.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# Иначе из worktree с `.venv` основного чекаута `cod_doc` берётся оттуда, и новые
# колонки ветки в проверку молча не попадают.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_CHECK = """
import json, pathlib, sqlite3, sys

def main(columns, roots):
    paths = []
    for root in map(pathlib.Path, roots):
        found = [root] if root.is_file() else sorted(root.glob("**/.cod-doc/state.db"))
        paths += found
    bad = 0
    for path in paths:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        missing = []
        for table, column, allowed in columns:
            marks = ",".join("?" * len(allowed))
            sql = (f'SELECT "{column}", count(*) FROM "{table}" '
                   f'WHERE "{column}" NOT IN ({marks}) GROUP BY 1')
            try:
                rows = db.execute(sql, allowed).fetchall()
            except sqlite3.OperationalError as exc:
                missing.append(f"{table}.{column} ({exc})")
                continue
            for value, count in rows:
                bad += 1
                print(f"{path}: {table}.{column} = {value!r}, строк {count}")
        for item in missing:
            print(f"{path}: не проверено {item}")
        db.close()
    print(f"баз {len(paths)}, колонок {len(columns)}, чужих значений {bad}")
    return 1 if bad or not paths else 0
"""


def _columns() -> list[tuple[str, str, list[str]]]:
    from cod_doc.infra.models import Base
    from cod_doc.infra.models.types import StrEnumType

    return [
        (table.name, column.name, [str(member) for member in column.type.enum_cls])
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if isinstance(column.type, StrEnumType)
    ]


def main(argv: list[str]) -> int:
    columns = json.dumps(_columns(), ensure_ascii=False)
    script = f"{_CHECK}\nsys.exit(main(json.loads({columns!r}), sys.argv[1:]))\n"
    if argv == ["--emit"]:
        print(script)
        return 0
    if not argv:
        print(__doc__)
        return 2
    sys.argv = ["check_enum_values", *argv]
    exec(compile(script, "check_enum_values", "exec"), {"__name__": "__check__"})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
