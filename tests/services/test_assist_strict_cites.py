"""ASI-041: строгие цитаты — тело ADR и ответа собирается из подтверждённых блоков (RFC 37 §10, §22)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.domain.entities import AssistMode
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import transactional
from cod_doc.infra.models import ActivityEventModel
from cod_doc.services import question_service
from cod_doc.services.assist_service.citations import (
    MAX_DROPPED_CHARS,
    STRICT_CITE_OPS,
    UNCONFIRMED_MARK,
    Block,
    StrictBody,
    StrictCiteError,
    assemble_strict,
    render_blocks,
)
from tests._json import as_json
from tests.services.test_assist_proposals import (  # noqa: F401
    ANSWER,
    PATCH,
    Q1,
    READY,
    _approvals,
    _script,
    _turn,
    factory,
    pid,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.assist_service import TurnResult

CITED = {"text": "Берём вариант A.", "cites": ["E1"]}
BARE = {"text": "Это дешевле.", "cites": []}
BARE2 = {"text": "И быстрее [E99].", "cites": []}  # неизвестный E99: тоже без цитаты


def _propose(op: str, args: dict[str, Any], blocks: dict[str, Any] | None = None) -> dict[str, Any]:
    proposal = {"op": op, "args": args, "rationale": "Зачем", "basis": ["E1"]}
    if blocks is not None:
        proposal["body_blocks"] = blocks
    return {
        "action": "propose",
        "proposals": [proposal],
        "answer": [{"text": "Без источника.", "cites": []}],
    }


def _of(res: TurnResult, kind: str) -> list[Any]:
    return [m for m in res.messages if m.kind.value == kind and m.author == "agent:assist"]


def _unconfirmed(factory: sessionmaker[Session]) -> int:  # noqa: F811
    with transactional(factory, commit=False) as s:
        event = s.scalars(
            select(ActivityEventModel).where(ActivityEventModel.kind == "assist.turn")
        ).one()
        count: int = as_json(event.payload)["returned"]["unconfirmed"]
        return count


async def test_unconfirmed_block_is_kept_in_answer_and_dropped_from_adr(
    factory: sessionmaker[Session],  # noqa: F811
    pid: ProjectId,  # noqa: F811
) -> None:
    action = _propose("adr_create", {"title": "Формат"}, {"decision": [CITED, BARE]})
    action["proposals"][0]["basis"] = ["E1"]
    res = await _turn(factory, pid, _script(READY, action), target=Q1)

    (text,) = _of(res, "text")
    assert [b["confirmed"] for b in text.payload["blocks"]] == [False]
    (card,) = _of(res, "proposal")
    assert card.payload["dropped_blocks"] == ["Это дешевле."]
    with transactional(factory, commit=False) as s:
        (approval,) = _approvals(s, pid)
    assert approval["payload"]["args"] == {
        "title": "Формат",
        "resolves": ["question:Q-001"],
        "decision": "Берём вариант A.",
    }
    assert approval["payload"]["extra"]["dropped_blocks"] == ["Это дешевле."]
    assert "Это дешевле." not in approval["payload"]["diff"]
    assert _unconfirmed(factory) == 2  # блок ответа и отброшенный блок тела


async def test_strict_field_in_args_is_rejected(
    factory: sessionmaker[Session],  # noqa: F811
    pid: ProjectId,  # noqa: F811
) -> None:
    direct = _propose("adr_create", {"title": "Формат", "decision": "Берём A."})
    adapter = _script(READY, direct, direct)
    res = await _turn(factory, pid, adapter, target=Q1)

    repair = adapter.calls[2]["messages"][-1]["content"]
    assert "adr_create: поле 'decision' передаётся только блоками body_blocks" in repair
    (error,) = _of(res, "error")
    assert error.payload["code"] == "rejected"
    assert res.proposals == ()
    with transactional(factory, commit=False) as s:
        assert _approvals(s, pid) == []


async def test_required_field_fully_dropped_rejects_proposal(
    factory: sessionmaker[Session],  # noqa: F811
    pid: ProjectId,  # noqa: F811
) -> None:
    action = _propose(
        "adr_create", {"title": "Формат"}, {"context": [CITED], "decision": [BARE, BARE2]}
    )
    adapter = _script(READY, action, action)
    res = await _turn(factory, pid, adapter, target=Q1)

    assert "Это дешевле." in adapter.calls[2]["messages"][-1]["content"]
    (error,) = _of(res, "error")
    assert error.payload == {
        "code": "rejected",
        "op": "adr_create",
        "retryable": False,
        "dropped_blocks": ["Это дешевле.", "И быстрее [E99]."],
    }
    assert "Это дешевле." in error.body
    with transactional(factory, commit=False) as s:
        assert _approvals(s, pid) == []
    assert _unconfirmed(factory) == 3


async def test_question_answer_with_option_only_needs_no_blocks(
    factory: sessionmaker[Session],  # noqa: F811
    pid: ProjectId,  # noqa: F811
) -> None:
    with transactional(factory) as s:
        q = question_service.get(s, pid, "Q-001")
        assert q is not None
        option = question_service.add_option(
            s, project_id=pid, question_id="Q-001", title="A", author="human:alice"
        )
    answer = {"chosen_option": option.position}
    res = await _turn(factory, pid, _script(READY, _propose("question_answer", answer)), target=Q1)

    assert len(res.proposals) == 1
    with transactional(factory, commit=False) as s:
        (approval,) = _approvals(s, pid)
    assert approval["payload"]["args"] == {"question_id": "Q-001", **answer}

    # все блоки resolution отброшены и варианта нет: отказ операции называет отброшенное
    empty = _propose("question_answer", {}, {"resolution": [BARE]})
    adapter = _script(READY, empty, ANSWER)
    await _turn(factory, pid, adapter, target=Q1, text="Ещё раз")
    repair = adapter.calls[2]["messages"][-1]["content"]
    assert "нужен resolution" in repair and "Это дешевле." in repair


async def test_non_strict_op_ignores_cites(
    factory: sessionmaker[Session],  # noqa: F811
    pid: ProjectId,  # noqa: F811
) -> None:
    action = _propose("section_patch", PATCH, {"что угодно": [BARE]})
    res = await _turn(factory, pid, _script(READY, action))

    (card,) = _of(res, "proposal")
    assert card.payload["dropped_blocks"] == []
    with transactional(factory, commit=False) as s:
        (approval,) = _approvals(s, pid)
    assert approval["payload"]["args"] == PATCH


async def test_message_body_marks_unconfirmed(
    factory: sessionmaker[Session],  # noqa: F811
    pid: ProjectId,  # noqa: F811
) -> None:
    answer = {
        "action": "answer",
        "blocks": [
            {"text": "Факт.", "cites": ["E1"]},
            {"text": "Догадка.", "cites": []},
            {"text": "Решено [E1].", "cites": []},
        ],
    }
    res = await _turn(factory, pid, _script(READY, answer), mode=AssistMode.DISCUSS)

    (text,) = _of(res, "text")
    assert text.body == f"Факт. [E1]\n\nДогадка. {UNCONFIRMED_MARK}\n\nРешено [E1]."
    assert UNCONFIRMED_MARK == "[не подтверждено]"


# --- assemble_strict: правила без БД -------------------------------------------------------

OK = Block("Берём A [E1].", ("E1",), True)
OK2 = Block("Из-за цены.", ("E2",), True)
NO = Block("Наверное.", (), False)


def test_strict_cite_ops_table() -> None:
    assert set(STRICT_CITE_OPS) == {"adr_create", "adr_update", "question_answer"}
    assert STRICT_CITE_OPS["adr_create"].required == ("decision",)
    assert STRICT_CITE_OPS["question_answer"].fields == ("resolution",)
    assert not STRICT_CITE_OPS["adr_update"].required


def test_assemble_joins_confirmed_blocks_and_drops_the_rest() -> None:
    args = {"title": "T"}
    body = assemble_strict(
        "adr_create",
        args,
        {"decision": [OK, NO, OK2], "context": [NO, Block("  ", (), False)]},
    )
    # маркеры цитат в тело не идут; пустое поле в args не добавляется; пустой блок молчит
    assert body == StrictBody(
        {"title": "T", "decision": "Берём A.\n\nИз-за цены."},
        ("Наверное.", "Наверное."),
        ("E1", "E2"),
    )
    assert args == {"title": "T"}


def test_assemble_leaves_non_strict_op_alone() -> None:
    args = {"new_body": "x"}
    assert assemble_strict("section_patch", args, {"new_body": [NO]}) == StrictBody(
        as_json(args), (), ()
    )


@pytest.mark.parametrize(
    ("op", "args", "blocks", "match"),
    [
        ("adr_create", {"title": "T", "decision": "x"}, None, "только блоками body_blocks"),
        ("question_answer", {"resolution": "x"}, None, "только блоками body_blocks"),
        ("adr_update", {"adr_id": "ADR-1"}, {"title": [OK]}, "нет поля 'title'"),
        ("adr_create", {"title": "T"}, {"decision": [NO]}, "decision.*Наверное"),
        ("adr_create", {"title": "T"}, {"context": [OK]}, "decision"),
        ("adr_create", {"title": "T"}, None, "decision"),
    ],
)
def test_assemble_rejects(op: str, args: dict[str, Any], blocks: Any, match: str) -> None:
    with pytest.raises(StrictCiteError, match=match):
        assemble_strict(op, args, blocks)


def test_dropped_text_is_capped() -> None:
    long = Block("я" * (MAX_DROPPED_CHARS + 50), (), False)
    body = assemble_strict("adr_update", {"adr_id": "ADR-1"}, {"context": [long]})
    assert [len(t) for t in body.dropped] == [MAX_DROPPED_CHARS]


def test_render_blocks() -> None:
    assert render_blocks((OK, OK2, NO)) == (
        f"Берём A [E1].\n\nИз-за цены. [E2]\n\nНаверное. {UNCONFIRMED_MARK}"
    )
