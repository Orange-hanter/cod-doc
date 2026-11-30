"""Операции CURATOR_OPS над историями и сценариями (сервисы-владельцы — ``story_service``,
``scenario_service``).

Сценарий ассистента всегда ``draft`` и с происхождением ``agent``: статус и
происхождение — не параметры, подтвердить сценарий может только человек.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from cod_doc.domain.entities import (
    EntityKind,
    ScenarioKind,
    ScenarioProvenance,
    ScenarioStatus,
)
from cod_doc.infra.models import SectionModel
from cod_doc.infra.repositories import StoryAcceptanceRepository
from cod_doc.services import (
    doc_service,
    revision_service,
    scenario_service,
    story_service,
    validation,
)

from ._base import ApplyContext, Args, CuratorOp, CuratorOpError, Params

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.entities import UserStory

MAX_CRITERION_CHARS = 500
_SERVICE_ERRORS = (
    story_service.StoryNotFoundError,
    scenario_service.ScenarioNotFoundError,
    ValueError,
)


def _no_head(session: Session, project_id: int, args: Args) -> str | None:
    return None


# --------------------------------------------------------------------- #
# story_add_criterion                                                    #
# --------------------------------------------------------------------- #


def _story(session: Session, project_id: int, args: Args) -> UserStory:
    story = story_service.get(session, str(args["story_id"]), project_id=project_id)
    if story is None or story.row_id is None:
        raise CuratorOpError(f"истории {args['story_id']!r} нет")
    return story


def _story_head(session: Session, project_id: int, args: Args) -> str | None:
    story = _story(session, project_id, args)
    assert story.row_id is not None
    return revision_service.head_for_entity(
        session, EntityKind.STORY, story.row_id, project_id=project_id
    )


def _criterion(session: Session, project_id: int, args: Args) -> tuple[UserStory, str, int]:
    story = _story(session, project_id, args)
    text = args["criterion"]
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_CRITERION_CHARS:
        raise CuratorOpError(f"criterion — непустая строка до {MAX_CRITERION_CHARS} символов")
    assert story.row_id is not None
    existing = StoryAcceptanceRepository(session).list_for_story(story.row_id)
    return story, text, max((a.position for a in existing), default=-1) + 1


def _criterion_preview(session: Session, project_id: int, args: Args) -> str:
    story, text, position = _criterion(session, project_id, args)
    return f"+ {story.story_id}: критерий #{position}: {text}\n"


def _criterion_apply(
    session: Session, project_id: int, args: Args, author: str, ctx: ApplyContext
) -> dict[str, Any]:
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


def _scenario_plan(session: Session, project_id: int, args: Args) -> dict[str, Any]:
    for key in ("title", "preconditions", "expected"):
        if not isinstance(args[key], str) or not args[key].strip():
            raise CuratorOpError(f"{key} — непустая строка")
    steps = args["steps"]
    if not isinstance(steps, list) or not all(isinstance(s, str) for s in steps):
        raise CuratorOpError("steps — список строк")
    doc_key, anchor = args.get("doc_key"), args.get("section_anchor")
    group_key = args.get("group_key") or (str(doc_key).rsplit("/", 1)[-1] if doc_key else None)
    if group_key is None:
        raise CuratorOpError("нужен group_key или doc_key")
    try:
        kind = ScenarioKind(args["kind"])
        validation.validate_scenario_group_key(group_key)
        validation.validate_scenario_body(
            preconditions=args["preconditions"], expected=args["expected"], steps=steps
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
        "title": args["title"],
        "kind": kind,
        "preconditions": args["preconditions"],
        "expected": args["expected"],
        "steps": steps,
        "group_key": args.get("group_key"),
        "doc_key": doc_key,
        "section_anchor": anchor,
        "notes": args.get("notes"),
    }


def _scenario_preview(session: Session, project_id: int, args: Args) -> str:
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
    session: Session, project_id: int, args: Args, author: str, ctx: ApplyContext
) -> dict[str, Any]:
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
    "story_add_criterion": CuratorOp(
        head=_story_head,
        apply=_criterion_apply,
        preview=_criterion_preview,
        head_kind="revision",
        params=Params({"story_id": "id истории", "criterion": "текст критерия приёмки"}, {}),
        subject_keys=("story_id",),
    ),
    "scenario_create": CuratorOp(
        head=_no_head,
        apply=_scenario_apply,
        preview=_scenario_preview,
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
