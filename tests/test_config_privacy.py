"""ASI-001: секция privacy в Config."""

from __future__ import annotations

from cod_doc import config as cfgmod


def test_privacy_defaults() -> None:
    c = cfgmod.Config()
    assert c.privacy.mask == []
    assert c.privacy.ignore == {}


def test_privacy_settings_roundtrip() -> None:
    cfgmod.Config.clear_cache()
    cfgmod.config_file().write_text(
        "privacy:\n  mask: ['ACME-[0-9]{6}']\n  ignore:\n    demo: ['*.pem']\n",
        encoding="utf-8",
    )
    c = cfgmod.Config.load()
    assert c.privacy.mask == ["ACME-[0-9]{6}"]
    assert c.privacy.ignore == {"demo": ["*.pem"]}
