"""Операции CURATOR_OPS над историями и сценариями (сервисы-владельцы — ``story_service``,
``scenario_service``).

Сценарий ассистента всегда ``draft`` и с происхождением ``agent``: статус и
происхождение — не параметры, подтвердить сценарий может только человек.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple, NotRequired, TypedDict

from sqlalchemy import select

from cod_doc.domain.entities import (
    EntityKind,
    ScenarioKind,
    ScenarioProvenance,
    ScenarioStatus,
)
from cod_doc.domain.json_types import JsonValue  # noqa: TC001 — pydantic читает в рантайме
from cod_doc.infra.models import SectionModel
from cod_doc.services import (
    doc_service,
    revision_service,
    scenario_service,
    story_service,
    validation,
)

from ._base import (
    ApplyContext,
    CuratorOp,
    CuratorOpError,
    Op,
    Params,
    enum_arg,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.entities import UserStory
    from cod_doc.domain.ids import ProjectId

MAX_CRITERION_CHARS = 500
_SERVICE_ERRORS = (
    story_service.StoryNotFoundError,
    scenario_service.ScenarioNotFoundError,
    ValueError,
)


class _NoSubject(TypedDict):
    """Головы у операции нет — ``head`` не читает ни одного аргумента."""


class StorySubject(TypedDict):
    story_id: JsonValue


class CriterionArgs(StorySubject):
    criterion: JsonValue


class ScenarioCreateArgs(TypedDict):
    title: JsonValue
    kind: JsonValue
    preconditions: JsonValue
    steps: JsonValue
    expected: JsonValue
    group_key: NotRequired[JsonValue]
    doc_key: NotRequired[JsonValue]
    section_anchor: NotRequired[JsonValue]
    notes: NotRequired[JsonValue]


class CriterionResult(TypedDict):
    story_id: str
    position: int


class ScenarioIdResult(TypedDict):
    scenario_id: str | None


class _Criterion(NamedTuple):
    story: UserStory
    text: str
    position: int


class _ScenarioFields(TypedDict):
    """Именованные аргументы ``scenario_service.create``."""

    title: str
    kind: ScenarioKind
    preconditions: str
    expected: str
    steps: list[str]
    group_key: str | None
    doc_key: str | None
    section_anchor: str | None
    notes: str | None


def _required_text(value: object, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CuratorOpError(f"{key} — непустая строка")
    return value


def _opt_str(value: object) -> str | None:
    return None if value is None else str(value)


def _opt_text(value: object, key: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise CuratorOpError(f"{key} — строка")
    return value


def _no_head(session: Session, project_id: ProjectId, args: _NoSubject) -> str | None:
    return None


# --------------------------------------------------------------------- #
# story_add_criterion                                                    #
# --------------------------------------------------------------------- #


def _story(session: Session, project_id: ProjectId, args: StorySubject) -> UserStory:
    story = story_service.get(session, str(args["story_id"]), project_id=project_id)
    if story is None or story.row_id is None:
        raise CuratorOpError(f"истории {args['story_id']!r} нет")
    return story


def _story_head(session: Session, project_id: ProjectId, args: StorySubject) -> str | None:
    story = _story(session, project_id, args)
    assert story.row_id is not None
    return revision_service.head_for_entity(
        session, EntityKind.STORY, story.row_id, project_id=project_id
    )


def _criterion(session: Session, project_id: ProjectId, args: CriterionArgs) -> _Criterion:
    story = _story(session, project_id, args)
    text = args["criterion"]
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_CRITERION_CHARS:
        raise CuratorOpError(f"criterion — непустая строка до {MAX_CRITERION_CHARS} символов")
    assert story.row_id is not None
    position = story_service.next_position(session, story.row_id, project_id=project_id)
    return _Criterion(story, text, position)


def _criterion_preview(session: Session, project_id: ProjectId, args: CriterionArgs) -> str:
    story, text, position = _criterion(session, project_id, args)
    return f"+ {story.story_id}: критерий #{position}: {text}\n"


def _criterion_apply(
    session: Session, project_id: ProjectId, args: CriterionArgs, author: str, ctx: ApplyContext
) -> CriterionResult:
    story, text, _ = _criterion(session, project_id, args)
    assert story.story_id is not None
    try:
        added = story_service.add_criterion(
            session,
            project_id=project_id,
            story_id=story.story_id,
            criterion=text,
            author=author,
            reason=ctx.reason("story_add_criterion", story.story_id),
        )
    except _SERVICE_ERRORS as exc:
        raise CuratorOpError(str(exc)) from None
    return {"story_id": story.story_id, "position": added.position}


# --------------------------------------------------------------------- #
# scenario_create                                                        #
# --------------------------------------------------------------------- #


def _scenario_plan(
    session: Session, project_id: ProjectId, args: ScenarioCreateArgs
) -> _ScenarioFields:
    title = _required_text(args["title"], "title")
    preconditions = _required_text(args["preconditions"], "preconditions")
    expected = _required_text(args["expected"], "expected")
    steps = args["steps"]
    texts = [s for s in steps if isinstance(s, str)] if isinstance(steps, list) else None
    if not isinstance(steps, list) or texts is None or len(texts) != len(steps):
        raise CuratorOpError("steps — список строк")
    doc_key, anchor = _opt_str(args.get("doc_key")), _opt_str(args.get("section_anchor"))
    given_group = _opt_text(args.get("group_key") or None, "group_key")
    group_key = given_group or (doc_key.rsplit("/", 1)[-1] if doc_key else None)
    if group_key is None:
        raise CuratorOpError("нужен group_key или doc_key")
    try:
        kind = enum_arg(ScenarioKind, args["kind"])
        validation.validate_scenario_group_key(group_key)
        validation.validate_scenario_body(
            preconditions=preconditions, expected=expected, steps=texts
        )
    except ValueError as exc:
        raise CuratorOpError(str(exc)) from None
    if doc_key is not None:
        doc = doc_service.get(session, project_id, str(doc_key))
        if doc is None:
            raise CuratorOpError(f"документа {doc_key!r} нет")
        if anchor is not None and (
            session.execute(
                select(SectionModel.row_id).where(
                    SectionModel.document_id == doc.row_id, SectionModel.anchor == str(anchor)
                )
            ).first()
            is None
        ):
            raise CuratorOpError(f"секции {doc_key}#{anchor} нет")
    elif anchor is not None:
        raise CuratorOpError("section_anchor задаётся вместе с doc_key")
    return {
        "title": title,
        "kind": kind,
        "preconditions": preconditions,
        "expected": expected,
        "steps": texts,
        "group_key": given_group,
        "doc_key": doc_key,
        "section_anchor": anchor,
        "notes": _opt_text(args.get("notes"), "notes"),
    }


def _scenario_preview(session: Session, project_id: ProjectId, args: ScenarioCreateArgs) -> str:
    plan = _scenario_plan(session, project_id, args)
    lines = [
        f"+ сценарий (draft, agent): {plan['title']}",
        f"+ kind: {args['kind']}",
        *(
            f"+ {k}: {args[k]}"
            for k in ("group_key", "doc_key", "section_anchor", "notes")
            if args.get(k)
        ),
        f"+ preconditions: {plan['preconditions']}",
        *(f"+ шаг {i}: {step}" for i, step in enumerate(plan["steps"], 1)),
        f"+ expected: {plan['expected']}",
    ]
    return "\n".join(lines) + "\n"


def _scenario_apply(
    session: Session,
    project_id: ProjectId,
    args: ScenarioCreateArgs,
    author: str,
    ctx: ApplyContext,
) -> ScenarioIdResult:
    plan = _scenario_plan(session, project_id, args)
    try:
        created = scenario_service.create(
            session,
            project_id=project_id,
            author=author,
            status=ScenarioStatus.DRAFT,
            provenance=ScenarioProvenance.AGENT,
            reason=ctx.reason("scenario_create", str(plan["title"])),
            **plan,
        )
    except _SERVICE_ERRORS as exc:
        raise CuratorOpError(str(exc)) from None
    return {"scenario_id": created.scenario_id}


OPS: dict[str, CuratorOp] = {
    "story_add_criterion": Op(
        head_args=StorySubject,
        args=CriterionArgs,
        head_fn=_story_head,
        apply_fn=_criterion_apply,
        preview_fn=_criterion_preview,
        head_kind="revision",
        params=Params({"story_id": "id истории", "criterion": "текст критерия приёмки"}, {}),
        subject_keys=("story_id",),
    ),
    "scenario_create": Op(
        head_args=_NoSubject,
        args=ScenarioCreateArgs,
        head_fn=_no_head,
        apply_fn=_scenario_apply,
        preview_fn=_scenario_preview,
        head_kind="none",
        params=Params(
            {
                "title": "название сценария",
                "kind": " | ".join(k.value for k in ScenarioKind),
                "preconditions": "предусловия",
                "steps": "шаги: список строк",
                "expected": "ожидаемый результат",
            },
            {
                "group_key": "группа сценариев",
                "doc_key": "документ-источник",
                "section_anchor": "якорь секции источника",
                "notes": "заметки",
            },
        ),
    ),
}
