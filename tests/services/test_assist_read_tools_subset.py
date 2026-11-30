"""ASI-018: гейт подмножества — read-тулы ассистента входят в READER_TOOLS (RFC 37 §19.1)."""

from __future__ import annotations

from cod_doc.mcp.access_policy import READER_TOOLS
from cod_doc.services.assist_service.lenses import LENSES, READ_TOOL_NAMES
from cod_doc.services.assist_service.read_tools import INTERNAL_READ_TOOLS, READ_TOOLS


def test_every_read_tool_is_reader_tool_or_justified_internal() -> None:
    names = set(READ_TOOLS)
    assert names - READER_TOOLS == set(INTERNAL_READ_TOOLS)
    # code_excerpt читает файл под корнем проекта и не MCP-тул; новое исключение — осознанное.
    assert {"code_excerpt"} == INTERNAL_READ_TOOLS
    assert not INTERNAL_READ_TOOLS & READER_TOOLS


def test_lens_tool_names_match_registry() -> None:
    assert set(READ_TOOL_NAMES) == set(READ_TOOLS)
    for lens in LENSES.values():
        assert set(lens.read_tools) <= set(READ_TOOLS)
