"""Номинальные типы идентификаторов: ``row_id`` проекта не спутать с ``row_id`` задачи.

Два семейства, и смешивать их нельзя:

- ``*RowId`` и ``ProjectId`` — целый первичный ключ строки, живёт в пределах одной БД;
- ``*Key`` — человекочитаемый адрес в проекте (``DEBT-079``, ``docs/system/MASTER``).

``EntityUid`` — глобальная идентичность строки (RFC 29 §3.3), общая для реплик.

В рантайме это обычные ``int``/``str``. Оборачивают значение в одном месте — на
границе, где оно вошло в систему (аргумент тула, CLI, URL); дальше тип едет сам.
"""

from __future__ import annotations

from typing import NewType

ProjectId = NewType("ProjectId", int)
DocumentRowId = NewType("DocumentRowId", int)
SectionRowId = NewType("SectionRowId", int)
PlanRowId = NewType("PlanRowId", int)
PlanSectionRowId = NewType("PlanSectionRowId", int)
TaskRowId = NewType("TaskRowId", int)
StoryRowId = NewType("StoryRowId", int)
ScenarioRowId = NewType("ScenarioRowId", int)
QuestionRowId = NewType("QuestionRowId", int)
AdrRowId = NewType("AdrRowId", int)

ProjectSlug = NewType("ProjectSlug", str)
DocKey = NewType("DocKey", str)
SectionAnchor = NewType("SectionAnchor", str)
PlanScope = NewType("PlanScope", str)
TaskKey = NewType("TaskKey", str)
StoryKey = NewType("StoryKey", str)
ScenarioKey = NewType("ScenarioKey", str)
QuestionKey = NewType("QuestionKey", str)
AdrKey = NewType("AdrKey", str)
ApprovalKey = NewType("ApprovalKey", str)
FindingKey = NewType("FindingKey", str)
RevisionId = NewType("RevisionId", str)
AssistSessionKey = NewType("AssistSessionKey", str)

EntityUid = NewType("EntityUid", str)
#: Автор записи: ``human:dakh``, ``agent:dakh/claude-code``; роль — ``actor_kind_for_author``.
Author = NewType("Author", str)
CommitSha = NewType("CommitSha", str)
