"""Точка сборки подписчиков событий services (SVC-007).

`doc_service` публикует события (`doc_events`), `link_service` на них
реагирует; связывает их этот модуль, и только он знает обе стороны. Так же
`EntityDeleted` (`entity_events`) → `relation_service` (RFC 39 §3.5); переименование и
удаление предмета → `assist_service.target_handlers` (RFC 37 §11.2);
`TaskCheckedOut` (`task_events`) → `story_task_events` (COR-033);
`QueueReordered` (`queue_events`) → `forecast_snapshot_service` (COR-056). Его
зовут точки входа до первой записи документа: корневая группа CLI, модуль
MCP-сервера, модуль web-приложения; в тестах — autouse-фикстура
`tests/conftest.py`. Пропущенная точка входа не молчит: публикация без
подписчика падает `doc_events.MissingSubscriberError`.

Импорт тянет `link_service` (а с ним SQLAlchemy и почти весь services), поэтому
CLI зовёт `install()` не на импорте, а в колбэке корневой группы и только для
команд, которые работают с БД.
"""

from __future__ import annotations

from cod_doc.services import forecast_snapshot_service, story_task_events
from cod_doc.services.assist_service import target_handlers as assist_target_handlers
from cod_doc.services.link_service import doc_event_handlers
from cod_doc.services.relation_service import cleanup as relation_cleanup


def install() -> None:
    """Подписать обработчики на события документов. Идемпотентна."""
    doc_event_handlers.register()
    relation_cleanup.register()
    assist_target_handlers.register()
    story_task_events.register()
    forecast_snapshot_service.register()
