"""Граф связей: единый вход для записи и чтения рёбер (RFC 39 §3.4).

Модуль ничего не отдаёт сервисам-источникам: удаления сущностей приходят
событием (`entity_events`, REL-007), поэтому ради каскада его никто не импортирует.
Импорт ради чтения рёбер (пакет контекста, вопросы, персоны) законен; обратный импорт
отсюда в такой сервис дал бы цикл — его ловит `test_services_import_cycles.py`.
"""

from __future__ import annotations

from ._types import (
    RelationEdge,
    RelationError,
    RelationTypeInfo,
    RelationTypeSpec,
    RelationView,
    VerifyReport,
)
from .edges import relate, unrelate
from .read import edges, neighbours, relations, task_adrs
from .serialize import (
    EdgePayload,
    RelationTypePayload,
    RelationVerifyPayload,
    RelationViewPayload,
    edge_to_dict,
    report_to_dict,
    type_info_to_dict,
    view_to_dict,
)
from .types import define_type, deprecate_type, relation_types
from .verify import verify

__all__ = [
    "EdgePayload",
    "RelationEdge",
    "RelationError",
    "RelationTypeInfo",
    "RelationTypePayload",
    "RelationTypeSpec",
    "RelationVerifyPayload",
    "RelationView",
    "RelationViewPayload",
    "VerifyReport",
    "define_type",
    "deprecate_type",
    "edge_to_dict",
    "edges",
    "neighbours",
    "relate",
    "relation_types",
    "relations",
    "report_to_dict",
    "task_adrs",
    "type_info_to_dict",
    "unrelate",
    "verify",
    "view_to_dict",
]
