"""Операции CURATOR_OPS над открытыми вопросами (сервис-владелец — ``question_service``)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from cod_doc.domain.entities import (
    EntityKind,
    OpenQuestion,
    Priority,
    QuestionLinkKind,
    QuestionOption,
    QuestionRelation,
    QuestionStatus,
)
from cod_doc.services import adr_service, question_service, revision_service

from ._base import ApplyContext, Args, CuratorOp, CuratorOpError, Params, check_keys, field_diff

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

_SERVICE_ERRORS = (
    question_service.QuestionNotFoundError,
    question_service.QuestionOptionNotFoundError,
    question_service.QuestionStateError,
    question_service.QuestionAlreadyExistsError,
    ValueError,  # валидаторы сервиса, в том числе ValidationError
)
_UPDATES = {"question": "текст вопроса", "context": "контекст", "owner": "владелец"}
_UPDATE_FIELDS = tuple(_UPDATES)
_QID = {"question_id": "id вопроса"}


@contextmanager
def _service_errors() -> Iterator[None]:
    """Ошибки сервиса вопросов — ``CuratorOpError`` с исходным текстом; доступ не трогаем."""
    try:
        yield
    except _SERVICE_ERRORS as exc:
        raise CuratorOpError(str(exc)) from None


def _text(args: Args, key: str, *, required: bool = False) -> str | None:
    value = args.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value.strip()):
        raise CuratorOpError(f"{key} — {'непустая ' if required else ''}строка")
    return value


def _open_question(session: Session, project_id: ProjectId, args: Args) -> OpenQuestion:
    question = question_service.get(session, project_id, str(args["question_id"]))
    if question is None:
        raise CuratorOpError(f"вопроса {args['question_id']!r} больше нет")
    return question


def _option(session: Session, question: OpenQuestion, position: object) -> QuestionOption:
    assert question.row_id is not None
    for opt in question_service.list_options(session, question.row_id):
        if opt.position == position:
            return opt
    raise CuratorOpError(f"у {question.question_id} нет варианта #{position}")


# --------------------------------------------------------------------- #
# question_link_retarget — перевесить ссылку открытого вопроса           #
# --------------------------------------------------------------------- #


def _question_row_id(session: Session, project_id: ProjectId, args: Args) -> int:
    question = question_service.get(session, project_id, str(args["question_id"]))
    if question is None or question.row_id is None:
        raise CuratorOpError(f"вопроса {args['question_id']!r} больше нет")
    return question.row_id


def _question_head(session: Session, project_id: ProjectId, args: Args) -> str | None:
    return revision_service.head_for_entity(
        session,
        EntityKind.QUESTION,
        _question_row_id(session, project_id, args),
        project_id=project_id,
    )


def _edge_kinds(args: Args) -> tuple[QuestionLinkKind, QuestionRelation]:
    try:
        return QuestionLinkKind(str(args["to_kind"])), QuestionRelation(str(args["relation"]))
    except ValueError as exc:
        raise CuratorOpError(str(exc)) from None


def _question_link_retarget_preview(session: Session, project_id: ProjectId, args: Args) -> str:
    kind, relation = _edge_kinds(args)
    links = question_service.list_links(session, _question_row_id(session, project_id, args))
    old = str(args["old"])
    if not any((e.to_kind, e.to_ref, e.relation) == (kind, old, relation) for e in links):
        raise CuratorOpError(f"у {args['question_id']} нет ссылки {kind.value}:{old}")
    return (
        f"-{kind.value}:{old} ({relation.value})\n+{kind.value}:{args['new']} ({relation.value})\n"
    )


def _question_link_retarget_apply(
    session: Session, project_id: ProjectId, args: Args, author: str, ctx: ApplyContext
) -> dict[str, Any]:
    kind, relation = _edge_kinds(args)
    question_id = str(args["question_id"])
    reason = ctx.reason("question_link_retarget", f"{args['old']} → {args['new']}")
    detached = question_service.unlink(
        session,
        project_id=project_id,
        question_id=question_id,
        to_kind=kind,
        to_ref=str(args["old"]),
        relation=relation,
        author=author,
        reason=reason,
    )
    if not detached:
        raise CuratorOpError(f"у {question_id} нет ссылки {kind.value}:{args['old']}")
    question_service.link(
        session,
        project_id=project_id,
        question_id=question_id,
        to_kind=kind,
        to_ref=str(args["new"]),
        relation=relation,
        author=author,
        reason=reason,
    )
    return {"question_id": question_id, "new": args["new"]}


# --------------------------------------------------------------------- #
# question_create — завести вопрос (и привязать к предмету)              #
# --------------------------------------------------------------------- #


def _about(args: Args) -> list[tuple[QuestionLinkKind, str]]:
    refs = args.get("about", [])
    if not isinstance(refs, list):
        raise CuratorOpError("about — список ссылок kind:key")
    edges = []
    for ref in refs:
        kind_s, _, key = str(ref).partition(":")
        try:
            kind = QuestionLinkKind(kind_s)
            question_service.validate_ref(kind, key)
        except ValueError as exc:
            raise CuratorOpError(f"about {ref!r}: {exc}") from None
        edges.append((kind, key))
    return edges


def _create_plan(args: Args) -> dict[str, Any]:
    try:
        priority = Priority(args.get("priority", Priority.MEDIUM.value))
    except ValueError as exc:
        raise CuratorOpError(str(exc)) from None
    raw = args.get("options", [])
    if not isinstance(raw, list) or not all(isinstance(o, dict) for o in raw):
        raise CuratorOpError("options — список {title, body?}")
    options = []
    for o in raw:
        check_keys(o, required=("title",), optional=("body",))
        options.append((_text(o, "title", required=True), _text(o, "body")))
    return {
        "title": _text(args, "title", required=True),
        "question": _text(args, "question", required=True),
        "context": _text(args, "context"),
        "owner": _text(args, "owner"),
        "priority": priority,
        "options": options,
    }


def _no_head(session: Session, project_id: ProjectId, args: Args) -> str | None:
    return None


def _question_create_preview(session: Session, project_id: ProjectId, args: Args) -> str:
    plan = _create_plan(args)
    _about(args)
    lines = [
        f"+ вопрос: {plan['title']}",
        f"+ {plan['question']}",
        f"+ priority: {plan['priority'].value}",
    ]
    # owner даёт читателю право отвечать (check_question_answer): человек должен его видеть.
    lines += [f"+ {k}: {plan[k]}" for k in ("context", "owner") if plan[k]]
    for i, (title, body) in enumerate(plan["options"], start=1):
        lines.append(f"+ вариант {i}: {title}" + (f" — {body}" if body else ""))
    lines += [f"+ about: {ref}" for ref in args.get("about", [])]
    return "\n".join(lines) + "\n"


def _question_create_apply(
    session: Session, project_id: ProjectId, args: Args, author: str, ctx: ApplyContext
) -> dict[str, Any]:
    plan, edges = _create_plan(args), _about(args)
    reason = ctx.reason("question_create", str(plan["title"]))
    with _service_errors():
        created = question_service.create(
            session, project_id=project_id, author=author, reason=reason, **plan
        )
        # Не relation_service.relate: блоки страниц читают open_question_link (ASI-034).
        for kind, key in edges:
            question_service.link(
                session,
                project_id=project_id,
                question_id=created.question_id,
                to_kind=kind,
                to_ref=key,
                relation=QuestionRelation.ABOUT,
                author=author,
                reason=reason,
            )
    return {"question_id": created.question_id}


# --------------------------------------------------------------------- #
# question_update — поправить формулировку                               #
# --------------------------------------------------------------------- #


def _update_changes(question: OpenQuestion, args: Args) -> dict[str, str]:
    changes = {}
    for field in _UPDATE_FIELDS:
        new = _text(args, field, required=field == "question") if field in args else None
        if new is not None and (new or None) != (getattr(question, field) or None):
            changes[field] = new
    if not changes:
        raise CuratorOpError(f"{question.question_id}: нет изменений")
    return changes


def _question_update_preview(session: Session, project_id: ProjectId, args: Args) -> str:
    question = _open_question(session, project_id, args)
    return "\n".join(
        field_diff(f"{question.question_id}.{f}", getattr(question, f), new)
        for f, new in _update_changes(question, args).items()
    )


def _question_update_apply(
    session: Session, project_id: ProjectId, args: Args, author: str, ctx: ApplyContext
) -> dict[str, Any]:
    changes = _update_changes(_open_question(session, project_id, args), args)
    with _service_errors():
        question_service.update(
            session,
            project_id=project_id,
            question_id=str(args["question_id"]),
            author=author,
            reason=ctx.reason("question_update", str(args["question_id"])),
            question=changes.get("question"),
            context=changes.get("context"),
            owner=changes.get("owner"),
        )
    return {"question_id": args["question_id"]}


# --------------------------------------------------------------------- #
# question_option_add / question_option_update — варианты ответа         #
# --------------------------------------------------------------------- #


def _option_add_args(session: Session, project_id: ProjectId, args: Args) -> tuple[str, str | None]:
    _open_question(session, project_id, args)
    return str(_text(args, "title", required=True)), _text(args, "body")


def _question_option_add_preview(session: Session, project_id: ProjectId, args: Args) -> str:
    title, body = _option_add_args(session, project_id, args)
    return f"+ вариант: {title}\n" + (f"+ {body}\n" if body else "")


def _question_option_add_apply(
    session: Session, project_id: ProjectId, args: Args, author: str, ctx: ApplyContext
) -> dict[str, Any]:
    title, body = _option_add_args(session, project_id, args)
    with _service_errors():
        option = question_service.add_option(
            session,
            project_id=project_id,
            question_id=str(args["question_id"]),
            title=title,
            body=body,
            author=author,
            reason=ctx.reason("question_option_add", str(args["question_id"])),
        )
    return {"question_id": args["question_id"], "position": option.position}


def _option_changes(
    session: Session, project_id: ProjectId, args: Args
) -> tuple[QuestionOption, dict[str, str]]:
    option = _option(session, _open_question(session, project_id, args), args["position"])
    changes = {}
    for field in ("title", "body"):
        new = _text(args, field, required=field == "title") if field in args else None
        if new is not None and (new or None) != (getattr(option, field) or None):
            changes[field] = new
    if not changes:
        raise CuratorOpError(f"{args['question_id']} #{args['position']}: нет изменений")
    return option, changes


def _question_option_update_preview(session: Session, project_id: ProjectId, args: Args) -> str:
    option, changes = _option_changes(session, project_id, args)
    label = f"{args['question_id']}#{option.position}"
    return "\n".join(
        field_diff(f"{label}.{f}", getattr(option, f), new) for f, new in changes.items()
    )


def _question_option_update_apply(
    session: Session, project_id: ProjectId, args: Args, author: str, ctx: ApplyContext
) -> dict[str, Any]:
    _, changes = _option_changes(session, project_id, args)
    with _service_errors():
        question_service.update_option(
            session,
            project_id=project_id,
            question_id=str(args["question_id"]),
            position=int(args["position"]),
            author=author,
            reason=ctx.reason(
                "question_option_update", f"{args['question_id']}#{args['position']}"
            ),
            **changes,
        )
    return {"question_id": args["question_id"], "position": args["position"]}


# --------------------------------------------------------------------- #
# question_answer — ответить (единственная запись, открытая слабым ролям) #
# --------------------------------------------------------------------- #


def _answer(session: Session, project_id: ProjectId, args: Args) -> tuple[OpenQuestion, str | None]:
    question = _open_question(session, project_id, args)
    if question.status is not QuestionStatus.OPEN:
        raise CuratorOpError(f"{question.question_id} в статусе {question.status.value}, не open")
    resolution = _text(args, "resolution")
    chosen, by_adr = args.get("chosen_option"), args.get("by_adr")
    if not (resolution and resolution.strip()) and chosen is None and by_adr is None:
        raise CuratorOpError("нужен resolution, chosen_option или by_adr")
    if chosen is not None:
        if type(chosen) is not int:
            raise CuratorOpError("chosen_option — номер варианта")
        _option(session, question, chosen)
    # ADR здесь не создаётся: ответ через новый ADR — два предложения (adr_create, question_answer).
    if by_adr is not None and adr_service.get(session, project_id, str(by_adr)) is None:
        raise CuratorOpError(f"ADR {by_adr!r} не найден")
    return question, resolution


def _question_answer_preview(session: Session, project_id: ProjectId, args: Args) -> str:
    question, resolution = _answer(session, project_id, args)
    lines = ["+ статус: resolved"]
    if (chosen := args.get("chosen_option")) is not None:
        lines.append(f"+ вариант: #{chosen} {_option(session, question, chosen).title}")
    if args.get("by_adr") is not None:
        lines.append(f"+ adr: {args['by_adr']}")
    if resolution:
        lines.append(f"+ ответ: {resolution}")
    return "\n".join(lines) + "\n"


def _question_answer_apply(
    session: Session, project_id: ProjectId, args: Args, author: str, ctx: ApplyContext
) -> dict[str, Any]:
    _, resolution = _answer(session, project_id, args)
    with _service_errors():
        question_service.resolve(
            session,
            project_id=project_id,
            question_id=str(args["question_id"]),
            resolution=resolution,
            chosen_option=args.get("chosen_option"),
            by_adr=args.get("by_adr"),
            author=author,
            reason=ctx.reason("question_answer", str(args["question_id"])),
        )
    return {"question_id": args["question_id"]}


OPS: dict[str, CuratorOp] = {
    "question_create": CuratorOp(
        head=_no_head,
        apply=_question_create_apply,
        preview=_question_create_preview,
        head_kind="none",
        params=Params(
            {"title": "заголовок", "question": "текст вопроса"},
            {
                "context": "контекст",
                "priority": " | ".join(p.value for p in Priority),
                "owner": "владелец",
                "options": "варианты: список {title, body?}",
                "about": "о чём вопрос: список kind:key",
            },
        ),
    ),
    "question_update": CuratorOp(
        head=_question_head,
        apply=_question_update_apply,
        preview=_question_update_preview,
        head_kind="revision",
        params=Params(_QID, _UPDATES),
        subject_keys=("question_id",),
    ),
    "question_option_add": CuratorOp(
        head=_question_head,
        apply=_question_option_add_apply,
        preview=_question_option_add_preview,
        head_kind="revision",
        params=Params({**_QID, "title": "название варианта"}, {"body": "описание варианта"}),
        subject_keys=("question_id",),
    ),
    "question_option_update": CuratorOp(
        head=_question_head,
        apply=_question_option_update_apply,
        preview=_question_option_update_preview,
        head_kind="revision",
        params=Params(
            {**_QID, "position": "номер варианта"},
            {"title": "новое название", "body": "новое описание"},
        ),
        subject_keys=("question_id", "position"),
    ),
    "question_answer": CuratorOp(
        head=_question_head,
        apply=_question_answer_apply,
        preview=_question_answer_preview,
        head_kind="revision",
        params=Params(
            _QID,
            {
                "resolution": "текст ответа",
                "chosen_option": "номер выбранного варианта",
                "by_adr": "id ADR, которым решён вопрос",
            },
        ),
        subject_keys=("question_id",),
    ),
    "question_link_retarget": CuratorOp(
        head=_question_head,
        apply=_question_link_retarget_apply,
        preview=_question_link_retarget_preview,
        head_kind="revision",
        params=Params(
            {
                **_QID,
                "to_kind": " | ".join(k.value for k in QuestionLinkKind),
                "relation": " | ".join(r.value for r in QuestionRelation),
                "old": "прежний ключ цели",
                "new": "новый ключ цели",
            },
            {},
        ),
        subject_keys=("question_id",),
    ),
}
