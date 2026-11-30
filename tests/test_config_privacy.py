"""ASI-001: секция privacy в Config."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cod_doc import config as cfgmod

if TYPE_CHECKING:
    from pathlib import Path


def test_privacy_defaults() -> None:
    c = cfgmod.Config()
    assert c.privacy.mask == []
    assert c.privacy.ignore == {}


def test_privacy_settings_roundtrip(isolated_cod_doc_home: Path) -> None:
    # Путь конфига — во временном COD_DOC_HOME (явно, а не только через autouse):
    # тест пишет файл и не должен задеть конфиг пользователя.
    assert cfgmod.config_file().is_relative_to(isolated_cod_doc_home)
    cfgmod.Config.clear_cache()
    cfgmod.config_file().write_text(
        "privacy:\n  mask: ['ACME-[0-9]{6}']\n  ignore:\n    demo: ['*.pem']\n",
        encoding="utf-8",
    )
    c = cfgmod.Config.load()
    assert c.privacy.mask == ["ACME-[0-9]{6}"]
    assert c.privacy.ignore == {"demo": ["*.pem"]}
