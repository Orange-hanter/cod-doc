"""``check_enum_values`` берёт колонки из своего чекаута, а не из установленного пакета."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).parents[2] / "scripts" / "check_enum_values.py"


def test_columns_come_from_own_checkout(tmp_path: Path) -> None:
    foreign = tmp_path / "cod_doc"
    foreign.mkdir()
    (foreign / "__init__.py").write_text("raise RuntimeError('чужой cod_doc')\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--emit"],
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert '["document", "sensitivity", ' in result.stdout
